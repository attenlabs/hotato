"""``hotato contract verify --replay --agent TARGET``: re-run a pinned call's
caller side against the CURRENT agent build, record the new two-channel call,
and score THAT.

A plain ``contract verify`` re-scores the frozen ``audio/event.wav`` a contract
was created from, so fixing the agent can never turn it green. Replay is the
lane that can: every two-channel contract already carries the caller side of
the incident (channel 0 of ``audio/event.wav``, with the onset and the policy
in ``contract.json``). Replay streams that caller audio, frame by frame, into
the agent under test, collects the audio the agent produces for each frame,
writes a NEW two-channel recording (caller channel byte-identical to the
pinned one, agent channel freshly produced), and scores it with the SAME
scorer, onset, label and policy ``contract verify`` uses. A fixed agent goes
green; an agent that still talks over the caller stays red.

The wire protocol is ``hotato.replay.v1``, one fixed-size PCM16LE mono frame
in, exactly one frame of the same size out, so the agent only ever hears audio
up to "now" (it is causal) and the run is deterministic for a deterministic
agent:

* ``cmd:<command line>`` -- a local agent process (no shell; split with
  :func:`shlex.split`). Hotato writes caller frames to its stdin and reads the
  same number of bytes back from its stdout per frame. Parameters arrive in
  the environment (``HOTATO_REPLAY_*``, see :func:`agent_env`).
* ``ws://`` / ``wss://`` -- a WebSocket bridge (subprotocol
  ``hotato.replay.v1``). Hotato sends a JSON ``hello``, waits for a JSON
  ``ready``, then exchanges one binary frame each way per caller frame and
  ends with a JSON ``end``. This is the seam for a LiveKit room, a Pipecat
  pipeline, a SIP leg, or a hosted agent: the bridge joins the call and, for
  each caller frame it plays in, returns the agent audio heard during that
  frame (silence if none). Loopback by default; a remote endpoint needs the
  explicit ``allow_remote`` opt-in and ``wss://``.

* ``livekit:ws://host:port[?room=R&agent=ID&agent_name=N]`` -- a LiveKit
  Agents room: hotato joins as the caller participant, publishes the caller
  audio and records the agent's audio track
  (:mod:`hotato.replay_stacks`, the ``hotato[livekit]`` extra).
* ``pipecat:ws://host:port[/path][?rate=HZ]`` -- a Pipecat bot on a
  WebSocket transport with ``ProtobufFrameSerializer``
  (:mod:`hotato.replay_stacks`, the ``hotato[pipecat]`` extra).
* ``vapi:<assistantId>`` -- an assistant hosted on Vapi, called over Vapi's
  WebSocket transport (:mod:`hotato.replay_vapi`, standard library only). One
  paid call per replayed contract; needs ``--replay-allow-remote``.
* ``elevenlabs:<agentId>`` -- an agent hosted on ElevenLabs Agents, called over
  its WebSocket (:mod:`hotato.replay_elevenlabs`, standard library only). One
  billed conversation per replayed contract; needs ``--replay-allow-remote``.

The stack and hosted targets run in real time (a LiveKit or Pipecat agent runs on a
wall clock), so ``pace`` does not apply to them, and an agent that sends no
sound at all during the call is a :class:`ReplayError`, never a pass.

``pace="lockstep"`` (default) exchanges frames as fast as the agent answers;
``pace="realtime"`` sends frame N no earlier than N * frame_ms after the
start, for an agent that runs on a wall clock.

Errors: an unusable TARGET spec is a ``ValueError`` (CLI exit 2, nothing
run). Anything that goes wrong once the call is under way (the agent exits,
times out, sends a wrong-size frame, the bridge refuses) raises
:class:`ReplayError`, which ``contract verify`` reports as a non-passing,
not-scorable contract (exit 1): a call that could not be completed is never a
pass.
"""

from __future__ import annotations

import array
import hashlib
import ipaddress
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
import wave
from typing import Callable, Optional
from urllib.parse import urlsplit

from .errors import sanitize_url as _sanitize_url
from .errors import wav_read as _wav_read

__all__ = [
    "SCHEMA",
    "PACES",
    "ReplayError",
    "parse_target",
    "default_seed",
    "agent_env",
    "read_caller_channel",
    "replay_call",
]

SCHEMA = "hotato.replay.v1"
PACES = ("lockstep", "realtime")
DEFAULT_FRAME_MS = 20
DEFAULT_TIMEOUT_SEC = 10.0
# A cmd: agent loads its models before the first answer; --replay-timeout replaces both.
DEFAULT_START_TIMEOUT_SEC = 60.0
_ALLOWED_FRAME_MS = (10, 20, 40, 60)
_STDERR_TAIL_BYTES = 2000
_EXTRA = "extra bytes on agent stdout; answer each frame once and write logs to stderr"
_WS_EXTRA = "extra audio from the replay bridge; answer each caller frame once"


class ReplayError(RuntimeError):
    """The replayed call could not be completed (a per-contract failure)."""


_PUBLIC_ERRORS = (
    (("the agent process",),
     "agent process stopped early; check its stderr"),
    (("the agent did not answer",),
     "frame timeout; flush one reply per caller frame"),
    (("extra bytes",),
     "extra stdout bytes; answer each frame once and send logs to stderr"),
    ((_WS_EXTRA,), _WS_EXTRA),
    (("the agent failed after", "the agent did not exit",
      "the agent did not close stdout"),
     "agent did not shut down cleanly after the last frame"),
    (("replay needs a two-channel",),
     "pin a two-channel recording with a separate caller channel"),
)


def public_error(error: str) -> str:
    """The failure in fixed words, for anything written to be shared. The error
    itself can hold what the agent printed, its path and its arguments. Text
    that is already fixed stays as it is."""
    error = error[len("replay failed: "):] if error.startswith("replay failed: ") else error
    for starts, words in _PUBLIC_ERRORS:
        if error == words or error.startswith(starts):
            return "replay failed: " + words
    return ("replay failed: no recording scored; check the target and "
            "https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md")


# --- target ------------------------------------------------------------------

def _quote_path(path: str) -> str:
    """One file argument for _split_command, not for a shell."""
    return f'"{path}"' if os.name == "nt" else shlex.quote(path)


def _split_command(text):
    """Split a cmd: target into argv. POSIX rules everywhere except Windows,
    where backslashes are path separators: split without POSIX escaping and
    drop the surrounding quotes of each token."""
    if os.name != "nt":
        return shlex.split(text)
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
            for t in shlex.split(text, posix=False)]


def _is_loopback_ip(host):
    """True only for a literal loopback IP (127.0.0.0/8, ::1); a name such as
    127.0.0.1.example.com is not loopback."""
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def parse_target(spec: str, *, allow_remote: bool = False) -> dict:
    """Validate an ``--agent`` TARGET and return its normalized form.

    ``{"kind": "cmd", "argv": [...], "display": "cmd:<argv0>"}``,
    ``{"kind": "ws", "url": ..., "display": <credential-free URL>,
    "endpoint_sha256": ...}``, or a ``livekit`` / ``pipecat`` target from
    :mod:`hotato.replay_stacks`. Raises ``ValueError`` (CLI exit 2) for any
    other shape, and ``BackendUnavailable`` (exit 2) when a stack target's
    optional extra is not installed, before anything is started or dialled."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("--agent needs a replay target: cmd:<command>, ws://host:port/path, "
                         "livekit:ws://host:port, pipecat:ws://host:port, vapi:<assistantId> or "
                         "elevenlabs:<agentId>")
    spec = spec.strip()
    if spec in ("demo", "demo:fixed", "demo:buggy"):
        # The bundled stand-in agent (hotato.demo_agent), run with the
        # interpreter running hotato now: `demo` and `demo:fixed` yield to
        # the caller, `demo:buggy` keeps talking. `hotato pin` prints this
        # short name, so there is no interpreter path to type.
        from .demo_agent import demo_replay_target
        mode = "--buggy" if spec == "demo:buggy" else "--fixed"
        spec = demo_replay_target(mode)
    if spec.startswith("livekit:") or spec.startswith("pipecat:"):
        from . import replay_stacks as _stacks
        prefix, rest = spec.split(":", 1)
        parse = _stacks.parse_livekit if prefix == "livekit" else _stacks.parse_pipecat
        return parse(rest, allow_remote=allow_remote)
    if spec.startswith("vapi:"):
        from . import replay_vapi as _vapi
        return _vapi.parse_vapi(spec[5:], allow_remote=allow_remote)
    if spec.startswith("elevenlabs:"):
        from . import replay_elevenlabs as _el
        return _el.parse_elevenlabs(spec[11:], allow_remote=allow_remote)
    if spec.startswith("cmd:"):
        try:
            argv = _split_command(spec[4:])
        except ValueError as exc:
            raise ValueError(f"--agent cmd: could not parse the command line ({exc})") from exc
        if not argv:
            raise ValueError("--agent cmd: needs a command, e.g. cmd:'python agent.py --replay'")
        exe = argv[0]
        if re.match(r"[A-Za-z_]\w*=", exe):        # KEY=value: never repeat the value
            raise ValueError(f"--agent cmd: starts with {exe.split('=', 1)[0]}=..., not with a program. "
                             "Set environment variables before hotato; the agent inherits them")
        if os.sep not in exe and (os.altsep is None or os.altsep not in exe):
            resolved = shutil.which(exe)
            if resolved is None:
                raise ValueError(f"--agent cmd: executable {exe!r} was not found on PATH")
        elif not os.path.isfile(exe):
            raise ValueError(f"--agent cmd: executable {exe!r} does not exist")
        return {"kind": "cmd", "argv": argv,
                "display": "cmd:" + os.path.basename(exe)}
    low = spec.lower()
    if low.startswith("ws://") or low.startswith("wss://"):
        parts = urlsplit(spec)
        if not parts.hostname:
            raise ValueError("--agent websocket target needs a host")
        if parts.username or parts.password:
            raise ValueError("--agent websocket target must not carry credentials in the URL")
        host = parts.hostname.lower()
        loopback = host == "localhost" or _is_loopback_ip(host)
        if not loopback:
            if not allow_remote:
                raise ValueError(
                    f"--agent {_sanitize_url(spec)} is not a loopback address; replaying "
                    "against a remote agent sends the pinned caller audio off this "
                    "machine. Pass --replay-allow-remote to authorize it.")
            if parts.scheme.lower() != "wss":
                raise ValueError("--agent: a remote replay target must use wss://")
        display = _sanitize_url(spec)
        return {"kind": "ws", "url": spec, "display": display,
                "allow_remote": not loopback,
                "endpoint_sha256": hashlib.sha256(display.encode("utf-8")).hexdigest()}
    # Without a known start this may be a whole command line, with its keys.
    kind = re.match(r"([A-Za-z][A-Za-z0-9+-]{1,15}):", spec)      # one letter is a Windows drive
    if kind and kind[1] == "demo":
        raise ValueError("--agent: the stand-in agent is demo, demo:fixed or demo:buggy")
    raise ValueError(
        f"--agent {repr(kind[1]) if kind else 'without a kind such as cmd: in front'} "
        "is not a replay target hotato can drive. "
        "Use cmd:<command> for a local agent process, livekit:ws://host:port for a "
        "LiveKit Agents room, pipecat:ws://host:port for a Pipecat bot, "
        "vapi:<assistantId> for an assistant hosted on Vapi, "
        "elevenlabs:<agentId> for an agent hosted on ElevenLabs, or "
        f"ws://host:port/path for a bridge speaking {SCHEMA}; see docs/REPLAY.md.")


def is_demo_target(target: dict) -> bool:
    """Whether a parsed target runs hotato's own stand-in agent. The short names
    expand to ``python -m hotato.demo_agent``: match that, not text in a command."""
    argv = list(target.get("argv") or [])
    if target.get("kind") != "cmd":
        return False
    if argv and os.path.basename(argv[0]) == "env":
        del argv[0]
    rest = argv[1:]
    while rest and re.fullmatch(r"-[BEIOPSsuvq]+", rest[0]):  # flags without a value
        del rest[0]
    if rest[:2] != ["-m", "hotato.demo_agent"] and rest[:1] != ["-mhotato.demo_agent"]:
        return False
    return argv[0] == sys.executable or bool(re.fullmatch(
        r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", os.path.basename(argv[0]), re.I))


def default_seed(contract_id: str) -> int:
    """A stable per-contract seed: never time- or randomness-derived."""
    digest = hashlib.sha256(("hotato-replay:" + str(contract_id)).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


# --- audio -------------------------------------------------------------------

def read_caller_channel(path: str) -> dict:
    """Read a two-channel PCM16 WAV; return channel 0 (caller) and channel 1
    (the pinned agent take) as mono PCM16LE bytes plus the sample rate."""
    with _wav_read(path) as w:
        channels, width, rate, n = (w.getnchannels(), w.getsampwidth(),
                                    w.getframerate(), w.getnframes())
        raw = w.readframes(n)
    if channels != 2:
        raise ReplayError(f"replay needs a two-channel contract recording, found {channels} channel(s)")
    if width != 2:
        raise ReplayError(f"replay needs 16-bit PCM audio, found {8 * width}-bit")
    raw = raw[:len(raw) - len(raw) % 4]
    samples = memoryview(raw).cast("h")
    return {"sample_rate": rate, "caller": samples[0::2].tobytes(),
            "agent": samples[1::2].tobytes(), "frames": n}


def _interleave(caller: bytes, agent: bytes) -> bytes:
    out = array.array("h", bytes(len(caller) * 2))
    out[0::2] = array.array("h", caller)
    out[1::2] = array.array("h", agent)
    return out.tobytes()


def _write_stereo(path: str, caller: bytes, agent: bytes, rate: int) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = own_path(path)
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(_interleave(caller, agent))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def own_path(path: str) -> str:
    """A name beside ``path`` that no other run uses. Two runs can write to one
    folder: each scores its recording under a name of its own and then moves it
    to ``path``, so neither can score the other's."""
    return os.path.join(os.path.dirname(path), f".hotato-replay-{secrets.token_hex(8)}.wav")


def move_own(own: str, path: str) -> None:
    """Move a recording from its ``own_path`` to ``path``, if there is one (not
    when the call broke off). If that fails, no hidden file stays, and the error
    names ``path``."""
    if not os.path.exists(own):
        return
    try:
        os.replace(own, path)
    except OSError as exc:
        try:
            os.unlink(own)
        except OSError:
            pass
        raise OSError(exc.errno, exc.strerror, path) from exc


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# --- transports --------------------------------------------------------------

def agent_env(*, sample_rate: int, frame_ms: int, frame_bytes: int, frames: int,
              seed: int, onset_sec, contract_id: str, expect: str) -> dict:
    """The ``HOTATO_REPLAY_*`` parameters a ``cmd:`` agent reads."""
    return {
        "HOTATO_REPLAY_SCHEMA": SCHEMA,
        "HOTATO_REPLAY_SAMPLE_RATE": str(sample_rate),
        "HOTATO_REPLAY_FRAME_MS": str(frame_ms),
        "HOTATO_REPLAY_FRAME_BYTES": str(frame_bytes),
        "HOTATO_REPLAY_FRAMES": str(frames),
        "HOTATO_REPLAY_SEED": str(seed),
        "HOTATO_REPLAY_ONSET_SEC": "" if onset_sec is None else f"{float(onset_sec):.6f}",
        "HOTATO_REPLAY_CONTRACT_ID": str(contract_id),
        "HOTATO_REPLAY_EXPECT": str(expect),
    }


class _PipeAgent:
    """A local agent process: caller frames on stdin, agent frames on stdout."""

    def __init__(self, argv, env, timeout, start_timeout=None):
        self._timeout = timeout
        # allowed for the first answer, which includes starting the process
        self._next_timeout = start_timeout or timeout
        self._q: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._stderr = bytearray()
        try:
            self._proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env={**os.environ, **env}, bufsize=0,
            )
        except OSError as exc:
            raise ReplayError(f"could not start the agent command ({exc})") from exc
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()
        self._err_reader = threading.Thread(target=self._pump_err, daemon=True)
        self._err_reader.start()

    def _pump(self):
        out = self._proc.stdout
        try:
            while True:
                chunk = out.read(65536)
                if not chunk:
                    break
                self._q.put(chunk)
        except (OSError, ValueError):
            pass
        self._q.put(None)

    def _pump_err(self):
        err = self._proc.stderr
        try:
            while True:
                chunk = err.read(4096)
                if not chunk:
                    break
                self._stderr += chunk
                if len(self._stderr) > 4 * _STDERR_TAIL_BYTES:
                    del self._stderr[:-_STDERR_TAIL_BYTES]
        except (OSError, ValueError):
            pass

    def _why(self, what: str) -> str:
        tail = bytes(self._stderr[-_STDERR_TAIL_BYTES:]).decode("utf-8", "replace").strip()
        return what + (f"; agent stderr: {tail}" if tail else "")

    def _settle(self) -> None:
        """Give a dying agent a moment to exit and its stderr to drain, so the
        failure reason can say why it died (a write can fail before the exit
        and the last stderr lines are noticed)."""
        try:
            self._proc.wait(timeout=min(self._timeout, 2.0))
        except subprocess.TimeoutExpired:
            return
        self._err_reader.join(timeout=1.0)

    def exchange(self, frame: bytes) -> bytes:
        # Only this thread takes from the queue. What is there before the frame
        # is sent cannot be the answer to it; None is the end of the output.
        if not self._q.empty():
            if self._q.get_nowait() is not None:
                raise ReplayError(_EXTRA)
            self._q.put(None)
        try:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            self._settle()
            raise ReplayError(self._why(f"the agent process stopped reading audio ({exc})")) from exc
        need = len(frame)
        allowed, self._next_timeout = self._next_timeout, self._timeout
        deadline = time.monotonic() + allowed
        reply = bytearray()
        while len(reply) < need:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ReplayError(self._why(
                    f"the agent did not answer a {need}-byte frame within {allowed:g} s"))
            try:
                chunk = self._q.get(timeout=remaining)
            except queue.Empty:
                continue
            if chunk is None:
                self._q.put(None)
                self._settle()
                raise ReplayError(self._why(
                    "the agent process closed its output before the call ended "
                    f"(exit code {self._proc.poll()})"))
            reply += chunk
        if len(reply) > need:
            raise ReplayError(_EXTRA)
        return bytes(reply)

    def close(self, *, check=False) -> None:
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except OSError:
            pass
        timed_out = False
        try:
            self._proc.wait(timeout=self._timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._proc.kill()
            self._proc.wait()
        try:
            if not check:
                return  # don't mask an earlier exchange error
            if timed_out:
                raise ReplayError("the agent did not exit after stdin closed")
            if self._proc.returncode:
                self._err_reader.join(timeout=1.0)
                raise ReplayError(self._why(
                    f"the agent failed after the last frame (exit code {self._proc.returncode})"))
            # Require the reader's EOF marker, not just a momentarily empty queue.
            try:
                if self._q.get(timeout=self._timeout) is not None:
                    raise ReplayError(_EXTRA)
            except queue.Empty:
                raise ReplayError("the agent did not close stdout") from None
        finally:
            for stream in (self._proc.stdout, self._proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass


class _WsAgent:
    """A ``hotato.replay.v1`` WebSocket bridge."""

    def __init__(self, url, hello, timeout, allow_remote, connector=None):
        from . import websocket_transport as _ws
        self._ws_mod = _ws
        self._timeout = timeout
        connect = connector or _ws.connect
        try:
            self._client = connect(url, subprotocol=SCHEMA, timeout=timeout,
                                   allow_remote=allow_remote)
        except (OSError, _ws.WebSocketError, ValueError) as exc:
            raise ReplayError(f"could not connect to the replay bridge ({exc})") from exc
        try:
            self._arm()
            self._client.send_text(json.dumps(hello, sort_keys=True))
            msg = self._client.receive()
        except _ws.WebSocketError as exc:
            self._client.abort()
            raise ReplayError(f"the replay bridge failed the hello ({exc})") from exc
        doc = self._json(msg)
        if doc.get("type") != "ready" or doc.get("schema") != SCHEMA:
            self._client.abort()
            raise ReplayError(f"the replay bridge did not answer hello with a {SCHEMA} ready")

    def _arm(self):
        self._client.set_deadline(time.monotonic() + self._timeout)

    def _json(self, msg) -> dict:
        if msg.kind != "text":
            raise ReplayError(f"the replay bridge sent an unexpected {msg.kind} message")
        try:
            doc = json.loads(msg.data)
        except ValueError as exc:
            raise ReplayError("the replay bridge sent malformed JSON") from exc
        if not isinstance(doc, dict):
            raise ReplayError("the replay bridge sent a non-object JSON message")
        if doc.get("type") == "error":
            raise ReplayError(f"the replay bridge reported an error: {str(doc.get('message'))[:300]}")
        return doc

    def _check_extra(self, *, end=False) -> None:
        # Without frame IDs only data already here before a send is conclusive.
        # Injected connectors may not support nonblocking lookahead.
        peek = getattr(self._client, "pending_data_kind", None)
        while kind := peek() if peek else None:
            if kind == "binary":
                raise ReplayError(_WS_EXTRA)
            msg = self._client.receive()
            if end:
                # A bridge may say goodbye after its last answer, in any words:
                # no audio, no fault. Only an error of its own counts.
                try:
                    doc = json.loads(msg.data)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(doc, dict) or doc.get("type") != "error":
                    continue
            self._json(msg)  # raises the bridge's own error
            raise ReplayError("the replay bridge sent an unexpected text message")

    def exchange(self, frame: bytes) -> bytes:
        try:
            self._arm()
            self._check_extra()
            self._client.send_binary(frame)
            msg = self._client.receive()
        except (OSError, self._ws_mod.WebSocketError) as exc:
            raise ReplayError(f"the replay bridge connection failed mid-call ({exc})") from exc
        if msg.kind != "binary":
            self._json(msg)
            raise ReplayError("the replay bridge answered a caller frame with a non-audio message")
        if len(msg.data) != len(frame):
            raise ReplayError(
                f"the replay bridge returned {len(msg.data)} bytes for a {len(frame)}-byte frame")
        return bytes(msg.data)

    def close(self, *, check=False) -> None:
        try:
            self._arm()
            if check:
                self._check_extra(end=True)
            self._client.send_text(json.dumps({"schema": SCHEMA, "type": "end"}))
            self._client.close()
        except ReplayError:
            self._client.abort()
            raise
        except Exception:
            try:
                self._client.abort()
            except Exception:
                pass


# --- the replay ----------------------------------------------------------------

def replay_call(
    bundle_audio: str,
    target: dict,
    *,
    out_wav: str,
    contract_id: str,
    expect: str,
    onset_sec=None,
    seed: Optional[int] = None,
    frame_ms: int = DEFAULT_FRAME_MS,
    pace: str = "lockstep",
    timeout: Optional[float] = None,
    ws_connector: Optional[Callable] = None,
    sleep: Callable[[float], None] = time.sleep,
    echo: Optional[dict] = None,
) -> dict:
    """Replay the caller channel of ``bundle_audio`` against ``target``, write
    the new two-channel call to ``out_wav``, and return the replay receipt.
    Raises :class:`ReplayError` when the call cannot be completed.

    ``timeout`` bounds every step. Left out, a step gets 10 s and the first answer
    of a ``cmd:`` agent 60 s, which includes starting the process.

    ``echo`` (``{"delay_ms", "atten_db"}``) leaks the agent's own output back
    into the caller audio it is sent, delayed and attenuated, as a speakerphone
    does. The delay is raised to one frame when shorter (the agent's audio
    for a later instant does not exist yet); the recorded caller channel is
    the contaminated one and the receipt carries ``echo`` with the delay used."""
    if frame_ms not in _ALLOWED_FRAME_MS:
        raise ValueError(f"--replay-frame-ms must be one of {_ALLOWED_FRAME_MS}")
    if pace not in PACES:
        raise ValueError(f"--replay-pace must be one of {PACES}")
    start_timeout = DEFAULT_START_TIMEOUT_SEC if timeout is None else timeout
    timeout = DEFAULT_TIMEOUT_SEC if timeout is None else timeout
    src = read_caller_channel(bundle_audio)
    rate = src["sample_rate"]
    if (rate * frame_ms) % 1000:
        raise ReplayError(f"a {frame_ms} ms frame is not a whole number of samples at {rate} Hz")
    frame_bytes = rate * frame_ms // 1000 * 2
    caller = src["caller"]
    n_frames = -(-len(caller) // frame_bytes)
    padded = caller + b"\x00" * (n_frames * frame_bytes - len(caller))
    if seed is None:
        seed = default_seed(contract_id)
    params = dict(sample_rate=rate, frame_ms=frame_ms, frame_bytes=frame_bytes,
                  frames=n_frames, seed=seed, onset_sec=onset_sec,
                  contract_id=contract_id, expect=expect)
    if echo and target["kind"] in ("livekit", "pipecat"):
        raise ReplayError("echo needs a cmd: or ws:// target: a livekit or pipecat "
                          "target takes the whole call at once")
    if target["kind"] in ("livekit", "pipecat"):
        from . import replay_stacks as _stacks
        started = time.monotonic()
        agent_full, stack_info = _stacks.run_stack_call(
            target, padded, rate=rate, frame_ms=frame_ms, timeout=timeout,
            contract_id=contract_id)
        return _finish(out_wav, caller, agent_full, src, target, rate=rate,
                       frame_ms=frame_ms, n_frames=n_frames, seed=seed,
                       pace="realtime", started=started, extra=stack_info)
    if target["kind"] in ("vapi", "elevenlabs"):
        if target["kind"] == "vapi":
            from .replay_vapi import run_vapi_call as _run_hosted
        else:
            from .replay_elevenlabs import run_elevenlabs_call as _run_hosted
        started = time.monotonic()
        agent_full, vapi_info = _run_hosted(
            target, padded, rate=rate, frame_ms=frame_ms, timeout=timeout,
            contract_id=contract_id, echo=echo)
        if echo:
            # the recorded caller channel is the one the assistant heard
            d, gain, vapi_info["echo"] = _echo_params(echo, rate, frame_ms)
            caller = _leak(padded, agent_full, 0, d, gain)[:len(caller)]
        return _finish(out_wav, caller, agent_full, src, target, rate=rate,
                       frame_ms=frame_ms, n_frames=n_frames, seed=seed,
                       pace="realtime", started=started, extra=vapi_info)
    if target["kind"] == "cmd":
        agent = _PipeAgent(target["argv"], agent_env(**params), timeout, start_timeout)
    else:
        hello = {"schema": SCHEMA, "type": "hello", "encoding": "pcm16le",
                 "channels": 1, **params}
        agent = _WsAgent(target["url"], hello, timeout,
                         target.get("allow_remote", False), connector=ws_connector)
    started = time.monotonic()
    agent_pcm = bytearray()
    sent = bytearray()
    fs = frame_bytes // 2
    echo_used = None
    if echo:
        d, gain, echo_used = _echo_params(echo, rate, frame_ms)
    complete = False
    try:
        for i in range(n_frames):
            if pace == "realtime":
                wait = started + i * frame_ms / 1000.0 - time.monotonic()
                if wait > 0:
                    sleep(wait)
            frame = padded[i * frame_bytes:(i + 1) * frame_bytes]
            if echo_used:
                frame = _leak(frame, agent_pcm, i * fs, d, gain)
            sent += frame
            agent_pcm += agent.exchange(frame)
        complete = True
    finally:
        agent.close(check=complete)
    if echo_used:
        return _finish(out_wav, bytes(sent[:len(caller)]), bytes(agent_pcm), src,
                       target, rate=rate, frame_ms=frame_ms, n_frames=n_frames,
                       seed=seed, pace=pace, started=started,
                       extra={"echo": echo_used})
    return _finish(out_wav, caller, bytes(agent_pcm), src, target, rate=rate,
                   frame_ms=frame_ms, n_frames=n_frames, seed=seed, pace=pace,
                   started=started)


def _echo_params(echo: dict, rate: int, frame_ms: int) -> tuple:
    """``(delay in samples, linear gain, what the receipt says)`` for an echo at
    ``rate``. The delay is at least one frame."""
    d = max(rate * frame_ms // 1000, int(round(echo["delay_ms"] * rate / 1000.0)))
    gain = 10.0 ** (float(echo["atten_db"]) / 20.0)
    return d, gain, {"delay_ms": int(round(d * 1000.0 / rate)),
                     "atten_db": int(echo["atten_db"])}


def _leak(frame: bytes, agent_pcm, start: int, delay: int,
          gain: float) -> bytes:
    """``frame`` (caller samples from sample ``start``) plus the agent's output
    ``delay`` samples earlier at ``gain``, clamped to int16. ``delay`` is at
    least one frame, so that output already exists."""
    n = len(frame) // 2
    ys = list(struct.unpack("<%dh" % n, frame))
    for j in range(n):
        t = start + j - delay
        if t >= 0 and 2 * t + 1 < len(agent_pcm):
            a = agent_pcm[2 * t] | (agent_pcm[2 * t + 1] << 8)
            if a >= 32768:
                a -= 65536
            ys[j] = max(-32768, min(32767, int(round(ys[j] + gain * a))))
    return struct.pack("<%dh" % n, *ys)


def _finish(out_wav, caller, agent_pcm, src, target, *, rate, frame_ms, n_frames,
            seed, pace, started, extra=None) -> dict:
    """Write the new two-channel call and return the replay receipt."""
    agent_out = bytes(agent_pcm[:len(caller)])
    _write_stereo(out_wav, caller, agent_out, rate)
    receipt = {
        "schema": SCHEMA,
        "target_kind": target["kind"],
        "target": target["display"],
        "endpoint_sha256": target.get("endpoint_sha256"),
        "pace": pace,
        "frame_ms": frame_ms,
        "frames": n_frames,
        "sample_rate": rate,
        "seed": seed,
        "recording": out_wav,
        "caller_pcm_sha256": _sha(caller),
        "agent_pcm_sha256": _sha(agent_out),
        "pinned_agent_pcm_sha256": _sha(src["agent"]),
        "agent_audio_changed": _sha(agent_out) != _sha(src["agent"]),
        "wall_sec": round(time.monotonic() - started, 3),
    }
    if extra:
        receipt.update(extra)
    return receipt

"""LiveKit and Pipecat replay targets for ``contract verify --replay``.

``cmd:`` and ``ws://`` targets (:mod:`hotato.replay`) exchange one frame of
agent audio per caller frame. The two open voice-agent stacks run on a wall
clock instead, so these targets play the pinned caller channel in real time
and record what the agent says back as it arrives:

* ``livekit:ws://HOST:PORT[?room=R&agent=ID&agent_name=N]`` joins a LiveKit
  room as the caller participant through the existing
  :class:`hotato.livekit_session.LiveKitRTCDriver` (the ``hotato[livekit]``
  extra), publishes the caller audio as a microphone track, and records the
  agent participant's audio track. The room token is minted here from
  ``LIVEKIT_API_KEY`` / ``LIVEKIT_API_SECRET``, the variables a LiveKit agent
  already reads; the secret never enters the target spec or the result.
* ``pipecat:ws://HOST:PORT[/PATH][?rate=HZ]`` connects to a Pipecat bot whose
  transport is ``WebsocketServerTransport`` (or ``FastAPIWebsocketTransport``)
  with ``ProtobufFrameSerializer``, over the same stdlib WebSocket client the
  ``ws://`` target uses. Frames are encoded with Pipecat's own protobuf schema
  (``pipecat.frames.protobufs.frames_pb2``, the ``hotato[pipecat]`` extra).

Agent audio is laid on the caller's timeline by arrival time at the caller
side, with the same gap rule the Pipecat observer uses: a chunk that arrives
within 0.2 s of the end of the previous one is appended to it, a later one
starts after silence. Network and SDK latency are therefore part of the
recording, as they are for a person on the call.
"""

from __future__ import annotations

import array
import base64
import hashlib
import hmac
import importlib
import importlib.util
import io
import json
import os
import re
import sys
import threading
import time
import wave
from types import SimpleNamespace
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ._engine.vad import BackendUnavailable
from .errors import sanitize_url as _sanitize_url
from .integrations.pipecat_observer import _resample, _to_mono16, _Track
from .replay import ReplayError, _is_loopback_ip

__all__ = [
    "STACK_KINDS",
    "DEFAULT_LIVEKIT_AGENT",
    "parse_livekit",
    "parse_pipecat",
    "mint_livekit_token",
    "run_stack_call",
]

STACK_KINDS = ("livekit", "pipecat")
DEFAULT_LIVEKIT_AGENT = "agent-*"
CALLER_IDENTITY = "hotato-caller"
GAP_TOLERANCE_SEC = 0.2
TOKEN_TTL_SEC = 15 * 60
PIPECAT_PB2 = "pipecat.frames.protobufs.frames_pb2"
LIVEKIT_RTC = "livekit.rtc"
LIVEKIT_INSTALL = ("the livekit: replay target needs the LiveKit SDK. Install the "
                   "optional extra:  pip install 'hotato[livekit]'")
PIPECAT_INSTALL = ("the pipecat: replay target needs Pipecat's frame schema. Install "
                   "the optional extra:  pip install 'hotato[pipecat]'")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_IDENTITY = re.compile(r"^[A-Za-z0-9._:@-]{1,127}\*?$")
_PIPECAT_RATES = range(8000, 48001)

# Seams for the in-process tests (fakes for the SDKs, the socket and the
# clock). Hotato itself never sets them.
_driver_factory: Optional[Callable[[], Any]] = None
_pipecat_pb2: Any = None
_ws_connect: Optional[Callable[..., Any]] = None
_clock: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep


def _have_module(name: str) -> bool:
    """True if ``name`` can be imported (checked without importing the SDK)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _ws_url(raw: str, label: str, *, allow_remote: bool) -> Tuple[str, bool]:
    """Validate a ws:// or wss:// URL under the replay egress rules; return
    (url, is_loopback)."""
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("ws", "wss") or not parts.hostname:
        raise ValueError(f"--agent {label}: needs a ws:// or wss:// URL with a host")
    if parts.username or parts.password:
        raise ValueError(f"--agent {label}: the URL must not carry credentials")
    if parts.fragment:
        raise ValueError(f"--agent {label}: the URL must not carry a #fragment")
    host = parts.hostname.lower()
    loopback = host == "localhost" or _is_loopback_ip(host)
    if not loopback:
        if not allow_remote:
            raise ValueError(
                f"--agent {label}{_sanitize_url(raw)} is not a loopback address; replaying "
                "against a remote agent sends the pinned caller audio off this machine. "
                "Pass --replay-allow-remote to authorize it.")
        if parts.scheme.lower() != "wss":
            raise ValueError(f"--agent {label}: a remote replay target must use wss://")
    return raw, loopback


def _options(query: str, allowed, label: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key not in allowed:
            raise ValueError(
                f"--agent {label}: unknown option {key!r}; it takes "
                + ", ".join(f"{k}=" for k in allowed))
        if key in out:
            raise ValueError(f"--agent {label}: option {key!r} is given twice")
        out[key] = value
    return out


def _display(prefix: str, url: str, opts: Mapping[str, str]) -> str:
    shown = {k: v for k, v in opts.items() if v}
    base = _sanitize_url(url)
    if not shown:
        return prefix + base
    return prefix + base + ("&" if "?" in base else "?") + urlencode(shown)


# --- LiveKit -------------------------------------------------------------------

def parse_livekit(rest: str, *, allow_remote: bool = False,
                  environ: Optional[Mapping[str, str]] = None) -> dict:
    """Validate the part of a ``livekit:`` target after the prefix.

    ``ws://HOST:PORT`` (or empty, to use ``LIVEKIT_URL``), with optional
    ``room=`` (default: a fresh room per contract), ``agent=`` (the agent's
    participant identity; a trailing ``*`` is a prefix, default ``agent-*``,
    which is how a LiveKit Agents worker joins) and ``agent_name=`` (explicit
    dispatch: the token asks LiveKit to dispatch that agent to the room)."""
    env = os.environ if environ is None else environ
    label = "livekit:"
    if not rest or rest.startswith("?"):
        url = env.get("LIVEKIT_URL", "").strip()
        query = rest[1:]
        if not url:
            raise ValueError(
                "--agent livekit: needs the LiveKit server URL, e.g. "
                "livekit:ws://127.0.0.1:7880, or LIVEKIT_URL set in the environment")
    else:
        parts = urlsplit(rest)
        query = parts.query
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))
    url, loopback = _ws_url(url, label, allow_remote=allow_remote)
    opts = _options(query, ("room", "agent", "agent_name"), label)
    room = opts.get("room") or None
    if room is not None and not _NAME.match(room):
        raise ValueError("--agent livekit: room= takes 1-128 letters, digits, '.', '_' or '-'")
    agent = opts.get("agent") or DEFAULT_LIVEKIT_AGENT
    if not _IDENTITY.match(agent) or agent == "*":
        raise ValueError(
            "--agent livekit: agent= is the agent's participant identity (letters, digits, "
            "'.', '_', ':', '@', '-'), optionally ending in '*' for a prefix such as agent-*")
    agent_name = opts.get("agent_name") or None
    if agent_name is not None and not _NAME.match(agent_name):
        raise ValueError("--agent livekit: agent_name= takes 1-128 letters, digits, '.', '_' or '-'")
    if not _have_module(LIVEKIT_RTC):
        raise BackendUnavailable(LIVEKIT_INSTALL)
    missing = [k for k in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET") if not env.get(k)]
    if missing:
        raise ValueError(
            f"--agent livekit: set {' and '.join(missing)} (the same variables your "
            "LiveKit agent reads) so hotato can mint a short-lived token for the room")
    display = _display("livekit:", url, {"room": room or "", "agent": agent,
                                         "agent_name": agent_name or ""})
    return {"kind": "livekit", "url": url, "room": room, "agent": agent,
            "agent_name": agent_name, "display": display,
            "allow_remote": not loopback,
            "endpoint_sha256": hashlib.sha256(display.encode("utf-8")).hexdigest()}


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def mint_livekit_token(issuer: str, signing_key: str, *, room: str, identity: str,
                       agent_name: Optional[str] = None, ttl_sec: int = TOKEN_TTL_SEC,
                       now: Optional[float] = None) -> str:
    """A LiveKit access token (HS256 JWT) that lets ``identity`` join ``room``,
    publish and subscribe. With ``agent_name`` the token also asks LiveKit to
    dispatch that agent into the room (explicit dispatch). ``issuer`` is the
    LiveKit API key id, ``signing_key`` its secret (the HS256 key)."""
    issued = int(time.time() if now is None else now)
    claims: Dict[str, Any] = {
        "iss": issuer, "sub": identity, "name": identity,
        "nbf": issued - 10, "exp": issued + int(ttl_sec),
        "video": {"room": room, "roomJoin": True, "canPublish": True,
                  "canSubscribe": True, "canPublishData": True},
    }
    if agent_name:
        claims["roomConfig"] = {"agents": [{"agentName": agent_name}]}
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    signing = head + b"." + body
    sig = _b64(hmac.new(signing_key.encode("utf-8"), signing, hashlib.sha256).digest())
    return (signing + b"." + sig).decode("ascii")


def _default_room(contract_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", str(contract_id))[:60].strip("-.") or "contract"
    return f"hotato-replay-{slug}-{os.urandom(3).hex()}"


# --- the timeline ----------------------------------------------------------------

class _Recorder:
    """Agent audio heard at the caller side, placed on the caller's timeline
    by arrival time (Pipecat observer gap rule)."""

    def __init__(self, rate: int, clock: Callable[[], float]):
        self._track = _Track(rate, GAP_TOLERANCE_SEC)
        self._lock = threading.Lock()
        self._clock = clock
        self.t0: Optional[float] = None
        self.chunks = 0

    def start(self) -> None:
        self.t0 = self._clock()

    def add(self, pcm: bytes, sample_rate: int, channels: int) -> None:
        now = self._clock()
        if self.t0 is None or not pcm or sample_rate <= 0:
            return  # before the caller's first frame: outside the replayed window
        channels = max(1, int(channels))
        dur = len(pcm) / 2.0 / channels / sample_rate
        frame = SimpleNamespace(audio=pcm, sample_rate=sample_rate, num_channels=channels)
        with self._lock:
            self._track.push(max(0.0, now - self.t0 - dur), frame)
            self.chunks += 1

    def pcm(self, n_bytes: int) -> bytes:
        with self._lock:
            out = self._track.pcm()
        return (out + bytes(max(0, n_bytes - len(out))))[:n_bytes]


def _resample_pcm(pcm: bytes, src: int, dst: int) -> bytes:
    if src == dst:
        return pcm
    out = _resample(_to_mono16(pcm, 1), src, dst)
    if sys.byteorder == "big":
        out = array.array("h", out)
        out.byteswap()
    return out.tobytes()


# --- LiveKit call -------------------------------------------------------------------

def _livekit_call(target: dict, padded: bytes, *, rate: int, frame_ms: int,
                  timeout: float, contract_id: str, clock, sleep) -> Tuple[bytes, dict]:
    key = os.environ.get("LIVEKIT_API_KEY", "")
    secret = os.environ.get("LIVEKIT_API_SECRET", "")
    if not key or not secret:
        raise ReplayError("LIVEKIT_API_KEY / LIVEKIT_API_SECRET are not set")
    room = target.get("room") or _default_room(contract_id)
    from . import livekit_session as _lk
    try:
        driver = _driver_factory() if _driver_factory is not None else _lk.LiveKitRTCDriver()
    except _lk.LiveKitSDKUnavailable as exc:
        raise ReplayError(f"{exc}; {LIVEKIT_INSTALL}") from exc
    rec = _Recorder(rate, clock)
    present, subscribed = threading.Event(), threading.Event()
    state: Dict[str, Any] = {"identity": None, "left": False, "lost": False,
                             "rejected": None, "done": False}

    def sink(event: Mapping[str, Any]) -> None:
        kind = event.get("transport_event")
        if kind == "audio_frame":
            pcm = event.get("pcm_s16le")
            if isinstance(pcm, (bytes, bytearray)):
                rec.add(bytes(pcm), int(event.get("sample_rate_hz") or rate),
                        int(event.get("channels") or 1))
        elif kind == "lifecycle":
            status = event.get("status")
            if status in ("target_connected", "target_present_at_connect"):
                state["identity"] = event.get("participant_identity")
                present.set()
            elif status == "caller_track_subscribed":
                subscribed.set()
            elif status == "target_disconnected" and present.is_set() and not state["done"]:
                state["left"] = True
            elif status == "disconnected":
                state["lost"] = True
        elif kind == "track_rejected":
            state["rejected"] = str(event.get("reason", ""))[:120]

    token = mint_livekit_token(key, secret, room=room, identity=CALLER_IDENTITY,
                               agent_name=target.get("agent_name"))
    try:
        driver.connect(url=target["url"], token=token, target_identity=target["agent"],
                       sample_rate_hz=rate, receive_sample_rate_hz=rate,
                       audio_queue_ms=max(100, 5 * frame_ms), max_remote_tracks=1,
                       event_sink=sink, timeout_seconds=timeout)
    except Exception as exc:  # any SDK failure is a call that could not happen
        raise ReplayError(f"could not join LiveKit room {room!r} at "
                          f"{_sanitize_url(target['url'])} ({exc})") from exc
    try:
        if not present.wait(timeout):
            raise ReplayError(
                f"no agent matching {target['agent']!r} joined LiveKit room {room!r} within "
                f"{timeout:g} s; is the agent worker running and dispatched to new rooms "
                "(or named with agent_name=)?")
        if not subscribed.wait(timeout):
            raise ReplayError(
                f"agent {state['identity']!r} joined room {room!r} but did not subscribe to "
                f"the caller's audio within {timeout:g} s")
        rec.start()
        seconds = len(padded) / 2.0 / rate
        try:
            driver.publish_audio(padded, sample_rate_hz=rate, frame_duration_ms=frame_ms,
                                 timeout_seconds=seconds + timeout)
        except Exception as exc:
            raise ReplayError(f"publishing the caller audio into room {room!r} failed ({exc})") from exc
        finally:
            state["done"] = True
        sleep(max(0.1, 2 * frame_ms / 1000.0))
        if state["lost"]:
            raise ReplayError(f"the connection to LiveKit room {room!r} dropped during the call")
        if state["left"]:
            raise ReplayError(f"agent {state['identity']!r} left room {room!r} before the "
                              "replayed call ended")
    finally:
        try:
            driver.close(timeout_seconds=min(timeout, 10.0))
        except Exception:
            pass
    info = {"stack": "livekit", "room": room, "agent_identity": state["identity"],
            "agent_chunks": rec.chunks}
    if state["rejected"]:
        info["track_rejected"] = state["rejected"]
    return rec.pcm(len(padded)), info


# --- Pipecat ----------------------------------------------------------------------

def parse_pipecat(rest: str, *, allow_remote: bool = False) -> dict:
    """Validate the part of a ``pipecat:`` target after the prefix:
    ``ws://HOST:PORT[/PATH]``, with optional ``rate=`` (the sample rate the
    bot's pipeline expects; caller audio is resampled to it and the bot's
    audio back to the contract's). Other query parameters stay on the URL."""
    label = "pipecat:"
    parts = urlsplit(rest)
    kept, rate = [], None
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "rate":
            if rate is not None or not value.isdigit() or int(value) not in _PIPECAT_RATES:
                raise ValueError("--agent pipecat: rate= takes one sample rate in Hz, 8000-48000")
            rate = int(value)
        else:
            kept.append((key, value))
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
    url, loopback = _ws_url(url, label, allow_remote=allow_remote)
    if not _have_module(PIPECAT_PB2):
        raise BackendUnavailable(PIPECAT_INSTALL)
    display = _display("pipecat:", url, {"rate": str(rate) if rate else ""})
    return {"kind": "pipecat", "url": url, "rate": rate, "display": display,
            "allow_remote": not loopback,
            "endpoint_sha256": hashlib.sha256(display.encode("utf-8")).hexdigest()}


def _load_pb2():
    try:
        return importlib.import_module(PIPECAT_PB2)
    except ImportError as exc:
        raise ReplayError(PIPECAT_INSTALL) from exc


def _encode_audio(pb2: Any, pcm: bytes, rate: int) -> bytes:
    frame = pb2.Frame()
    frame.audio.audio = pcm
    frame.audio.sample_rate = rate
    frame.audio.num_channels = 1
    return frame.SerializeToString()


def _decode_audio(pb2: Any, data: bytes) -> Optional[Tuple[bytes, int, int]]:
    try:
        frame = pb2.Frame.FromString(data)
        which = frame.WhichOneof("frame")
    except Exception as exc:
        raise ReplayError(
            "the Pipecat bot sent a binary message that is not a Pipecat protobuf frame; "
            "give its transport serializer=ProtobufFrameSerializer()") from exc
    if which != "audio":
        return None  # text, transcription and transport messages carry no audio
    audio = frame.audio
    pcm = bytes(audio.audio)
    rate, channels = int(audio.sample_rate), int(audio.num_channels) or 1
    if pcm[:4] == b"RIFF":  # add_wav_header=True on older Pipecat transports
        try:
            # open-ok: wave.open on an in-memory BytesIO of the bot's frame, never a path
            with wave.open(io.BytesIO(pcm), "rb") as w:
                rate, channels = w.getframerate(), w.getnchannels()
                pcm = w.readframes(w.getnframes())
        except (wave.Error, EOFError) as exc:
            raise ReplayError("the Pipecat bot sent an unreadable WAV audio frame") from exc
    if rate <= 0:
        raise ReplayError("the Pipecat bot sent an audio frame without a sample rate")
    return pcm, rate, channels


def _pipecat_call(target: dict, padded: bytes, *, rate: int, frame_ms: int,
                  timeout: float, clock, sleep) -> Tuple[bytes, dict]:
    from . import websocket_transport as _ws
    pb2 = _pipecat_pb2 or _load_pb2()
    connect = _ws_connect or _ws.connect
    shown = _sanitize_url(target["url"])
    try:
        client = connect(target["url"], timeout=timeout,
                         allow_remote=target.get("allow_remote", False))
    except (OSError, _ws.WebSocketError, ValueError) as exc:
        raise ReplayError(
            f"could not connect to the Pipecat bot at {shown} ({exc}); run it with "
            "WebsocketServerTransport (or FastAPIWebsocketTransport) and "
            "serializer=ProtobufFrameSerializer()") from exc
    send_rate = target.get("rate") or rate
    rec = _Recorder(rate, clock)
    errors: list = []
    closing = threading.Event()
    sent_all = threading.Event()

    def reader() -> None:
        try:
            while True:
                msg = client.receive()
                if msg.kind == "close":
                    if not closing.is_set() and not sent_all.is_set():
                        errors.append("the Pipecat bot closed the connection before the call ended")
                    return
                if msg.kind != "binary":
                    continue
                audio = _decode_audio(pb2, msg.data)
                if audio is not None:
                    rec.add(*audio)
        except ReplayError as exc:
            errors.append(str(exc))
        except Exception as exc:  # a socket error once the call is under way
            if not closing.is_set() and not sent_all.is_set():
                errors.append(f"the Pipecat bot connection failed mid-call ({type(exc).__name__}: {exc})")

    # The reader blocks without a deadline; the watchdog bounds the whole call.
    client.set_deadline(None)
    if hasattr(client, "set_timeout"):
        client.set_timeout(None)
    frame_bytes = rate * frame_ms // 1000 * 2
    n_frames = len(padded) // frame_bytes
    watchdog = threading.Timer(n_frames * frame_ms / 1000.0 + 2 * timeout, client.abort)
    watchdog.daemon = True
    thread = threading.Thread(target=reader, name="hotato-replay-pipecat", daemon=True)
    thread.start()
    watchdog.start()
    rec.start()
    t0 = rec.t0
    try:
        for i in range(n_frames):
            wait = t0 + i * frame_ms / 1000.0 - clock()
            if wait > 0:
                sleep(wait)
            if errors:
                raise ReplayError(errors[0])
            chunk = _resample_pcm(padded[i * frame_bytes:(i + 1) * frame_bytes], rate, send_rate)
            try:
                client.send_binary(_encode_audio(pb2, chunk, send_rate))
            except (OSError, _ws.WebSocketError) as exc:
                raise ReplayError(f"the Pipecat bot connection failed mid-call ({exc})") from exc
        sent_all.set()  # from here the bot may hang up: the caller audio is all out
        wait = t0 + n_frames * frame_ms / 1000.0 - clock()
        sleep(max(0.0, wait) + max(0.1, 2 * frame_ms / 1000.0))
    finally:
        closing.set()
        watchdog.cancel()
        try:
            client.close()
        except Exception:
            client.abort()
        thread.join(timeout=min(timeout, 5.0))
    if errors:
        raise ReplayError(errors[0])
    return rec.pcm(len(padded)), {"stack": "pipecat", "agent_chunks": rec.chunks,
                                  "bot_sample_rate": send_rate}


# --- entry ---------------------------------------------------------------------------

def run_stack_call(target: dict, padded: bytes, *, rate: int, frame_ms: int,
                   timeout: float, contract_id: str) -> Tuple[bytes, dict]:
    """Play ``padded`` (mono PCM16LE caller audio) into a LiveKit or Pipecat
    agent in real time; return the agent's audio on the same timeline (same
    length) and the stack details for the receipt. Raises
    :class:`hotato.replay.ReplayError` when the call cannot be completed or
    the agent sends no sound at all."""
    clock, sleep = _clock, _sleep
    if target["kind"] == "livekit":
        agent, info = _livekit_call(target, padded, rate=rate, frame_ms=frame_ms,
                                    timeout=timeout, contract_id=contract_id,
                                    clock=clock, sleep=sleep)
    elif target["kind"] == "pipecat":
        agent, info = _pipecat_call(target, padded, rate=rate, frame_ms=frame_ms,
                                    timeout=timeout, clock=clock, sleep=sleep)
    else:
        raise ValueError(f"not a stack replay target: {target['kind']!r}")
    if agent.count(0) == len(agent):
        what = ("no audio" if not info.get("agent_chunks") else "only silence")
        raise ReplayError(
            f"the agent sent {what} during the replayed call; a silent agent can neither "
            "yield nor hold the floor, so the contract cannot be judged. Start the agent in "
            "the incident's state (docs/REPLAY.md)")
    return agent, info

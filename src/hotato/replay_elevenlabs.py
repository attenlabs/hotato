"""ElevenLabs Agents (hosted) replay target for ``contract verify --replay``.

``--agent elevenlabs:<agentId>`` places one real ElevenLabs Agents conversation
per replayed contract over the Agents WebSocket, plays the pinned caller channel
into it in real time and records the agent. Built from ElevenLabs' public
documentation (read 15 Dec 2026) and its published JavaScript client, and tested
on a local stand-in server; it has not been run against a live account.

Documented shapes this module relies on:

* Agents WebSocket, endpoint, client and server messages, audio formats and the
  regional hosts:
  https://elevenlabs.io/docs/eleven-agents/api-reference/eleven-agents/websocket
  - the endpoint is ``/v1/convai/conversation`` (``agent_id`` query parameter);
  - the caller sends ``{"user_audio_chunk": "<base64>"}`` (no ``type`` key);
  - the server sends ``conversation_initiation_metadata`` (with
    ``conversation_id``, ``agent_output_audio_format`` and
    ``user_input_audio_format``), ``audio`` (``audio_event.audio_base_64`` and
    ``audio_event.event_id``), ``interruption`` (``interruption_event.event_id``)
    ``ping`` (``ping_event.event_id``), which must be answered with
    ``{"type": "pong", "event_id": <the ping's id>}``, and ``queue_status``
    (``waiting``, ``admitted`` or ``timed_out``; the last comes right before the
    socket is closed with code 4300);
  - audio formats: ``pcm_8000``, ``pcm_16000``, ``pcm_22050``, ``pcm_24000``,
    ``pcm_44100``, ``pcm_48000`` and ``ulaw_8000``;
  - the page defines no end-of-conversation message and no rule that relates an
    ``audio`` event id to an ``interruption`` id, so hotato ends a call by closing
    the socket and takes the interruption rule from the published client (below).
* Signed URL (private agents; it works for a public agent too):
  ``GET /v1/convai/conversation/get-signed-url?agent_id=`` answers
  ``{"signed_url": ...}``:
  https://elevenlabs.io/docs/eleven-agents/api-reference/conversations/get-signed-url
* The API key travels in the ``xi-api-key`` header:
  https://elevenlabs.io/docs/api-reference/authentication
* ``GET /v1/convai/conversations/{conversation_id}`` (``status``,
  ``metadata.termination_reason``), read once after a failure:
  https://elevenlabs.io/docs/eleven-agents/api-reference/conversations/get

From ElevenLabs' published client, not its documentation: ``@elevenlabs/client``
1.42.1 plays an ``audio`` event whose id equals the interruption's id and drops
those with a lower id, and sends ``{"type": "conversation_initiation_client_data"}``
when the socket opens. Hotato does the same.

Timeline. The agent's audio is queued on arrival and drained at real-time speed
(one frame per caller frame), as a client plays it. An ``interruption`` clears the
queue, and every ``audio`` event whose id is below the interruption's id is dropped
even when it arrives later. Audio that arrives after the metadata and before the
first caller frame is queued and played from t=0 (the receipt counts it). Both
channels share one clock, started as soon as the metadata names the formats; the
pin is resampled one frame at a time as it is sent.

Formats. The caller audio is sent in the agent's ``user_input_audio_format`` and
the agent's audio is read in its ``agent_output_audio_format``: the PCM rates
above and mu-law 8 kHz. Any other format name is refused with the name.

Safety. Without ``--replay-allow-remote`` the target is refused before any
request (the pinned caller audio leaves this machine). The key comes from
``ELEVENLABS_API_KEY`` or the credentials ``hotato connect elevenlabs`` stored,
goes only to the ElevenLabs API host in an ``xi-api-key`` header, and is never
printed or written to a result; a key with a space, control or non-ASCII
character is refused before any request. Every call is made with a signed URL
fetched with the key; the signed URL is never printed or stored, and one that is
not ``wss://`` on the API host is refused. Redirects and proxies are never
followed. ``HOTATO_ELEVENLABS_REGION`` (``us``, ``eu``, ``in`` or ``sg``) selects one
of the documented regional hosts; ``HOTATO_ELEVENLABS_API_BASE`` points the
target at a local stand-in and is accepted for loopback hosts only.

What the HTTP, playout, pacing, lag guard and call budget do is shared with the
Vapi target: :mod:`hotato.replay_hosted`.
"""

from __future__ import annotations

import array
import base64
import binascii
import hashlib
import json
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote, urlsplit

from . import replay_hosted as _hosted
from .errors import sanitize_url as _sanitize_url
from .errors import sanitize_urls_in_text as _scrub
from .replay import ReplayError

__all__ = [
    "API_BASE_ENV", "KEY_ENV", "REGION_ENV", "DEFAULT_API_HOST", "REGION_HOSTS",
    "AUDIO_FORMATS", "parse_elevenlabs", "run_elevenlabs_call",
]

KEY_ENV = "ELEVENLABS_API_KEY"
API_BASE_ENV = "HOTATO_ELEVENLABS_API_BASE"
REGION_ENV = "HOTATO_ELEVENLABS_REGION"
DEFAULT_API_HOST = "api.elevenlabs.io"
# The hosts the documentation names (websocket and signed-url pages).
REGION_HOSTS: Dict[str, str] = {
    "us": "api.us.elevenlabs.io",
    "eu": "api.eu.residency.elevenlabs.io",
    "in": "api.in.residency.elevenlabs.io",
    "sg": "api.sg.residency.elevenlabs.io",
}
# format name -> (codec, sample rate)
AUDIO_FORMATS: Dict[str, Tuple[str, int]] = {
    "pcm_8000": ("pcm", 8000), "pcm_16000": ("pcm", 16000), "pcm_22050": ("pcm", 22050),
    "pcm_24000": ("pcm", 24000), "pcm_44100": ("pcm", 44100), "pcm_48000": ("pcm", 48000),
    "ulaw_8000": ("ulaw", 8000),
}
_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
_SOCKET_PATH = "/v1/convai/conversation"
_META_WAIT_MIN_SEC = 1.0

# Seams for the tests (the clock). Hotato itself never sets them.
_ws_connect: Optional[Callable[..., Any]] = None
_clock: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep
_after_metadata: Optional[Callable[[], None]] = None  # a test pause between the metadata and the first frame
# How far behind real time this side may fall (tests raise it on busy machines).
_MAX_LATE_SEC = _hosted.MAX_LATE_SEC


def _api_base(environ: Mapping[str, str]) -> Tuple[str, bool]:
    base, loopback = _hosted.api_base(environ, API_BASE_ENV, "https://" + DEFAULT_API_HOST)
    if loopback:
        return base, True
    region = (environ.get(REGION_ENV) or "").strip().lower()
    if not region:
        return base, False
    if region not in REGION_HOSTS:
        raise ValueError(f"{REGION_ENV} must be one of {', '.join(sorted(REGION_HOSTS))} "
                         "(the regions ElevenLabs documents)")
    return "https://" + REGION_HOSTS[region], False


def _find_key(environ: Mapping[str, str]) -> Optional[str]:
    key = (environ.get(KEY_ENV) or "").strip()
    if key:
        return key
    from . import connections
    stored = connections.get("elevenlabs") or {}
    key = str(stored.get("api_key") or "").strip()
    return key or None


def parse_elevenlabs(rest: str, *, allow_remote: bool = False,
                     environ: Optional[Mapping[str, str]] = None) -> dict:
    """Validate the part of an ``elevenlabs:`` target after the prefix: the agent
    id. Raises ``ValueError`` (CLI exit 2) before any request."""
    env = os.environ if environ is None else environ
    agent = (rest or "").strip()
    if not _AGENT_ID.match(agent):
        raise ValueError("--agent elevenlabs: needs the agent id, e.g. "
                         "elevenlabs:<agentId> (8-64 letters, digits, '-' or '_')")
    base, loopback = _api_base(env)
    if not loopback and not allow_remote:
        raise ValueError(
            "--agent elevenlabs: places a billed conversation on ElevenLabs and sends the "
            "pinned caller audio off this machine. Pass --replay-allow-remote to authorize it.")
    key = _find_key(env)
    if not key:
        raise ValueError(f"--agent elevenlabs: no ElevenLabs API key; set {KEY_ENV} "
                         "or run `hotato connect elevenlabs`")
    problem = _hosted.key_problem(key)
    if problem:
        raise ValueError(f"--agent elevenlabs: the ElevenLabs API key cannot be used: {problem}")
    display = "elevenlabs:" + agent
    return {"kind": "elevenlabs", "agent_id": agent, "api_base": base,
            "display": display, "allow_remote": not loopback, "paid_calls": not loopback,
            "endpoint_sha256": hashlib.sha256((base + "|" + display).encode("utf-8")).hexdigest()}


# --- HTTP ------------------------------------------------------------------------------

def _http_json(method: str, url: str, key: str, body: Optional[dict], timeout: float) -> dict:
    return _hosted.http_json("ElevenLabs", method, url, {"xi-api-key": key}, body, timeout,
                             detail_keys=("detail", "message"))


def _ended_reason(base: str, key: str, conversation_id: Optional[str], timeout: float) -> Optional[str]:
    """Best-effort: ElevenLabs' own record of why a conversation ended (one GET,
    only after a failure; never raises)."""
    if not conversation_id:
        return None
    try:
        doc = _http_json("GET", f"{base}/v1/convai/conversations/{quote(conversation_id, safe='')}",
                         key, None, min(timeout, 5.0))
    except Exception:
        return None
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    parts = [str(doc.get("status") or "").strip(), str(meta.get("termination_reason") or "").strip()]
    return "; ".join(p for p in parts if p)[:120] or None


def _check_socket_url(url: Any, base: str, loopback: bool) -> str:
    if not isinstance(url, str) or not url:
        raise ReplayError("ElevenLabs' answer carried no signed_url")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or parts.fragment or not host:
        raise ReplayError("ElevenLabs returned a socket URL hotato will not dial "
                          "(credentials or fragment)")
    port = _hosted.socket_port(parts)
    if loopback:
        ok = parts.scheme in ("ws", "wss") and _hosted.is_loopback_host(host)
    else:
        ok = parts.scheme == "wss" and host == (urlsplit(base).hostname or "") \
            and port in (None, 443) and parts.path.rstrip("/") == _SOCKET_PATH
    if not ok:
        raise ReplayError("ElevenLabs returned a socket URL off its API host "
                          f"({_sanitize_url(url)}); refused")
    return url


def _formats(meta: Mapping[str, Any]) -> Tuple[str, Tuple[str, int], str, Tuple[str, int]]:
    """(input name, input (codec, rate), output name, output (codec, rate)), or a
    :class:`ReplayError` naming a format hotato does not handle."""
    out: List[Any] = []
    for field, what in (("user_input_audio_format", "caller input"),
                        ("agent_output_audio_format", "agent output")):
        name = meta.get(field)
        if not isinstance(name, str) or name not in AUDIO_FORMATS:
            shown = str(name)[:40] if isinstance(name, str) else "missing"
            raise ReplayError(
                f"the ElevenLabs agent's {what} audio format is {shown!r}, which hotato does "
                f"not handle; it handles {', '.join(AUDIO_FORMATS)}")
        out += [name, AUDIO_FORMATS[name]]
    return out[0], out[1], out[2], out[3]


# --- mu-law ----------------------------------------------------------------------------

def _ulaw_to_pcm(data: bytes) -> bytes:
    from .simulate_channel import _mulaw_decode
    return b"".join(_mulaw_decode(b).to_bytes(2, "little", signed=True) for b in data)


def _pcm_to_ulaw(pcm: bytes) -> bytes:
    from .simulate_channel import _mulaw_encode
    return bytes(_mulaw_encode(int.from_bytes(pcm[i:i + 2], "little", signed=True))
                 for i in range(0, len(pcm) - 1, 2))


def _due(i: int, rate: int, frame_ms: int) -> int:
    """Samples at ``rate`` that frame ``i`` carries; the running total is exact
    even when a frame is not a whole number of samples (22.05 kHz at 10 ms)."""
    return ((i + 1) * rate * frame_ms) // 1000 - (i * rate * frame_ms) // 1000




def _nearest(pin: "array.array[int]", rate: int, dst: int, n_out: int, j0: int, j1: int) -> bytes:
    """Output samples ``j0..j1`` of ``pin`` (at ``rate``) resampled to ``dst`` with
    the repository's nearest-sample rule, zero past the resampled length: the same
    samples resampling the whole pin first gives, produced one frame at a time."""
    if rate == dst:
        last = len(pin)
        out = array.array("h", (pin[j] if j < last else 0 for j in range(j0, j1)))
    else:
        last = len(pin) - 1
        out = array.array("h", (pin[min(last, int(j * rate / dst))] if j < n_out else 0
                                for j in range(j0, j1)))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


# --- the call ----------------------------------------------------------------------------

def run_elevenlabs_call(target: dict, padded: bytes, *, rate: int, frame_ms: int,
                        timeout: float, contract_id: str,
                        echo: Optional[dict] = None) -> Tuple[bytes, dict]:
    """Place one ElevenLabs conversation, play ``padded`` (mono PCM16LE caller
    audio at ``rate``) into it in real time and return the agent's audio on the
    same timeline (same length, same rate) plus the receipt details. Raises
    :class:`hotato.replay.ReplayError` when the call cannot be completed or the
    agent sends no sound at all. ``echo`` (``{"delay_ms", "atten_db"}``) leaks the
    agent's own played audio back into what it is sent."""
    from . import websocket_transport as _ws
    from .replay import _echo_params, _leak
    from .replay_stacks import _resample_pcm, _to_mono16

    clock, sleep = _clock, _sleep
    key = _find_key(os.environ)
    if not key:
        raise ReplayError(f"no ElevenLabs API key; set {KEY_ENV} or run `hotato connect elevenlabs`")
    problem = _hosted.key_problem(key)
    if problem:
        raise ReplayError(f"the ElevenLabs API key cannot be used: {problem}")
    base = target["api_base"]
    loopback = not target.get("allow_remote", False)
    n_frames = len(padded) // (rate * frame_ms // 1000 * 2)
    pin = _to_mono16(padded, 1)
    state: Dict[str, Any] = {"conversation_id": None, "queue": None}

    def queue_note() -> str:
        return f"; ElevenLabs reported queue_status {state['queue']}" if state["queue"] else ""

    def failed(msg: str, look_up: bool = True) -> ReplayError:
        why = _ended_reason(base, key, state["conversation_id"], timeout) if look_up else None
        who = "ElevenLabs conversation " + str(state["conversation_id"]) \
            if state["conversation_id"] else "ElevenLabs call"
        return ReplayError(f"{msg} ({who}" + (f"; ElevenLabs' record: {why}" if why else "")
                           + queue_note() + ")")

    signed = _http_json(
        "GET", f"{base}/v1/convai/conversation/get-signed-url?agent_id={quote(target['agent_id'], safe='')}",
        key, None, timeout)
    url = _check_socket_url(signed.get("signed_url"), base, loopback)
    connect = _ws_connect or _ws.connect
    try:
        client = connect(url, timeout=timeout, allow_remote=not loopback)
    except (OSError, _ws.WebSocketError, ValueError) as exc:
        raise failed(f"could not open the ElevenLabs call socket ({_scrub(exc)})", False) from exc

    play_box: List[Any] = []   # filled when the metadata names the agent's output format
    cut: List[Optional[int]] = [None]   # the id of the last interruption
    meta_seen = threading.Event()
    counts = {"audio_dropped_by_event_id": 0, "pings": 0, "pongs": 0, "bad_audio": 0,
              "audio_before_first_frame": 0}
    session_box: List[_hosted.CallSession] = []

    def on_binary(data: bytes) -> None:  # the Agents socket carries JSON text only
        session_box[0].note("(binary frame)")

    def on_json(doc: Any) -> str:
        sess = session_box[0]
        kind = str(doc.get("type") or "(untyped)")[:60] if isinstance(doc, dict) else "(untyped)"
        if not isinstance(doc, dict):
            return kind
        if kind == "conversation_initiation_metadata":
            ev = doc.get("conversation_initiation_metadata_event")
            ev = ev if isinstance(ev, dict) else {}
            cid = ev.get("conversation_id")
            state["conversation_id"] = cid[:80] if isinstance(cid, str) else None
            try:
                state["formats"] = _formats(ev)
            except ReplayError as exc:
                sess.errors.append(str(exc))
            else:
                state["out_codec"] = state["formats"][3][0]
                play_box.append(_hosted.Playout(state["formats"][3][1]))
            meta_seen.set()
        elif kind == "queue_status":
            ev = doc.get("queue_status_event")
            status = ev.get("status") if isinstance(ev, dict) else None
            if status in ("waiting", "admitted", "timed_out"):
                state["queue"] = status
        elif kind == "ping":
            ev = doc.get("ping_event") if isinstance(doc.get("ping_event"), dict) else {}
            counts["pings"] += 1
            sess.send_text(json.dumps({"type": "pong", "event_id": ev.get("event_id")}))
            counts["pongs"] += 1
        elif kind == "interruption":
            ev = doc.get("interruption_event") if isinstance(doc.get("interruption_event"), dict) else {}
            if isinstance(ev.get("event_id"), int):
                cut[0] = max(cut[0] if cut[0] is not None else ev["event_id"], ev["event_id"])
            if play_box:
                play_box[0].clear()
        elif kind == "audio":
            ev = doc.get("audio_event") if isinstance(doc.get("audio_event"), dict) else {}
            if not play_box:
                return kind  # no metadata yet: the format is unknown
            eid = ev.get("event_id")
            # ElevenLabs' published client (@elevenlabs/client 1.42.1) plays audio whose id
            # equals the interruption's id and drops lower ones; the documentation says nothing.
            if cut[0] is not None and isinstance(eid, int) and eid < cut[0]:
                counts["audio_dropped_by_event_id"] += 1
                return "audio (dropped: before the interruption)"
            try:
                raw = base64.b64decode(ev.get("audio_base_64") or "", validate=True)
            except (binascii.Error, ValueError, TypeError):
                counts["bad_audio"] += 1
                sess.errors.append("ElevenLabs sent audio that is not valid base64")
                return kind
            if not sess.t0_box:
                counts["audio_before_first_frame"] += 1  # played from t=0 below
            play_box[0].push(_ulaw_to_pcm(raw) if state.get("out_codec") == "ulaw" else raw)
        elif kind == "client_error":
            sess.errors.append("ElevenLabs reported a client_error on the call")
        return kind

    session = _hosted.CallSession(client, "ElevenLabs", clock, on_binary, on_json, None)
    session_box.append(session)
    dt = frame_ms / 1000.0
    session.start("hotato-replay-elevenlabs", n_frames * dt + 3 * timeout)
    try:
        # what the published client sends first
        try:
            session.send_text(json.dumps({"type": "conversation_initiation_client_data"}))
        except (OSError, _ws.WebSocketError) as exc:
            raise failed(f"the ElevenLabs call socket failed as it opened ({_scrub(exc)})") from exc
        wait_until = clock() + max(timeout, _META_WAIT_MIN_SEC)
        while not meta_seen.is_set() and not session.errors and clock() < wait_until:
            meta_seen.wait(0.02)
        if session.errors:
            raise failed(session.errors[0])
        if not meta_seen.is_set():
            raise failed("ElevenLabs sent no conversation_initiation_metadata, so the "
                         "audio formats of the call are unknown")
        in_name, (in_codec, in_rate), out_name, (out_codec, out_rate) = state["formats"]
        leak = _echo_params(echo, in_rate, frame_ms) if echo else None
        n_out_in = int(len(pin) * in_rate / rate)
        play = play_box[0]
        agent_out = bytearray()   # what was played, at out_rate
        agent_in = bytearray()    # the same, at in_rate (the echo source)
        done_in = [0]

        def step(i: int) -> None:
            n_out = _due(i, out_rate, frame_ms)
            n_in = _due(i, in_rate, frame_ms)
            taken = play.take(n_out * 2)
            agent_out.extend(taken)
            if leak:
                heard = taken if out_rate == in_rate else \
                    (_resample_pcm(taken, out_rate, in_rate) + bytes(n_in * 2))[:n_in * 2]
                agent_in.extend(heard)
            # this frame of the pin at the agent's input rate, made now
            frame = _nearest(pin, rate, in_rate, n_out_in, done_in[0], done_in[0] + n_in)
            if leak:
                frame = _leak(frame, agent_in, done_in[0], leak[0], leak[1])
            done_in[0] += n_in
            payload = _pcm_to_ulaw(frame) if in_codec == "ulaw" else frame
            try:
                session.send_text(json.dumps(
                    {"user_audio_chunk": base64.b64encode(payload).decode("ascii")}))
            except (OSError, _ws.WebSocketError) as exc:
                raise failed(f"the ElevenLabs call socket failed mid-call ({_scrub(exc)})") from exc

        if _after_metadata is not None:
            _after_metadata()
        t0 = clock()
        session.t0_box.append(t0)
        latest = _hosted.pace(n_frames, dt, t0, clock=clock, sleep=sleep,
                              max_late_sec=_MAX_LATE_SEC, step=step, session=session, fail=failed)
        session.sent_all.set()
        sleep(max(0.1, 2 * dt))
    finally:
        session.end(timeout)  # closing the socket is how the conversation ends
    if session.errors:
        raise failed(session.errors[0])
    agent = _resample_pcm(bytes(agent_out), out_rate, rate)
    agent = (agent + bytes(len(padded)))[:len(padded)]
    info = {
        "stack": "elevenlabs", "provider": "elevenlabs", "transport": "elevenlabs.websocket",
        "elevenlabs_conversation_id": state["conversation_id"], "agent_id": target["agent_id"],
        "caller_side": "pinned_recording",
        "audio_format": {"format": out_name, "sample_rate": out_rate, "channels": 1},
        "caller_input_format": in_name,
        "agent_chunks": play.chunks, "agent_audio_bytes": play.received,
        "interruptions": play.interrupts,
        "audio_dropped_by_event_id": counts["audio_dropped_by_event_id"],
        "audio_before_first_frame": counts["audio_before_first_frame"],
        "pings_answered": counts["pongs"], "events": session.events,
        "max_late_ms": round(latest * 1000, 1),
    }
    if agent.count(0) == len(agent):
        what = "no audio" if not play.chunks else "only silence"
        raise failed(
            f"the ElevenLabs agent sent {what} during the replayed call; a silent agent can "
            "neither yield nor hold the floor, so the contract cannot be judged")
    return agent, info

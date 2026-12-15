"""Vapi (hosted) replay target for ``contract verify --replay``.

``--agent vapi:<assistantId>`` places one real Vapi call per replayed contract
over Vapi's WebSocket transport (``transport.provider = "vapi.websocket"``,
https://docs.vapi.ai/calls/websocket-transport):

1. ``POST <base>/call`` with ``authorization: Bearer <key>`` and the assistant
   id; the answer carries the call id and ``transport.websocketCallUrl``.
2. Hotato opens that socket and plays the pinned caller channel into it as
   raw ``pcm_s16le`` at 16 kHz in real-time paced frames (the pin is resampled
   when it is another rate). Binary frames back are the assistant's voice;
   text frames are JSON control messages, kept in the event log.
3. When the caller audio has ended it sends ``{"type": "end-call"}`` and closes.

Timeline. Vapi may send audio faster than real time, so arrival time alone
would put speech earlier than a person on the line would hear it. The agent
audio is therefore played out the way a client plays it: queued on arrival,
drained at real-time speed (one frame per caller frame), and the queue is
dropped when Vapi sends a ``user-interrupted`` message. Agent frame N is the
audio a listener would hear while caller frame N plays, so both channels share
one clock, started when the first caller frame is sent.

Safety. Without ``--replay-allow-remote`` the target is refused before any
request (the pinned caller audio leaves this machine). The key comes from
``VAPI_API_KEY`` or the credentials ``hotato connect vapi`` stored, goes only
to the Vapi API host in an ``authorization`` header, and is never printed.
Redirects and proxies are never followed. The socket URL Vapi returns must be
``wss://`` on the API host. ``HOTATO_VAPI_API_BASE`` points the target at a
local fake server; it is accepted for loopback hosts only.

The parts shared with the ElevenLabs target (HTTP, playout, call budget, pacing
and lag guard) live in :mod:`hotato.replay_hosted`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any, Callable, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from . import replay_hosted as _hosted
from .errors import sanitize_url as _sanitize_url
from .replay import ReplayError
from .replay_hosted import (  # noqa: F401  (re-exported: other modules import them from here)
    DEFAULT_MAX_CALLS,
    check_call_budget,
    reserve_calls,
)

__all__ = [
    "API_BASE_ENV", "KEY_ENV", "DEFAULT_API_BASE", "DEFAULT_MAX_CALLS",
    "SAMPLE_RATE", "parse_vapi", "run_vapi_call",
]

KEY_ENV = "VAPI_API_KEY"
API_BASE_ENV = "HOTATO_VAPI_API_BASE"
DEFAULT_API_BASE = "https://api.vapi.ai"
SAMPLE_RATE = 16000
_ASSISTANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
# How far behind real time this side may fall (tests raise it on busy machines).
_MAX_LATE_SEC = _hosted.MAX_LATE_SEC

# Seams for the tests (the clock). Hotato itself never sets them.
_ws_connect: Optional[Callable[..., Any]] = None
_clock: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep


def _api_base(environ: Mapping[str, str]) -> Tuple[str, bool]:
    return _hosted.api_base(environ, API_BASE_ENV, DEFAULT_API_BASE)


def _find_key(environ: Mapping[str, str]) -> Optional[str]:
    key = (environ.get(KEY_ENV) or "").strip()
    if key:
        return key
    from . import connections
    stored = connections.get("vapi") or {}
    key = str(stored.get("api_key") or "").strip()
    return key or None


def parse_vapi(rest: str, *, allow_remote: bool = False,
               environ: Optional[Mapping[str, str]] = None) -> dict:
    """Validate the part of a ``vapi:`` target after the prefix: the assistant
    id. Raises ``ValueError`` (CLI exit 2) before any request."""
    env = os.environ if environ is None else environ
    assistant = (rest or "").strip()
    if not _ASSISTANT_ID.match(assistant):
        raise ValueError("--agent vapi: needs the assistant id, e.g. "
                         "vapi:<assistantId> (8-64 letters, digits, '-' or '_')")
    base, loopback = _api_base(env)
    if not loopback and not allow_remote:
        raise ValueError(
            "--agent vapi: places a paid call on Vapi and sends the pinned caller audio "
            "off this machine. Pass --replay-allow-remote to authorize it.")
    key = _find_key(env)
    if not key:
        raise ValueError(f"--agent vapi: no Vapi API key; set {KEY_ENV} or run `hotato connect vapi`")
    problem = _hosted.key_problem(key)
    if problem:
        raise ValueError(f"--agent vapi: the Vapi API key cannot be used: {problem}")
    display = "vapi:" + assistant
    return {"kind": "vapi", "assistant_id": assistant, "api_base": base,
            "display": display, "allow_remote": not loopback, "paid_calls": not loopback,
            "endpoint_sha256": hashlib.sha256((base + "|" + display).encode("utf-8")).hexdigest()}


def _http_json(method: str, url: str, key: str, body: Optional[dict], timeout: float) -> dict:
    return _hosted.http_json("Vapi", method, url, {"authorization": f"Bearer {key}"},
                             body, timeout)


def _ended_reason(base: str, key: str, call_id: str, timeout: float) -> Optional[str]:
    """Best-effort: Vapi's own record of why a call ended (one GET, only after a
    failure; never raises)."""
    try:
        doc = _http_json("GET", f"{base}/call/{call_id}", key, None, min(timeout, 5.0))
    except Exception:
        return None
    reason = str(doc.get("endedReason") or "").strip()
    return reason[:120] or None


def _check_socket_url(url: Any, base: str, loopback: bool) -> str:
    if not isinstance(url, str) or not url:
        raise ReplayError("Vapi's answer carried no transport.websocketCallUrl")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or parts.fragment or not host:
        raise ReplayError("Vapi returned a socket URL hotato will not dial (credentials or fragment)")
    port = _hosted.socket_port(parts)
    if loopback:
        ok = parts.scheme in ("ws", "wss") and _hosted.is_loopback_host(host)
    else:
        ok = parts.scheme == "wss" and host == (urlsplit(base).hostname or "") \
            and port in (None, 443)
    if not ok:
        raise ReplayError(f"Vapi returned a socket URL off its API host ({_sanitize_url(url)}); refused")
    return url


def _message_type(doc: Any) -> Optional[str]:
    if not isinstance(doc, dict):
        return None
    inner = doc.get("message")
    if isinstance(inner, dict) and inner.get("type"):
        return str(inner["type"])[:60]
    return str(doc["type"])[:60] if doc.get("type") else None


def run_vapi_call(target: dict, padded: bytes, *, rate: int, frame_ms: int,
                  timeout: float, contract_id: str,
                  echo: Optional[dict] = None) -> Tuple[bytes, dict]:
    """Place one Vapi call, play ``padded`` (mono PCM16LE caller audio at
    ``rate``) into it in real time and return the agent's audio on the same
    timeline (same length, same rate) plus the receipt details. Raises
    :class:`hotato.replay.ReplayError` when the call cannot be completed or
    the agent sends no sound at all. ``echo`` (``{"delay_ms", "atten_db"}``)
    leaks the assistant's own played audio back into what it is sent."""
    from . import websocket_transport as _ws
    from .replay import _echo_params, _leak
    from .replay_stacks import _resample_pcm

    clock, sleep = _clock, _sleep
    leak = _echo_params(echo, SAMPLE_RATE, frame_ms) if echo else None
    key = _find_key(os.environ)
    if not key:
        raise ReplayError(f"no Vapi API key; set {KEY_ENV} or run `hotato connect vapi`")
    problem = _hosted.key_problem(key)
    if problem:
        raise ReplayError(f"the Vapi API key cannot be used: {problem}")
    base = target["api_base"]
    loopback = not target.get("allow_remote", False)
    frame16 = SAMPLE_RATE * frame_ms // 1000 * 2
    n_frames = len(padded) // (rate * frame_ms // 1000 * 2)
    caller16 = _resample_pcm(padded, rate, SAMPLE_RATE)
    caller16 = (caller16 + bytes(n_frames * frame16))[:n_frames * frame16]

    created = _http_json("POST", base + "/call", key, {
        "assistantId": target["assistant_id"],
        "transport": {"provider": "vapi.websocket",
                      "audioFormat": {"format": "pcm_s16le", "container": "raw",
                                      "sampleRate": SAMPLE_RATE}}}, timeout)
    call_id = created.get("id")
    if not isinstance(call_id, str) or not call_id:
        raise ReplayError("Vapi's answer to POST /call carried no call id")
    transport = created.get("transport") if isinstance(created.get("transport"), dict) else {}
    where = f"Vapi call {call_id}"

    def failed(msg: str, look_up: bool = True) -> ReplayError:
        why = _ended_reason(base, key, call_id, timeout) if look_up else None
        return ReplayError(f"{msg} ({where}" + (f"; Vapi's endedReason: {why}" if why else "") + ")")

    url = _check_socket_url(transport.get("websocketCallUrl"), base, loopback)
    connect = _ws_connect or _ws.connect
    try:
        client = connect(url, timeout=timeout, allow_remote=not loopback)
    except (OSError, _ws.WebSocketError, ValueError) as exc:
        raise failed(f"could not open the Vapi call socket ({exc})") from exc

    play = _hosted.Playout(SAMPLE_RATE)

    def on_json(doc: Any) -> str:
        kind = _message_type(doc) or "(untyped)"
        if kind == "user-interrupted":
            play.clear()
        return kind

    def goodbye(sess: _hosted.CallSession) -> None:
        sess.send_text(json.dumps({"type": "end-call"}))

    session = _hosted.CallSession(client, "Vapi", clock, play.push, on_json, goodbye)
    dt = frame_ms / 1000.0
    session.start("hotato-replay-vapi", n_frames * dt + 2 * timeout)
    t0 = clock()
    session.t0_box.append(t0)
    agent16 = bytearray()

    def step(i: int) -> None:
        frame = caller16[i * frame16:(i + 1) * frame16]
        if leak:
            frame = _leak(frame, agent16, i * frame16 // 2, leak[0], leak[1])
        agent16.extend(play.take(frame16))
        try:
            session.send_binary(frame)
        except (OSError, _ws.WebSocketError) as exc:
            raise failed(f"the Vapi call socket failed mid-call ({exc})") from exc

    latest = 0.0
    try:
        latest = _hosted.pace(n_frames, dt, t0, clock=clock, sleep=sleep,
                              max_late_sec=_MAX_LATE_SEC, step=step, session=session, fail=failed)
        session.sent_all.set()
        sleep(max(0.1, 2 * dt))
    finally:
        session.end(timeout)
    if session.errors:
        raise failed(session.errors[0])
    agent = _resample_pcm(bytes(agent16), SAMPLE_RATE, rate)
    agent = (agent + bytes(len(padded)))[:len(padded)]
    info = {
        "stack": "vapi", "provider": "vapi", "transport": "vapi.websocket",
        "vapi_call_id": call_id, "assistant_id": target["assistant_id"],
        "caller_side": "pinned_recording",
        "audio_format": {"format": "pcm_s16le", "sample_rate": SAMPLE_RATE, "channels": 1},
        "agent_chunks": play.chunks, "agent_audio_bytes": play.received,
        "interruptions": play.interrupts, "events": session.events,
        "max_late_ms": round(latest * 1000, 1),
    }
    if agent.count(0) == len(agent):
        what = "no audio" if not play.chunks else "only silence"
        raise failed(
            f"the Vapi assistant sent {what} during the replayed call; a silent agent can "
            "neither yield nor hold the floor, so the contract cannot be judged")
    return agent, info

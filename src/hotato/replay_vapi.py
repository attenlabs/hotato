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
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from .errors import sanitize_url as _sanitize_url
from .replay import ReplayError, _is_loopback_ip

__all__ = [
    "API_BASE_ENV", "KEY_ENV", "DEFAULT_API_BASE", "DEFAULT_MAX_CALLS",
    "SAMPLE_RATE", "parse_vapi", "run_vapi_call",
]

KEY_ENV = "VAPI_API_KEY"
API_BASE_ENV = "HOTATO_VAPI_API_BASE"
DEFAULT_API_BASE = "https://api.vapi.ai"
DEFAULT_MAX_CALLS = 20
SAMPLE_RATE = 16000
_ASSISTANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
_MAX_EVENTS = 200
_MAX_QUEUED_SEC = 120

# Seams for the tests (the clock). Hotato itself never sets them.
_ws_connect: Optional[Callable[..., Any]] = None
_clock: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep


def _is_loopback_host(host: str) -> bool:
    return host == "localhost" or _is_loopback_ip(host)


def _api_base(environ: Mapping[str, str]) -> Tuple[str, bool]:
    """(base URL without a trailing slash, is_loopback). The override is for
    tests against a local fake and is refused for any non-loopback host."""
    override = (environ.get(API_BASE_ENV) or "").strip()
    if not override:
        return DEFAULT_API_BASE, False
    parts = urlsplit(override)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not _is_loopback_host(host) \
            or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"{API_BASE_ENV} is for local test servers only: it must be an "
                         "http(s) URL on 127.0.0.1 or localhost")
    return override.rstrip("/"), True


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
    if not _find_key(env):
        raise ValueError(f"--agent vapi: no Vapi API key; set {KEY_ENV} or run `hotato connect vapi`")
    display = "vapi:" + assistant
    return {"kind": "vapi", "assistant_id": assistant, "api_base": base,
            "display": display, "allow_remote": not loopback, "paid_calls": not loopback,
            "endpoint_sha256": hashlib.sha256((base + "|" + display).encode("utf-8")).hexdigest()}


def check_call_budget(target: dict, n_calls: int, max_calls: Optional[int], *,
                      echo: Callable[[str], None]) -> None:
    """Say how many calls a run will place and refuse (``ValueError``, exit 2)
    when that is more than ``max_calls``. Only a vapi target counts."""
    if target.get("kind") != "vapi":
        return
    cap = DEFAULT_MAX_CALLS if max_calls is None else int(max_calls)
    if n_calls > cap:
        raise ValueError(
            f"this run would place {n_calls} Vapi calls, more than --replay-max-calls {cap}; "
            "raise the cap to allow it")
    paid = "paid " if target.get("paid_calls") else ""
    echo(f"hotato: this run places {n_calls} {paid}Vapi call{'s' if n_calls != 1 else ''} "
         f"(cap {cap}, --replay-max-calls)")


def reserve_calls(replays: List[dict], contracts_path: str, variants: int = 0) -> None:
    """One budget for a whole run: every contract, its ``variants``, and every
    agent in ``replays``. Says the total and refuses past the cap before any
    call, then marks each replay so its parts do not count again."""
    from . import contract as _contract

    hosted = [r for r in replays if r["target"].get("kind") == "vapi"]
    if not hosted:
        return
    per_agent = _contract.count_replayable(
        _contract.discover_bundles(contracts_path)) * (1 + variants)
    check_call_budget(hosted[0]["target"], per_agent * len(hosted),
                      hosted[0].get("max_calls"),
                      echo=lambda line: print(line, file=sys.stderr))
    for r in hosted:
        r["calls_reserved"] = True


# --- HTTP (standard library, no redirects, no proxies) ----------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _http_json(method: str, url: str, key: str, body: Optional[dict], timeout: float) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={
        "authorization": f"Bearer {key}", "content-type": "application/json",
        "accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:  # open-ok: a URL, never a path
            raw = r.read(1 << 20)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            doc = json.loads(exc.read(4096).decode("utf-8", "replace"))
            msg = doc.get("message") if isinstance(doc, dict) else None
            if isinstance(msg, list):
                msg = "; ".join(str(m) for m in msg)
            detail = f": {str(msg)[:200]}" if msg else ""
        except Exception:
            pass
        if 300 <= exc.code < 400:
            raise ReplayError(f"Vapi answered {method} {_path(url)} with a redirect (HTTP {exc.code}); "
                              "redirects are never followed") from exc
        raise ReplayError(f"Vapi refused {method} {_path(url)}: HTTP {exc.code}{detail}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ReplayError(f"could not reach Vapi for {method} {_path(url)} ({reason})") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise ReplayError(f"Vapi answered {method} {_path(url)} with something that is not JSON") from exc
    if not isinstance(doc, dict):
        raise ReplayError(f"Vapi answered {method} {_path(url)} with a non-object JSON body")
    return doc


def _path(url: str) -> str:
    p = urlsplit(url).path
    return re.sub(r"/[0-9a-fA-F-]{16,}", "/<id>", p)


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
    if loopback:
        ok = parts.scheme in ("ws", "wss") and _is_loopback_host(host)
    else:
        ok = parts.scheme == "wss" and host == (urlsplit(base).hostname or "") \
            and parts.port in (None, 443)
    if not ok:
        raise ReplayError(f"Vapi returned a socket URL off its API host ({_sanitize_url(url)}); refused")
    return url


# --- the call ----------------------------------------------------------------------

# How far behind real time this side may fall before the timing it would record
# is its own delay and not the assistant's.
_MAX_LATE_SEC = 0.25


class _Playout:
    """Agent audio as a client plays it: queued on arrival, drained at real
    time, dropped on ``user-interrupted``."""

    def __init__(self):
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._odd = b""
        self.received = 0
        self.chunks = 0
        self.interrupts = 0
        self.dropped = 0

    def push(self, data: bytes) -> None:
        with self._lock:
            data = self._odd + data
            self._odd = data[len(data) - len(data) % 2:]
            data = data[:len(data) - len(data) % 2]
            if data:
                self.received += len(data)
                self.chunks += 1
                self._buf += data
                limit = _MAX_QUEUED_SEC * SAMPLE_RATE * 2
                if len(self._buf) > limit:
                    del self._buf[:len(self._buf) - limit]

    def clear(self) -> None:
        with self._lock:
            self.interrupts += 1
            self.dropped += len(self._buf)
            self._buf.clear()

    def take(self, n: int) -> bytes:
        with self._lock:
            out = bytes(self._buf[:n])
            del self._buf[:n]
        return out + bytes(n - len(out))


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

    def failed(msg: str, *, look_up: bool = True) -> ReplayError:
        why = _ended_reason(base, key, call_id, timeout) if look_up else None
        return ReplayError(f"{msg} ({where}" + (f"; Vapi's endedReason: {why}" if why else "") + ")")

    url = _check_socket_url(transport.get("websocketCallUrl"), base, loopback)
    connect = _ws_connect or _ws.connect
    try:
        client = connect(url, timeout=timeout, allow_remote=not loopback)
    except (OSError, _ws.WebSocketError, ValueError) as exc:
        raise failed(f"could not open the Vapi call socket ({exc})") from exc

    play = _Playout()
    errors: List[str] = []
    events: List[dict] = []
    closing = threading.Event()
    sent_all = threading.Event()
    t0_box: List[float] = []

    def note(kind: str) -> None:
        if len(events) < _MAX_EVENTS:
            t = round(clock() - t0_box[0], 3) if t0_box else None
            events.append({"t": t, "type": kind})

    def reader() -> None:
        try:
            while True:
                msg = client.receive()
                if msg.kind == "close":
                    if not closing.is_set() and not sent_all.is_set():
                        errors.append("Vapi closed the call socket before the caller audio ended")
                    return
                if msg.kind == "binary":
                    if t0_box:
                        play.push(bytes(msg.data))
                    continue
                try:
                    doc = json.loads(msg.data)
                except ValueError:
                    note("(unparseable text frame)")
                    continue
                kind = _message_type(doc) or "(untyped)"
                note(kind)
                if kind == "user-interrupted":
                    play.clear()
        except Exception as exc:  # a socket error once the call is under way
            if not closing.is_set() and not sent_all.is_set():
                errors.append(f"the Vapi call socket failed mid-call ({type(exc).__name__}: {exc})")

    client.set_deadline(None)
    if hasattr(client, "set_timeout"):
        client.set_timeout(None)
    dt = frame_ms / 1000.0
    watchdog = threading.Timer(n_frames * dt + 2 * timeout, client.abort)
    watchdog.daemon = True
    thread = threading.Thread(target=reader, name="hotato-replay-vapi", daemon=True)
    thread.start()
    watchdog.start()
    t0 = clock()
    t0_box.append(t0)
    agent16 = bytearray()
    latest = 0.0
    try:
        for i in range(n_frames):
            wait = t0 + i * dt - clock()
            if wait > 0:
                sleep(wait)
            latest = max(latest, clock() - (t0 + i * dt))
            if latest > _MAX_LATE_SEC:
                raise failed(
                    f"this machine fell {latest * 1000:.0f} ms behind real time during the call, "
                    "so its timing cannot be scored; run it again on a less busy machine",
                    look_up=False)
            if errors:
                raise failed(errors[0])
            frame = caller16[i * frame16:(i + 1) * frame16]
            if leak:
                frame = _leak(frame, agent16, i * frame16 // 2, leak[0], leak[1])
            agent16 += play.take(frame16)
            try:
                client.send_binary(frame)
            except (OSError, _ws.WebSocketError) as exc:
                raise failed(f"the Vapi call socket failed mid-call ({exc})") from exc
        sent_all.set()
        sleep(max(0.1, 2 * dt))
    finally:
        closing.set()
        watchdog.cancel()
        try:
            client.set_deadline(clock() + min(timeout, 5.0))
            client.send_text(json.dumps({"type": "end-call"}))
            client.close()
        except Exception:
            try:
                client.abort()
            except Exception:
                pass
        thread.join(timeout=min(timeout, 5.0))
    if errors:
        raise failed(errors[0])
    agent = _resample_pcm(bytes(agent16), SAMPLE_RATE, rate)
    agent = (agent + bytes(len(padded)))[:len(padded)]
    info = {
        "stack": "vapi", "provider": "vapi", "transport": "vapi.websocket",
        "vapi_call_id": call_id, "assistant_id": target["assistant_id"],
        "caller_side": "pinned_recording",
        "audio_format": {"format": "pcm_s16le", "sample_rate": SAMPLE_RATE, "channels": 1},
        "agent_chunks": play.chunks, "agent_audio_bytes": play.received,
        "interruptions": play.interrupts, "events": events,
        "max_late_ms": round(latest * 1000, 1),
    }
    if agent.count(0) == len(agent):
        what = "no audio" if not play.chunks else "only silence"
        raise failed(
            f"the Vapi assistant sent {what} during the replayed call; a silent agent can "
            "neither yield nor hold the floor, so the contract cannot be judged")
    return agent, info

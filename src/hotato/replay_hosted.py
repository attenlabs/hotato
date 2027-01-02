"""What the hosted replay targets share (``vapi:`` and ``elevenlabs:``).

Both place one billed call per replayed contract over a vendor WebSocket and
play the pinned caller channel into it in real time. The parts that decide
whether a replay can be trusted are the same for both and live here once:

* host-locked HTTP with no redirects and no proxies (:func:`http_json`) and the
  loopback-only base override (:func:`api_base`);
* the playout queue a client would use: agent audio is queued on arrival,
  drained at real-time speed and dropped on an interruption (:class:`Playout`);
* one reader thread, a watchdog, send serialisation and an always-run teardown
  (:class:`CallSession`);
* the pacing loop and its lag guard: a run that falls behind real time is
  refused, because the timing it would record is this machine's (:func:`pace`);
* echo feedback is applied by the caller of :func:`pace` through ``step``;
* the call budget: one stated total for the whole run, one cap over it, for
  either vendor or a mix of both (:func:`check_call_budget`,
  :func:`reserve_calls`).

Nothing here talks to a vendor by itself; each vendor module supplies its
endpoints, headers and message handling.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from . import errors as _errors
from .replay import ReplayError, _is_loopback_ip

__all__ = [
    "DEFAULT_MAX_CALLS", "HOSTED_KINDS", "MAX_LATE_SEC", "CallSession", "Playout",
    "api_base", "check_call_budget", "http_json", "is_loopback_host", "key_problem",
    "pace", "reserve_calls", "socket_port", "url_path",
]

DEFAULT_MAX_CALLS = 20
MAX_EVENTS = 200
MAX_QUEUED_SEC = 120
# How far behind real time this side may fall before the timing it would record
# is its own delay and not the agent's.
MAX_LATE_SEC = 0.25

# target kind -> the name a person reads in "this run places N <name> calls"
HOSTED_KINDS: Dict[str, str] = {"vapi": "Vapi", "elevenlabs": "ElevenLabs"}


def is_loopback_host(host: str) -> bool:
    return host == "localhost" or _is_loopback_ip(host)


def api_base(environ: Mapping[str, str], env_name: str, default: str) -> Tuple[str, bool]:
    """(base URL without a trailing slash, is_loopback). The override is for
    tests against a local stand-in and is refused for any non-loopback host."""
    override = (environ.get(env_name) or "").strip()
    if not override:
        return default, False
    parts = urlsplit(override)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not is_loopback_host(host) \
            or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"{env_name} is for local test servers only: it must be an "
                         "http(s) URL on 127.0.0.1 or localhost")
    return override.rstrip("/"), True


def key_problem(key: str) -> Optional[str]:
    """Why ``key`` cannot go in a header, or None. Only printable ASCII is sent:
    a control or non-ASCII character is refused before any request, and the
    message never carries the key."""
    if any(not 32 < ord(c) < 127 for c in key):
        return "it contains a space, a control character or a non-ASCII character"
    return None


def socket_port(parts: Any) -> Optional[int]:
    """The port of a split socket URL; a malformed one is a :class:`ReplayError`
    (one contract not scorable), never a raw ``ValueError``."""
    try:
        return parts.port
    except ValueError:
        raise ReplayError("the socket URL carries a malformed port; refused") from None


# --- the call budget -----------------------------------------------------------------

def _vendor_names(kinds) -> str:
    seen: List[str] = []
    for k in kinds:
        name = HOSTED_KINDS.get(k)
        if name and name not in seen:
            seen.append(name)
    return " and ".join(seen)


def check_call_budget(target: dict, n_calls: int, max_calls: Optional[int], *,
                      echo: Callable[[str], None],
                      kinds: Optional[List[str]] = None,
                      paid: Optional[bool] = None) -> None:
    """Say how many calls a run will place and refuse (``ValueError``, exit 2)
    when that is more than ``max_calls``. Only a hosted target counts. ``kinds``
    names every vendor in a mixed run; ``paid`` says whether any is billed."""
    if target.get("kind") not in HOSTED_KINDS:
        return
    names = _vendor_names(kinds or [target["kind"]])
    cap = DEFAULT_MAX_CALLS if max_calls is None else int(max_calls)
    if n_calls > cap:
        raise ValueError(
            f"this run would place {n_calls} {names} calls, more than --replay-max-calls {cap}; "
            "raise the cap to allow it")
    is_paid = target.get("paid_calls") if paid is None else paid
    tag = "paid " if is_paid else ""
    echo(f"hotato: this run places {n_calls} {tag}{names} call{'s' if n_calls != 1 else ''} "
         f"(cap {cap}, --replay-max-calls)")


def reserve_calls(replays: List[dict], contracts_path: str, variants: int = 0) -> None:
    """One budget for a whole run: every contract, its ``variants``, and every
    agent in ``replays``, whichever vendor each one is on. Says the total and
    refuses past the cap before any call, then marks each replay so its parts
    do not count again."""
    from . import contract as _contract

    hosted = [r for r in replays if r["target"].get("kind") in HOSTED_KINDS]
    if not hosted:
        return
    per_agent = _contract.count_replayable(
        _contract.discover_bundles(contracts_path)) * (1 + variants)
    check_call_budget(hosted[0]["target"], per_agent * len(hosted),
                      hosted[0].get("max_calls"),
                      echo=lambda line: print(line, file=sys.stderr),
                      kinds=[r["target"]["kind"] for r in hosted],
                      paid=any(r["target"].get("paid_calls") for r in hosted))
    for r in hosted:
        r["calls_reserved"] = True


# --- HTTP (standard library, no redirects, no proxies) ----------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def url_path(url: str) -> str:
    p = urlsplit(url).path
    return re.sub(r"/[0-9a-fA-F-]{16,}", "/<id>", p)


def _detail(doc: Any, keys: Tuple[str, ...]) -> str:
    if not isinstance(doc, dict):
        return ""
    for key in keys:
        msg = doc.get(key)
        if isinstance(msg, dict):
            msg = msg.get("message")
        if isinstance(msg, list):
            msg = "; ".join(str(m.get("msg") if isinstance(m, dict) else m) for m in msg)
        if msg:
            return f": {str(msg)[:200]}"
    return ""


def http_json(vendor: str, method: str, url: str, headers: Mapping[str, str],
              body: Optional[dict], timeout: float, *,
              detail_keys: Tuple[str, ...] = ("message",)) -> dict:
    """One JSON request. ``headers`` carries the credential and goes only to
    ``url``; a redirect is an error, never followed."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    try:
        _errors.check_key_request(url, headers)
    except ValueError as exc:
        if _errors.address_fault(url):
            raise
        # the address is good, so the key is at fault: one call failed
        raise ReplayError(f"could not send {method} {url_path(url)}: {exc}") from None
    req = urllib.request.Request(url, data=data, method=method, headers={
        **headers, "content-type": "application/json", "accept": "application/json"})
    where = url_path(url)
    secrets = [v for v in headers.values() if v]

    def scrub(text: Any) -> str:
        out = str(text)
        for s in secrets:
            out = out.replace(s, "<redacted>")
            out = out.replace(repr(s), "<redacted>")
        return out

    try:
        with _OPENER.open(req, timeout=timeout) as r:  # open-ok: a URL, never a path
            raw = r.read(1 << 20)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = _detail(json.loads(exc.read(4096).decode("utf-8", "replace")), detail_keys)
        except Exception:
            pass
        if 300 <= exc.code < 400:
            raise ReplayError(f"{vendor} answered {method} {where} with a redirect (HTTP {exc.code}); "
                              "redirects are never followed") from exc
        raise ReplayError(f"{vendor} refused {method} {where}: HTTP {exc.code}{detail}") from exc
    except ValueError as exc:
        # http.client quotes a bad header value in its message: never repeat it
        raise ReplayError(f"could not send {method} {where}: the request could not be built "
                          "(a header value is not valid)") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ReplayError(f"could not reach {vendor} for {method} {where} ({scrub(reason)})") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise ReplayError(f"{vendor} answered {method} {where} with something that is not JSON") from exc
    if not isinstance(doc, dict):
        raise ReplayError(f"{vendor} answered {method} {where} with a non-object JSON body")
    return doc


# --- playout -------------------------------------------------------------------------

class Playout:
    """Agent audio as a client plays it: queued on arrival, drained at real
    time, dropped on an interruption. PCM16LE mono at ``sample_rate``."""

    def __init__(self, sample_rate: int):
        self._rate = sample_rate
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
                limit = MAX_QUEUED_SEC * self._rate * 2
                if len(self._buf) > limit:
                    del self._buf[:len(self._buf) - limit]

    def clear(self) -> None:
        with self._lock:
            self.interrupts += 1
            self.dropped += len(self._buf)
            self._buf.clear()
            # Taken as given: what follows an interruption starts on a whole sample.
            self._odd = b""

    def take(self, n: int) -> bytes:
        with self._lock:
            out = bytes(self._buf[:n])
            del self._buf[:n]
        return out + bytes(n - len(out))


# --- one call's socket ------------------------------------------------------------------

class CallSession:
    """The reader thread, watchdog and teardown around one vendor socket.

    ``on_binary(data)`` and ``on_json(doc)`` are the vendor's handlers; both run
    on the reader thread. ``on_json`` returns the event name to log. ``goodbye``
    runs once at teardown, before the socket is closed, to end the call the
    vendor's way (it may be a no-op: closing the socket then ends it)."""

    def __init__(self, client: Any, vendor: str, clock: Callable[[], float],
                 on_binary: Callable[[bytes], None],
                 on_json: Callable[[Any], str],
                 goodbye: Optional[Callable[["CallSession"], None]] = None):
        self.client = client
        self.vendor = vendor
        self.clock = clock
        self._on_binary = on_binary
        self._on_json = on_json
        self._goodbye = goodbye
        self.errors: List[str] = []
        self.events: List[dict] = []
        self.closing = threading.Event()
        self.sent_all = threading.Event()
        self.t0_box: List[float] = []
        self._send_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._watchdog: Optional[threading.Timer] = None

    def note(self, kind: str) -> None:
        if len(self.events) < MAX_EVENTS:
            t = round(self.clock() - self.t0_box[0], 3) if self.t0_box else None
            self.events.append({"t": t, "type": kind})

    def send_text(self, text: str) -> None:
        with self._send_lock:
            self.client.send_text(text)

    def send_binary(self, data: bytes) -> None:
        with self._send_lock:
            self.client.send_binary(data)

    def _reader(self) -> None:
        client = self.client
        try:
            while True:
                msg = client.receive()
                if msg.kind == "close":
                    if not self.closing.is_set() and not self.sent_all.is_set():
                        self.errors.append(
                            f"{self.vendor} closed the call socket before the caller audio ended")
                    return
                if msg.kind == "binary":
                    if self.t0_box:
                        self._on_binary(bytes(msg.data))
                    continue
                try:
                    doc = json.loads(msg.data)
                except ValueError:
                    self.note("(unparseable text frame)")
                    continue
                self.note(self._on_json(doc))
        except Exception as exc:  # a socket error once the call is under way
            if not self.closing.is_set() and not self.sent_all.is_set():
                self.errors.append(
                    f"the {self.vendor} call socket failed mid-call ({type(exc).__name__}: {exc})")

    def start(self, thread_name: str, watchdog_sec: float) -> None:
        self.client.set_deadline(None)
        if hasattr(self.client, "set_timeout"):
            self.client.set_timeout(None)
        self._watchdog = threading.Timer(watchdog_sec, self.client.abort)
        self._watchdog.daemon = True
        self._thread = threading.Thread(target=self._reader, name=thread_name, daemon=True)
        self._thread.start()
        self._watchdog.start()

    def end(self, timeout: float) -> None:
        """Always run: end the call, close the socket, stop the reader."""
        self.closing.set()
        if self._watchdog is not None:
            self._watchdog.cancel()
        try:
            self.client.set_deadline(self.clock() + min(timeout, 5.0))
            if self._goodbye is not None:
                self._goodbye(self)
            self.client.close()
        except Exception:
            try:
                self.client.abort()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=min(timeout, 5.0))


# --- the pacing loop ----------------------------------------------------------------------

def pace(n_frames: int, dt: float, t0: float, *, clock: Callable[[], float],
         sleep: Callable[[float], None], max_late_sec: float,
         step: Callable[[int], None], session: CallSession,
         fail: Callable[[str, bool], Exception]) -> float:
    """Run ``step(i)`` for frame ``i`` no earlier than ``t0 + i * dt``. Raises
    ``fail(message, look_up)`` when this machine falls more than
    ``max_late_sec`` behind real time or the reader reported an error. Returns
    the worst lag seen, in seconds."""
    latest = 0.0
    for i in range(n_frames):
        wait = t0 + i * dt - clock()
        if wait > 0:
            sleep(wait)
        latest = max(latest, clock() - (t0 + i * dt))
        if latest > max_late_sec:
            raise fail(
                f"this machine fell {latest * 1000:.0f} ms behind real time during the call, "
                "so its timing cannot be scored; run it again on a less busy machine", False)
        if session.errors:
            raise fail(session.errors[0], True)
        step(i)
    return latest

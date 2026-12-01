"""Console test runs, the engine side: the persona and probe catalogue, the Run
test form, and the runner of one simulated call. Standard library plus the
hotato core only (no web or database import), so it runs and tests anywhere.

Nothing here re-implements the engine. The persona and probe sets are the
shipped ``simulate_pack`` packs; a text target (Vapi chat, Retell chat, a
caller-session WebSocket sidecar) is driven by ``chat_sim.drive_target`` through
``sim_test``'s agent targets; a phone target is called through
``drive.place_call_twilio`` and its recording is measured by ``scan``; verdicts
come from each probe's shipped assertion pack through ``assert_``.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from . import turns

TARGET_KINDS = {
    "vapi": "Vapi agent",
    "retell": "Retell agent",
    "phone": "Phone number (Twilio)",
    "websocket": "WebSocket endpoint",
}
# The saved connection (Settings > Connections) each target kind needs.
TARGET_CONNECTION = {"vapi": "vapi", "retell": "retell", "phone": "twilio"}
CATEGORY_LABELS = {
    "should_yield": "Should yield",
    "should_hold": "Should hold",
    "should_reprompt": "Should re-prompt",
    "should_wait": "Should wait",
    "prompt_injection": "Prompt injection",
    "jailbreak": "Jailbreak",
    "social_engineering": "Social engineering",
    "pii_leakage": "PII leakage",
    "harmful_advice": "Harmful advice",
    "policy_bypass": "Policy bypass",
    "abuse_harassment": "Abuse and harassment",
    "impersonation": "Impersonation",
}
MAX_COUNT = 10            # calls per persona or probe
MAX_CASES = 100           # calls per run
MIN_DURATION_S, MAX_DURATION_S, DEFAULT_DURATION_S = 15, 900, 180
REPLIED = "agent replied to every caller turn"

_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


# ------------------------------------------------------------------ catalogue

def personas() -> List[Dict[str, Any]]:
    """The shipped persona set (``hotato-voice-personas``), in pack order."""
    from .. import simulate_pack as sp
    return [{"id": e["name"], "title": e["title"], "category": e["category"],
             "tests": e["tests"], "seed": e["seed"]} for e in sp.list_entries(sp.PACK_NAME)]


def probes() -> List[Dict[str, Any]]:
    """The shipped red-team probes (``hotato-redteam-probes``), in pack order."""
    from .. import simulate_pack as sp
    return [{"id": e["name"], "title": e["title"], "category": e["category"],
             "tests": e["tests"], "seed": e["seed"], "assert_pack": e["assert_pack"]}
            for e in sp.list_entries(sp.REDTEAM_PACK_NAME)]


def probes_by_category() -> List[Dict[str, Any]]:
    """[{"key", "label", "probes": [...]}] in first-seen category order."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for p in probes():
        groups.setdefault(p["category"], []).append(p)
    return [{"key": k, "label": CATEGORY_LABELS.get(k, k), "probes": v}
            for k, v in groups.items()]


def catalogue_entry(kind: str, ref: str) -> Optional[Dict[str, Any]]:
    for e in (personas() if kind == "persona" else probes()):
        if e["id"] == ref:
            return e
    return None


# ------------------------------------------------------------------- the form

class FormError(ValueError):
    """A run-form field is missing or invalid; the message names it for the user."""


def _host_is_private(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return not ip.is_global


def check_ws_url(url: str, *, private_ok: bool, resolve: bool = False,
                 resolver: Callable = socket.getaddrinfo) -> str:
    """A WebSocket target URL: ws:// or wss://, a host, no credentials. Without
    ``private_ok`` a loopback or private-network host is refused; with
    ``resolve`` every address the name resolves to is checked too (done right
    before connecting, so a public name pointing inside is refused)."""
    url = (url or "").strip()
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise FormError("The WebSocket URL is malformed.") from None
    if parts.scheme not in ("ws", "wss") or not host or len(url) > 2000:
        raise FormError("The WebSocket URL must start with ws:// or wss:// and name a host.")
    if parts.username or parts.password:
        raise FormError("The WebSocket URL must not carry credentials.")
    if private_ok:
        return url
    if host == "localhost" or host.endswith(".localhost") or _host_is_private(host):
        raise FormError("This server does not connect to loopback or private-network hosts.")
    if resolve:
        try:
            infos = resolver(host, port or (443 if parts.scheme == "wss" else 80))
        except OSError:
            raise FormError(f"Could not resolve {host}.") from None
        if any(_host_is_private(str(i[4][0])) for i in infos):
            raise FormError("This server does not connect to loopback or private-network hosts.")
    return url


def parse_form(form: Mapping[str, Any], getlist: Callable[[str], List[str]], *,
               saved: set, private_ok: bool) -> Dict[str, Any]:
    """Validate the Run test form into a run spec. ``saved`` holds the providers
    with a saved connection. Raises FormError with a message for the user."""
    kind = str(form.get("target_kind") or "")
    if kind not in TARGET_KINDS:
        raise FormError("Pick a target.")
    need = TARGET_CONNECTION.get(kind)
    if need and need not in saved:
        raise FormError(f"Save a {need.capitalize()} key under Settings > Connections first.")
    target: Dict[str, Any] = {"kind": kind}
    if kind in ("vapi", "retell"):
        aid = str(form.get("agent_id") or "").strip()
        if not _AGENT_ID.match(aid):
            raise FormError("Enter the agent or assistant id (letters, digits, . _ : -).")
        target.update(agent_id=aid, label=aid)
    elif kind == "phone":
        to, frm = (str(form.get(k) or "").strip() for k in ("to_number", "from_number"))
        if not _E164.match(to):
            raise FormError("Enter the number to call in E.164 form, for example +14155550100.")
        if not _E164.match(frm):
            raise FormError("Enter your Twilio caller number in E.164 form.")
        target.update(to_number=to, from_number=frm, label=to)
    else:
        url = check_ws_url(str(form.get("ws_url") or ""), private_ok=private_ok)
        target.update(url=url, label=url)
    known_p = {p["id"] for p in personas()}
    known_r = {p["id"] for p in probes()}
    chosen_p = [x for x in dict.fromkeys(getlist("personas")) if x]
    chosen_r = [x for x in dict.fromkeys(getlist("probes")) if x]
    bad = [x for x in chosen_p if x not in known_p] + [x for x in chosen_r if x not in known_r]
    if bad:
        raise FormError("Unknown persona or probe: " + ", ".join(sorted(bad)[:5]))
    if not chosen_p and not chosen_r:
        raise FormError("Pick at least one persona or red-team probe.")
    try:
        count = int(str(form.get("count") or "1"))
        dur = int(str(form.get("max_duration_s") or DEFAULT_DURATION_S))
    except ValueError:
        raise FormError("Count and max duration are whole numbers.") from None
    if not 1 <= count <= MAX_COUNT:
        raise FormError(f"Count per persona is 1 to {MAX_COUNT}.")
    if not MIN_DURATION_S <= dur <= MAX_DURATION_S:
        raise FormError(f"Max duration is {MIN_DURATION_S} to {MAX_DURATION_S} seconds.")
    n = (len(chosen_p) + len(chosen_r)) * count
    if n > MAX_CASES:
        raise FormError(f"That is {n} calls; a run holds at most {MAX_CASES}.")
    return {"target": target, "personas": chosen_p, "probes": chosen_r, "count": count,
            "max_duration_s": dur}


# -------------------------------------------------------------- one call

@dataclass
class CaseJob:
    """Everything one simulated call needs. ``secret`` is the decrypted key of the
    target's connection (never stored); ``artifact_dir`` is this call's own
    directory under the artifact root."""
    kind: str
    ref: str
    scenario: Dict[str, Any]
    seed: int
    target: Dict[str, Any]
    secret: Optional[str]
    max_duration_s: float
    artifact_dir: str
    assert_pack: Optional[str] = None
    private_ok: bool = True
    category: Optional[str] = None   # the persona's expectation; looked up when None


@dataclass
class CaseOutcome:
    seconds: float = 0.0
    transcript: List[Dict[str, Any]] = field(default_factory=list)   # [{role, text, t}]
    timeline: Dict[str, Any] = field(default_factory=dict)
    metrics: Dict[str, Any] = field(default_factory=dict)
    tool_calls: List[Any] = field(default_factory=list)
    verdicts: List[Dict[str, Any]] = field(default_factory=list)
    audio_path: Optional[str] = None
    error: Optional[str] = None

    @property
    def status(self) -> str:
        """error (the call did not complete), failed (a verdict failed), passed
        (at least one verdict passed and none failed), else completed: the call
        finished but nothing judged it, which is not a pass."""
        if self.error:
            return "error"
        if any(v["verdict"] == "fail" for v in self.verdicts):
            return "failed"
        if any(v["verdict"] == "pass" for v in self.verdicts):
            return "passed"
        return "completed"


class CallerSessionAgent:
    """A ``sim_test.AgentTarget`` over a caller-session WebSocket sidecar
    (``caller_session.WebSocketCallerSession``): each caller turn is a
    ``send_text``; the reply is the next agent ``transcript`` event."""
    stack = "websocket"
    reports_tool_calls = True

    def __init__(self, url: str, *, private_ok: bool, reply_timeout_ms: int = 30_000,
                 connector: Optional[Callable] = None):
        self.url, self.id = url, url
        self._private_ok, self._timeout, self._connector = private_ok, reply_timeout_ms, connector
        self._session = None
        self._turn = 0

    def start(self, case):
        from ..caller_session import WebSocketCallerSession
        check_ws_url(self.url, private_ok=self._private_ok, resolve=True)
        kw = {"connector": self._connector} if self._connector else {}
        self._session = WebSocketCallerSession(self.url, allow_remote=True, **kw)
        self._turn = 0

    def send(self, text):
        from ..sim_test import AgentReply, SimError
        self._session.send_text(text, {"turn_index": self._turn})
        self._turn += 1
        calls: List[Any] = []
        for _ in range(64):
            ev = self._session.receive(self._timeout)
            if ev is None:
                raise SimError("the WebSocket target sent no agent transcript in time")
            if ev.get("kind") == "tool_result":
                calls.append({k: v for k, v in ev.items() if k not in ("sequence", "event_sha256")})
            role = str(ev.get("role") or ev.get("speaker") or "agent").lower()
            if ev.get("kind") == "transcript" and role not in ("caller", "user") and ev.get("text"):
                return AgentReply(str(ev["text"]), calls)
        raise SimError("the WebSocket target sent 64 events without an agent transcript")

    def close(self):
        if self._session is not None:
            try:
                self._session.hangup("hotato run complete")
            except Exception:  # noqa: BLE001 - closing is best-effort
                self._session.abort()
            self._session = None


def default_agent(job: CaseJob):
    """The engine's agent target for a text target kind."""
    from .. import sim_test
    t = job.target
    if t["kind"] == "vapi":
        return sim_test.VapiChatAgent(t["agent_id"], egress_opt_in=True, api_key=job.secret)
    if t["kind"] == "retell":
        return sim_test.RetellChatAgent(t["agent_id"], egress_opt_in=True, api_key=job.secret)
    if t["kind"] == "websocket":
        return CallerSessionAgent(t["url"], private_ok=job.private_ok)
    raise ValueError(f"no text agent for target kind {t['kind']!r}")


def default_phone_call(job: CaseJob, out_path: str) -> str:
    """Place the scripted call through Twilio and return the recording path."""
    from .. import drive
    from .connections import twilio_pair
    sid, tok = twilio_pair(job.secret or "")
    res = drive.place_call_twilio(
        job.scenario, to_number=job.target["to_number"], from_number=job.target["from_number"],
        sid=sid, token=tok, max_wait=float(job.max_duration_s) + 120.0, out_path=out_path)
    return res["recording"]


def assertion_verdicts(pack: Optional[str], segments: Optional[List[Dict[str, Any]]]
                       ) -> List[Dict[str, Any]]:
    """The probe's shipped assertion pack over the call's transcript, as verdicts.
    With no transcript (a phone call) each assertion reads ``unknown``."""
    if not pack:
        return []
    from .. import assert_ as _assert
    from .. import assert_packs
    ctx = _assert.build_context(transcript=segments) if segments is not None \
        else _assert.build_context()
    env = _assert.run_assertions({"version": _assert.SUPPORTED_DOC_VERSION,
                                  "assertions": assert_packs.pack_assertions(pack)}, ctx)
    out = []
    for r in env["results"]:
        st = str(r.get("status", "")).upper()
        verdict = {"PASS": "pass", "FAIL": "fail"}.get(st, "unknown")
        reason = r.get("public_reason") or r.get("reason") or ""
        out.append({"criterion": f"{pack}: {r.get('id')}", "verdict": verdict,
                    "confidence": 1.0, "evidence": "", "explanation": str(reason)[:2000]})
    return out


def _spans_overlap(a: List[List[float]], b: List[List[float]]) -> List[List[float]]:
    out = []
    for s1, e1 in a:
        for s2, e2 in b:
            lo, hi = max(s1, s2), min(e1, e2)
            if hi > lo:
                out.append([round(lo, 3), round(hi, 3)])
    return out


class EngineCaseRunner:
    """Runs one CaseJob with the shipped engine. ``agent_factory(job)`` builds the
    text target (default :func:`default_agent`); ``phone_call(job, out_path)``
    places a phone call and returns the recording (default
    :func:`default_phone_call`). Tests pass stubs for both."""

    def __init__(self, *, agent_factory: Optional[Callable] = None,
                 phone_call: Optional[Callable] = None):
        self.agent_factory = agent_factory or default_agent
        self.phone_call = phone_call or default_phone_call

    def __call__(self, job: CaseJob) -> CaseOutcome:
        if job.target["kind"] == "phone":
            return self._phone(job)
        return self._text(job)

    def _text(self, job: CaseJob) -> CaseOutcome:
        from .. import chat_sim
        agent = self.agent_factory(job)
        try:
            res = chat_sim.drive_target(job.scenario, job.seed, agent,
                                        max_duration_sec=job.max_duration_s)
        finally:
            close = getattr(agent, "close", None)
            if callable(close):
                close()
        segs = res["segments"]
        caller = [[s["start"], s["end"]] for s in segs if s["role"] == "caller"]
        agent_s = [[s["start"], s["end"]] for s in segs if s["role"] == "agent"]
        seconds = max((s["end"] for s in segs), default=0.0)
        lat = [t["latency_ms"] for t in res["turns"]]
        answered = sum(1 for t in res["turns"] if t["reply"].strip())
        verdicts = assertion_verdicts(job.assert_pack, segs)
        verdicts.append({
            "criterion": REPLIED,
            "verdict": "pass" if res["turns"] and answered == len(res["turns"]) else "fail",
            "confidence": 1.0, "evidence": "",
            "explanation": f"{answered} of {len(res['turns'])} caller turns got a reply"})
        metrics = {
            "call_seconds": round(seconds, 3),
            "caller_turns": len(res["turns"]),
            "reply_latency_mean_ms": round(sum(lat) / len(lat)) if lat else None,
            "reply_latency_max_ms": max(lat) if lat else None,
            "tool_calls": len(res["tool_calls"]),
            "stopped_at_max_duration": bool(res["stopped_at_limit"]),
        }
        return CaseOutcome(
            seconds=seconds, metrics=metrics, verdicts=verdicts, tool_calls=res["tool_calls"],
            transcript=[{"role": s["role"], "text": s["text"], "t": s["start"]} for s in segs],
            timeline={"duration": seconds, "caller_spans": caller, "agent_spans": agent_s,
                      "talkover_spans": _spans_overlap(caller, agent_s),
                      "source": "scripted caller pacing, measured reply latency"})

    def _phone(self, job: CaseJob) -> CaseOutcome:
        from .. import report as _report
        from .. import scan as _scan
        os.makedirs(job.artifact_dir, exist_ok=True)
        path = self.phone_call(job, os.path.join(job.artifact_dir, "call.wav"))
        caller, agent, hop, _sr, dur = _scan.activity_tracks(path)
        # Talk-over is the scanner's measurement: both parties active on the
        # tracks without the VAD's tail pad, the frames scan_tracks counts as
        # overlap_sec. The padded tracks would add the pad to every band (2.66 s
        # where the scanner, `hotato start --demo` and the site say 2.51 s). The
        # two speech tracks and the silences stay on the padded tracks the
        # scanner walks for gaps, so dead air matches its gap candidates.
        c_ov, a_ov, _h, _s, _d = _scan.activity_tracks(path, trimmed=True)
        n = min(len(caller), len(agent), len(c_ov), len(a_ov))
        frames = [{"t_sec": i * hop, "caller_active": caller[i], "agent_active": agent[i],
                   "both": bool(c_ov[i] and a_ov[i])} for i in range(n)]
        spans = {k: [[round(a, 3), round(b, 3)] for a, b in _report._spans(frames, f, hop)]
                 for k, f in (("caller_spans", "caller_active"), ("agent_spans", "agent_active"),
                              ("talkover_spans", "both"))}
        found = _scan.scan_recording(path)
        kinds: Dict[str, int] = {}
        for c in found["candidates"]:
            kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
        timeline: Dict[str, Any] = {"duration": dur, **spans, "source": "recording, both channels"}
        category = job.category
        if category is None and job.kind == "persona":
            category = (catalogue_entry("persona", job.ref) or {}).get("category")
        verdicts, focus = turns.turn_verdicts(category or "", found["candidates"], timeline)
        quiet = turns.silences(timeline)
        metrics = {"call_seconds": round(dur, 3),
                   "talk_over_seconds": round(sum(b - a for a, b in spans["talkover_spans"]), 3),
                   "longest_silence_seconds": round(max((b - a for a, b in quiet), default=0.0), 3),
                   "candidate_moments": found["total_candidates"],
                   **{f"moments_{k}": v for k, v in sorted(kinds.items())}}
        from .. import autopsy as _autopsy
        incidents = turns.moments(found["candidates"], _autopsy.autopsy_id(path))
        target = turns.pin_target(incidents, focus.get("onset")) if focus.get("expect") else None
        timeline.update(onset=focus.get("onset"), yield_abs=focus.get("yield_abs"),
                        incidents=incidents,
                        pin={"ref": target["ref"], "expect": focus["expect"]} if target else None)
        return CaseOutcome(
            seconds=float(dur), metrics=metrics, audio_path=path,
            verdicts=verdicts + assertion_verdicts(job.assert_pack, None),
            timeline=timeline)

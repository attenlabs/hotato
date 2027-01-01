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

import json
import os
import re
import socket
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from ..notify import address_is_private as _host_is_private
from . import turns
from .scenario_checks import check_lines, show_replies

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
    target = parse_target(form, saved=saved, private_ok=private_ok)
    return _parse_selection(form, getlist, target)


def parse_target(form: Mapping[str, Any], *, saved: set, private_ok: bool) -> Dict[str, Any]:
    """The target fields of a run form (kind plus its id, numbers or URL)."""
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
    return target


def _parse_selection(form: Mapping[str, Any], getlist: Callable[[str], List[str]],
                     target: Dict[str, Any]) -> Dict[str, Any]:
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
        """A failed check wins. A pass requires a verdict on every check."""
        if self.error:
            return "error"
        if any(v["verdict"] == "fail" for v in self.verdicts):
            return "failed"
        if self.metrics.get("stopped_at_max_duration") or self.metrics.get("replies_incomplete"):
            return "completed"
        if self.verdicts and all(v["verdict"] == "pass" for v in self.verdicts):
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
        self.replies_incomplete = False

    _REPLY_QUIET_MS = 1_500
    _FINAL_QUIET_MS = 3_000

    def _read_replies(self, calls, quiet_ms, started=None):
        import time

        from .. import reply_runs
        from ..caller_session import CallerSessionError
        from ..sim_test import SimError
        from ..websocket_transport import WebSocketError, WebSocketProtocolError, WebSocketTimeout

        messages = []
        latency_ms = None
        waiting = time.monotonic()
        current = self._turn - 1

        # No supplied event proves that the agent has finished this turn.
        # Receiving one or more messages is not proof of completeness.
        for _ in range(64):
            timeout_ms = quiet_ms
            if started is not None and latency_ms is None:
                elapsed = (time.monotonic() - waiting) * 1000
                timeout_ms = int(self._timeout) - int(elapsed)
                if timeout_ms <= 0:
                    break
            try:
                ev = self._session.receive(timeout_ms)
            except (WebSocketProtocolError, WebSocketTimeout):
                raise
            except (CallerSessionError, WebSocketError) as exc:
                if started is not None and not messages:
                    raise
                # A target may hang up after its last reply. A proper close
                # ends the replies; a dropped line may have cut one off.
                self._ended = True
                if not isinstance(exc, CallerSessionError):
                    self.replies_incomplete = True
                break
            if ev is None:
                break

            kind = ev.get("kind")
            if kind not in ("tool_result", "transcript"):
                continue
            if kind == "transcript":
                role = ev.get("role") or ev.get("speaker") or "agent"
                if reply_runs.role_name(role) != "agent":
                    continue
                if not isinstance(ev.get("text"), str) or not ev["text"].strip():
                    self.replies_incomplete = True
                    continue

            metadata = ev.get("metadata")
            tags = [obj["turn_index"] for obj in (ev, metadata)
                    if isinstance(obj, dict) and "turn_index" in obj]
            index = tags[0] if tags else current
            if any(type(t) is not int or not 0 <= t <= current or t != index for t in tags):
                raise SimError(
                    "An agent reply belongs to another turn. "
                    "The call could not be checked reliably."
                )
            if kind == "tool_result":
                calls.append({
                    k: v for k, v in ev.items()
                    if k not in ("sequence", "event_sha256")
                })
                continue
            if started is None or index != current:
                self.replies_incomplete = True
                self._late.setdefault(index, []).append(str(ev["text"]))
                continue
            if latency_ms is None:
                latency_ms = max(0, round((time.monotonic() - started) * 1000))
            messages.append(str(ev["text"]))
        else:
            self.replies_incomplete = True
        return messages, latency_ms

    def finish_replies(self, out):
        if not self._turn:
            return
        if not self._ended:
            self._read_replies(out["tool_calls"], self._FINAL_QUIET_MS)
        if not self._late:
            return
        segments = [s for s in out["segments"] if s["role"] == "agent"]
        for index, extra in self._late.items():
            reply = "\n".join([out["turns"][index]["reply"]] + extra)
            out["turns"][index]["reply"] = reply
            segments[index]["text"] = reply

    def send(self, text):
        import time

        from ..sim_test import AgentReply, SimError

        calls = []
        if self._turn:
            # receive() accepts no zero timeout. Poll before sending again.
            if not self._ended:
                self._read_replies(calls, 1)
            if self._ended:
                raise SimError("The target hung up before the script finished.")
        else:
            self._late, self._ended = {}, False
        started = time.monotonic()
        self._session.send_text(text, {"turn_index": self._turn})
        self._turn += 1
        messages, latency_ms = self._read_replies(calls, self._REPLY_QUIET_MS, started)
        if not messages:
            raise SimError("The target sent no agent reply in time.")

        return AgentReply("\n".join(messages), calls, latency_ms=latency_ms)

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


def assertion_verdicts(pack: Optional[str], segments: Optional[List[Dict[str, Any]]],
                       replies_incomplete: bool = False) -> List[Dict[str, Any]]:
    """The probe's shipped assertion pack over the call's transcript, as verdicts.
    With no transcript (a phone call) each assertion reads ``unknown``. With
    replies that may be missing, only a phrase that was found can still pass."""
    if not pack:
        return []
    from .. import assert_ as _assert
    from .. import assert_packs
    ctx = _assert.build_context(transcript=segments) if segments is not None \
        else _assert.build_context()
    rules = assert_packs.pack_assertions(pack)
    env = _assert.run_assertions({"version": _assert.SUPPORTED_DOC_VERSION,
                                  "assertions": rules}, ctx)
    found = {a.get("id") for a in rules if a.get("kind") == "phrase" and not a.get("absent")}
    out = []
    for r in env["results"]:
        st = str(r.get("status", "")).upper()
        verdict = {"PASS": "pass", "FAIL": "fail"}.get(st, "unknown")
        reason = r.get("public_reason") or r.get("reason") or ""
        if replies_incomplete and verdict == "pass" and r.get("id") not in found:
            verdict, reason = "unknown", "Some agent replies may be missing. Check the full call."
        out.append({"criterion": f"{pack}: {r.get('id')}", "verdict": verdict,
                    "confidence": 1.0, "evidence": "", "explanation": str(reason)[:2000]})
        if r.get("reply_rows"):
            show_replies(out[-1], [(n - 1, segments[n - 1]) for n in r["reply_rows"]])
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
    :func:`default_phone_call`). Tests pass stubs for both. ``clock`` times a text
    target's replies (default: the wall clock)."""

    def __init__(self, *, agent_factory: Optional[Callable] = None,
                 phone_call: Optional[Callable] = None,
                 clock: Optional[Callable[[], float]] = None):
        self.agent_factory = agent_factory or default_agent
        self.phone_call = phone_call or default_phone_call
        self.clock = clock

    def __call__(self, job: CaseJob) -> CaseOutcome:
        if job.target["kind"] == "phone":
            return self._phone(job)
        return self._text(job)

    def _text(self, job: CaseJob) -> CaseOutcome:
        from .. import chat_sim
        agent = self.agent_factory(job)
        try:
            kw = {"clock": self.clock} if self.clock is not None else {}
            res = chat_sim.drive_target(job.scenario, job.seed, agent,
                                        max_duration_sec=job.max_duration_s, **kw)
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
        incomplete = bool(getattr(agent, "replies_incomplete", False))
        verdicts = assertion_verdicts(job.assert_pack, segs, incomplete or res["stopped_at_limit"])
        verdicts.append({
            "criterion": REPLIED,
            "verdict": ("fail" if answered < len(res["turns"]) else
                        "unknown" if res["stopped_at_limit"] or not res["turns"] else "pass"),
            "confidence": 1.0, "evidence": "",
            "explanation": ("The call reached its time limit before the script finished."
                            if res["stopped_at_limit"] and answered == len(res["turns"])
                            else f"{answered} of {len(res['turns'])} caller turns got a reply")})
        metrics = {
            "call_seconds": round(seconds, 3),
            "caller_turns": len(res["turns"]),
            "reply_latency_mean_ms": round(sum(lat) / len(lat)) if lat else None,
            "reply_latency_max_ms": max(lat) if lat else None,
            "tool_calls": len(res["tool_calls"]),
            "stopped_at_max_duration": bool(res["stopped_at_limit"]),
            "replies_incomplete": incomplete,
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
        # The drawn tracks are the ones the scanner measures on, so every number
        # on the page is the scanner's. Speech and silences: the tracks without
        # the VAD's tail pad, the boundaries the scanner reads gap and stop
        # times from, so a silence bar equals its gap_sec. Talk-over: both
        # parties active on those tracks with pauses up to burst_bridge_sec
        # filled, the frames scan_tracks counts as overlap_sec, so a comma
        # pause does not split one talk-over band in two.
        caller, agent, hop, _sr, dur = _scan.activity_tracks(path, trimmed=True)
        c_ov, a_ov, *_rest = _scan.activity_tracks(path, trimmed=True, bridged=True)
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
        # The yield/hold verdicts read every moment the scan saw: the listed
        # incidents and the unlisted evidence (prompt yields, held backchannels).
        moments = sorted(found["candidates"] + found["unlisted"], key=lambda c: c["t_sec"])
        verdicts, focus = turns.turn_verdicts(category or "", moments, timeline)
        verdicts = turns.without_unclear_passes(verdicts, found["signal_check"])
        quiet = turns.silences(timeline)
        metrics = {"call_seconds": round(dur, 3),
                   "talk_over_seconds": round(sum(b - a for a, b in spans["talkover_spans"]), 3),
                   "longest_silence_seconds": round(max((b - a for a, b in quiet), default=0.0), 3),
                   "candidate_moments": found["total_candidates"],
                   **{f"moments_{k}": v for k, v in sorted(kinds.items())}}
        from .. import autopsy as _autopsy
        incidents = turns.moments(found["candidates"], _autopsy.autopsy_id(path))
        target = turns.pin_target(incidents, focus.get("onset")) if focus.get("expect") else None
        # A stop for one short word is no incident of the listing, but here the
        # persona says which word it was, so its moment is pinned by its time.
        noted = None if target or not focus.get("expect") else turns.pin_target(
            turns.moments(found["unlisted"], None), focus["onset"])
        timeline.update(onset=focus.get("onset"), yield_abs=focus.get("yield_abs"),
                        incidents=incidents,
                        pin={"ref": target["ref"], "expect": focus["expect"]} if target else
                        {"ref": None, "expect": focus["expect"], "moment": noted} if noted else None)
        return CaseOutcome(
            seconds=float(dur), metrics=metrics, audio_path=path,
            verdicts=verdicts + assertion_verdicts(job.assert_pack, None),
            timeline=timeline)


# ------------------------------------------------------------ saved scenarios
#
# Saved scenarios keep their original case fields for YAML round trips.
# Library scripts are recognised by their persona text.

SCENARIO_KINDS = {"scenario": "Scenario", "redteam": "Red-team probe"}
CASE_KEYS = ("name", "persona", "goal", "success_criteria", "forbidden",
             "expected_tool_calls", "max_turns", "repeat", "variables")
CUSTOM = "custom"
MAX_SCRIPT_LINES = 50
MAX_IMPORT = 200
MAX_IMPORT_BYTES = 500_000
# Text targets whose replies carry the tool calls the agent made; a target not
# listed here reads "unknown" for an expected tool call it never reports.
REPORTS_TOOL_CALLS = ("retell", "websocket")


def library_persona_text(entry: Dict[str, Any]) -> str:
    """The persona text a scenario built on a shipped persona or probe carries."""
    return f"{entry['title']}. {entry['tests']}"


def library_match(persona_text: str):
    """(kind, entry) for persona text equal to a shipped persona's or probe's
    library text, else None."""
    t = (persona_text or "").strip()
    for e in personas():
        if library_persona_text(e) == t:
            return "scenario", e
    for e in probes():
        if library_persona_text(e) == t:
            return "redteam", e
    return None


def library_spec(kind: str, ref: str) -> Dict[str, Any]:
    """A new scenario built on one shipped persona (kind scenario) or red-team
    probe (kind redteam). Raises FormError for an unknown reference."""
    e = catalogue_entry("persona" if kind == "scenario" else "probe", ref)
    if e is None or kind not in SCENARIO_KINDS:
        raise FormError("Unknown persona or probe.")
    outcome = turns.EXPECTS.get(e["category"]) or e["tests"]
    return {"kind": kind, "name": e["title"][:200], "persona_ref": e["id"],
            "persona": library_persona_text(e), "goal": e["tests"],
            "success_criteria": [outcome[:1].upper() + outcome[1:]], "forbidden": [],
            "expected_tool_calls": [], "max_turns": 12, "repeat": 1, "variables": {}}


def case_from_spec(spec: Mapping[str, Any]) -> Dict[str, Any]:
    """The saved case document, in CLI field order."""
    out: Dict[str, Any] = {}
    for k in CASE_KEYS:
        v = spec.get(k)
        if k in ("success_criteria", "forbidden", "expected_tool_calls"):
            v = list(v or [])
        elif k == "variables":
            v = dict(v or {})
        out[k] = v
    return out


def spec_from_case(doc: Any, where: str = "case") -> Dict[str, Any]:
    """Validate a case document with the CLI's own parser and return the
    scenario fields. Persona and goal keep their ``{{variable}}`` references, so
    exporting the scenario writes back what was imported. Raises FormError."""
    from .. import sim_test
    try:
        parsed = sim_test.parse_case(doc, where, default_name="")
    except sim_test.SimError as exc:
        raise FormError(str(exc)) from None
    if not parsed["name"]:
        raise FormError(f"{where}: name is required")
    persona = doc["persona"].strip()
    hit = library_match(persona)
    return {"kind": hit[0] if hit else "scenario",
            "persona_ref": hit[1]["id"] if hit else None,
            "name": parsed["name"][:200], "persona": persona, "goal": doc["goal"].strip(),
            "success_criteria": parsed["success_criteria"], "forbidden": parsed["forbidden"],
            "expected_tool_calls": parsed["expected_tool_calls"],
            "max_turns": parsed["max_turns"], "repeat": parsed["repeat"],
            "variables": parsed["variables"]}


# A YAML comment (the CLI ignores it) that keeps a custom red-team probe on the
# Red-team tab through an export and re-import; a library probe is recognised
# by its persona text instead.
REDTEAM_MARK = "# hotato console: red-team probe"
CUSTOM_MARK = "# hotato console: custom caller script"


def dump_yaml(spec: Mapping[str, Any]) -> str:
    """The scenario as a YAML case file."""
    from .. import sim_test
    head = REDTEAM_MARK + "\n" if spec.get("kind") == "redteam" and not spec.get("persona_ref") else ""
    if not spec.get("persona_ref") and library_match(spec.get("persona", "")):
        head += CUSTOM_MARK + "\n"
    return head + sim_test.dump_case(case_from_spec(spec), True)


def parse_cases_text(text: str, source: str = "import") -> List[Dict[str, Any]]:
    """Import a saved case, a list, or documents from hotato import."""
    return parse_case_files([text], source)


def parse_case_files(texts: List[str], source: str = "import") -> List[Dict[str, Any]]:
    """Parse the full selection before creating any database rows."""
    from .. import sim_test
    from . import scenario_files
    docs, marks = [], {}
    if sum(len(t.encode("utf-8")) for t in texts) > MAX_IMPORT_BYTES:
        raise FormError("The selected files and text exceed 500 KB.")
    try:
        for text in texts:
            if not text.strip():
                raise FormError("Paste a case file or pick one to upload.")
            if text.lstrip().startswith(("{", "[")):
                doc = json.loads(text, object_pairs_hook=scenario_files.unique_fields)
            else:
                doc = sim_test.read_dumped_case(text)
            if doc is None:
                doc = sim_test._parse_text(text, source)
            chunk = doc if isinstance(doc, list) else [doc]
            if not chunk or len(docs) + len(chunk) > 2 * MAX_IMPORT + 1:
                raise FormError(f"An import holds 1 to {MAX_IMPORT} cases.")
            if len(chunk) == 1:
                marks[len(docs)] = {ln.strip() for ln in text.splitlines()
                                    if ln.strip() in (REDTEAM_MARK, CUSTOM_MARK)}
            docs.extend(chunk)
        if any(isinstance(d, dict) and d.get("kind") in scenario_files.KINDS for d in docs):
            return scenario_files.join_documents(docs)
        if not docs:
            raise FormError("Paste a case file or pick one to upload.")
        if len(docs) > MAX_IMPORT:
            raise FormError(f"An import holds 1 to {MAX_IMPORT} cases.")
        specs = [spec_from_case(d, f"{source} case {i}" if len(docs) > 1 else source)
                 for i, d in enumerate(docs, 1)]
        for i, markers in marks.items():
            if CUSTOM_MARK in markers:
                specs[i].update(kind="scenario", persona_ref=None)
            if REDTEAM_MARK in markers and not specs[i]["persona_ref"]:
                specs[i]["kind"] = "redteam"
        return specs
    except FormError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError) as exc:
        raise FormError(f"Check the imported file. {str(exc)[:240]}") from None


def _lines(raw: Any) -> List[str]:
    return [s.strip() for s in str(raw or "").splitlines() if s.strip()]


def _tool_line(line: str) -> Dict[str, Any]:
    import json
    name, _, rest = line.partition(" ")
    args: Any = {}
    if rest.strip():
        try:
            args = json.loads(rest)
        except ValueError:
            args = None
        if not isinstance(args, dict):
            raise FormError(f"Expected tool call {name!r}: the arguments are not a JSON "
                            "object.")
    return {"name": name, "arguments": args}


def tool_lines(calls: Any) -> str:
    """Expected tool calls as the editor's text: one ``name {json args}`` a line."""
    import json
    out = []
    for c in calls or []:
        args = c.get("arguments") or {}
        out.append(c["name"] + (" " + json.dumps(args, sort_keys=True) if args else ""))
    return "\n".join(out)


def parse_scenario_form(form: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate the scenario editor into scenario fields. The result is checked
    by the CLI's case parser too, so every saved scenario exports as a case the
    CLI accepts. Raises FormError with a message for the user."""
    kind = str(form.get("kind") or "scenario")
    if kind not in SCENARIO_KINDS:
        raise FormError("Pick scenario or red-team probe.")
    choice = str(form.get("persona_ref") or CUSTOM)
    if choice == CUSTOM:
        persona = str(form.get("persona") or "").strip()
        if not persona:
            raise FormError("Describe the custom persona, or pick one from the library.")
        ref = None
    else:
        e = catalogue_entry("persona" if kind == "scenario" else "probe", choice)
        if e is None:
            raise FormError("Pick a persona from the library, or write a custom one.")
        persona, ref = library_persona_text(e), e["id"]
    variables: Dict[str, str] = {}
    for line in _lines(form.get("variables")):
        k, sep, v = line.partition("=")
        if not sep or not k.strip():
            raise FormError(f"Variable line {line!r}: write name=value.")
        variables[k.strip()] = v.strip()
    try:
        max_turns = int(str(form.get("max_turns") or "12"))
        repeat = int(str(form.get("repeat") or "1"))
    except ValueError:
        raise FormError("Max turns and runs per scenario are whole numbers.") from None
    if not 1 <= max_turns <= 100:
        raise FormError("Max turns is 1 to 100.")
    if not 1 <= repeat <= MAX_COUNT:
        raise FormError(f"Runs per scenario is 1 to {MAX_COUNT}.")
    doc = {"name": str(form.get("name") or "").strip()[:200], "persona": persona,
           "goal": str(form.get("goal") or "").strip(),
           "success_criteria": _lines(form.get("success_criteria")),
           "forbidden": _lines(form.get("forbidden")),
           "expected_tool_calls": [_tool_line(x)
                                   for x in _lines(form.get("expected_tool_calls"))],
           "max_turns": max_turns, "repeat": repeat, "variables": variables}
    if not doc["name"]:
        raise FormError("Name the scenario.")
    spec = spec_from_case(doc, "scenario")
    if len(script_lines(spec)) > MAX_SCRIPT_LINES:
        raise FormError(f"The goal or script holds at most {MAX_SCRIPT_LINES} lines.")
    spec.update(kind=kind, persona_ref=ref)
    return spec


def script_lines(spec: Mapping[str, Any]) -> List[str]:
    """The custom persona's scripted caller turns: the goal's non-empty lines
    with the scenario's variables filled in."""
    from .. import sim_test
    try:
        goal = sim_test._subst(str(spec.get("goal") or ""),
                               dict(spec.get("variables") or {}), "goal")
    except sim_test.SimError as exc:
        raise FormError(str(exc)) from None
    return _lines(goal)


def scenario_doc(spec: Mapping[str, Any], seed: int = 0) -> Dict[str, Any]:
    """The ``hotato.scenario.v1`` document a custom-persona scenario's run drives:
    the goal lines as the scripted caller, backchannels off so a re-run says the
    same words."""
    from .. import scenario as _scn
    from .scenario_files import draft_reason
    reason = draft_reason(spec)
    if reason:
        raise FormError(reason)
    lines = script_lines(spec)
    if len(lines) > MAX_SCRIPT_LINES:
        raise FormError(f"The goal or script holds at most {MAX_SCRIPT_LINES} lines.")
    if not lines:
        raise ValueError("the scenario's goal has no line for the caller to say")
    sid = re.sub(r"[^a-z0-9]+", "-", str(spec.get("name") or "").lower()).strip("-")
    doc = {"kind": _scn.KIND, "version": _scn.VERSION, "id": sid or "scenario",
           "goal": {"type": "scenario", "target": str(spec.get("name") or "scenario")[:200]},
           "caller": {"script": [{"say": s} for s in lines],
                      "behavior": {"backchannels": {"probability": 0.0}}},
           "environment": {"locale": "en-US", "route": "phone"}, "seed": int(seed)}
    return _scn.validate_scenario_doc(doc)


def scenario_checks(spec: Mapping[str, Any], target_kind: str,
                    out: CaseOutcome) -> List[Dict[str, Any]]:
    """Check reported tools, then score the saved lines against the replies."""
    from .. import sim_test
    if out.error:
        return []
    reported = target_kind in REPORTS_TOOL_CALLS or bool(out.tool_calls)
    verdicts = sim_test.check_tool_calls(list(spec.get("expected_tool_calls") or []),
                                         list(out.tool_calls or []), reported)
    return verdicts + check_lines(spec, out, reported)


def scenario_snapshot(row: Any) -> Dict[str, Any]:
    """The scenario fields a run keeps, so editing the scenario later never
    changes what a past or queued run executes."""
    snap = {k: getattr(row, k) for k in CASE_KEYS}
    snap.update(id=row.id, kind=row.kind, persona_ref=row.persona_ref)
    return snap

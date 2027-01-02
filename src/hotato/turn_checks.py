"""Turn-taking checks for a test: one recording in, pass/fail out.

The framework integrations (``hotato.integrations.pipecat`` and
``hotato.integrations.livekit``) capture a session's audio per party and hand
it here. This module turns the deterministic whole-call scanner
(``hotato.scan``, the same walk ``hotato check`` runs) into four checks a
test can assert:

  talk_over         the agent started speaking while the caller was still
                    talking (it cut the caller off). Measured: the longest
                    overlap, in seconds. Fails over the limit.
  barge_in          the caller came in while the agent was talking and the
                    agent kept going. Measured: the longest overlap where the
                    agent did not go quiet inside the search window. Fails
                    over the limit.
  dead_air          a silence on both channels that somebody sat through:
                    the caller finished and the agent was slow to answer, or
                    the agent stopped and nothing followed. Measured: the
                    longest such gap. Fails at or over the limit.
  response_latency  per turn, the time from the end of the caller's turn to
                    the agent's next onset. Reported on every run; gated only
                    when you pass ``max_response_latency_sec``.

The default limits are the bars ``hotato check`` already grades CRITICAL
against (0.815 s of overlap, 5.0 s of dead air), so a test that passes here
has no CRITICAL incident in ``hotato check`` on the same file, with one
exception: autopsy grades a final caller turn left unanswered for 5 s or
more as CRITICAL dead air, and here that gap is reported, not failed (below).

A gap that runs to the very end of the recording (the caller's last turn got
no answer before the recording stopped, or the agent's last utterance is
followed by nothing) is reported, never failed: its length is set by when the
recording was stopped, not by what the caller sat through. For the agent's
trailing silence this is the scanner's own ``silence_bounded`` rule.

Two channels are required: caller on channel 0, agent on channel 1. Who
talked over whom is only attributable when the parties are on separate
channels. A one-channel file is refused with the reason.

Stdlib only, offline, deterministic: the same file and limits give the same
report on every run.
"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Union

__all__ = [
    "DEFAULT_LIMITS",
    "Check",
    "NotJudgedError",
    "TurnTakingError",
    "TurnTakingReport",
    "check_recording",
    "check_tracks",
    "write_stereo_wav",
]

PathArg = Union[str, "os.PathLike[str]"]

# The defaults are hotato check's own CRITICAL bars, imported rather than
# restated so the two can never disagree about one file.
from .autopsy import DEAD_AIR_CRITICAL_SEC, TALK_OVER_CRITICAL_SEC  # noqa: E402
from .errors import wav_read  # noqa: E402

DEFAULT_LIMITS: Dict[str, Optional[float]] = {
    "max_talk_over_sec": TALK_OVER_CRITICAL_SEC,
    "max_barge_in_overlap_sec": TALK_OVER_CRITICAL_SEC,
    "max_dead_air_sec": DEAD_AIR_CRITICAL_SEC,
    "max_response_latency_sec": None,
}


class NotJudgedError(ValueError):
    """Nothing was found in a recording too unclear to judge. ``.report`` is the
    :class:`TurnTakingReport`, which did not pass and says why."""

    def __init__(self, message: str, report: "TurnTakingReport"):
        self.report = report
        super().__init__(message)


class TurnTakingError(AssertionError):
    """A turn-taking check failed, or the recording was too unclear for a pass.
    An ``AssertionError``, so pytest reports it as a test failure with the
    message below, not as an error."""

    def __init__(self, report: "TurnTakingReport"):
        self.report = report
        super().__init__(report.failure_message())


@dataclass(frozen=True)
class Check:
    """One gated check: what was measured against which limit."""

    name: str
    limit_sec: float
    measured_sec: Optional[float]
    passed: bool
    at_sec: Optional[float] = None
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "limit_sec": self.limit_sec,
            "measured_sec": self.measured_sec,
            "passed": self.passed,
            "at_sec": self.at_sec,
            "detail": self.detail,
        }


@dataclass
class TurnTakingReport:
    """The measured result of :func:`check_recording`. ``not_judged`` is why
    the recording is too unclear for a pass (None when it is clear): no check
    failed, but something can have been missed."""

    source: str
    duration_sec: float
    checks: List[Check]
    metrics: Dict[str, Any]
    incidents: List[Dict[str, Any]]
    response_latencies: List[Dict[str, float]]
    unbounded_gaps: List[Dict[str, Any]] = field(default_factory=list)
    label: Optional[str] = None
    not_judged: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.not_judged is None and all(c.passed for c in self.checks)

    @property
    def failures(self) -> List[Check]:
        return [c for c in self.checks if not c.passed]

    def check(self, name: str) -> Check:
        for c in self.checks:
            if c.name == name:
                return c
        raise KeyError(name)

    def assert_ok(self) -> "TurnTakingReport":
        """Raise :class:`TurnTakingError` (an ``AssertionError``) when any
        check failed or the recording was not judged; return ``self``
        otherwise, so it chains."""
        if not self.passed:
            raise TurnTakingError(self)
        return self

    def failure_message(self) -> str:
        head = ("hotato turn-taking: "
                + (f"{len(self.failures)} check(s) failed" if self.failures
                   or not self.not_judged else "no check failed, but this is no pass"))
        if self.label:
            head += f" in {self.label}"
        lines = [head + f" ({self.source}, {self.duration_sec:.2f}s)"]
        for c in self.failures:
            at = f" at {c.at_sec:.2f}s" if c.at_sec is not None else ""
            measured = "n/a" if c.measured_sec is None else f"{c.measured_sec:.3f}s"
            relation = "at" if c.measured_sec == c.limit_sec else "over"
            lines.append(f"  {c.name}: {measured} {relation} the {c.limit_sec:.3f}s limit{at}"
                         + (f" -- {c.detail}" if c.detail else ""))
        if self.not_judged:
            lines.append(f"  {self.not_judged}")
        if os.path.exists(self.source):
            lines.append("  inspect: hotato check " + self.source)
        else:
            lines.append("  the recording was not kept; pass keep_path= to "
                         "inspect it with hotato check")
        return "\n".join(lines)

    def summary(self) -> str:
        status = "PASS" if self.passed else "FAIL" if self.failures else "NOT JUDGED"
        lines = [f"hotato turn-taking {status}: {self.source} "
                 f"({self.duration_sec:.2f}s, {self.metrics['turns']} turns)"]
        for c in self.checks:
            measured = "-" if c.measured_sec is None else f"{c.measured_sec:.3f}s"
            lines.append(f"  {'ok  ' if c.passed else 'FAIL'} {c.name:<17} "
                         f"{measured:>8} (limit {c.limit_sec:.3f}s)")
        if self.not_judged:
            lines.append(f"  {self.not_judged}")
        p50 = self.metrics.get("response_latency_p50_sec")
        if p50 is not None:
            lines.append(f"  response latency p50 {p50:.3f}s, max "
                         f"{self.metrics['response_latency_max_sec']:.3f}s")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool": "hotato",
            "kind": "turn-taking-check",
            "schema_version": "1",
            "source": self.source,
            "label": self.label,
            "duration_sec": self.duration_sec,
            "passed": self.passed,
            # Only when set: the report of a clear recording is unchanged.
            **({"not_judged": self.not_judged} if self.not_judged else {}),
            "checks": [c.to_dict() for c in self.checks],
            "metrics": dict(self.metrics),
            "response_latencies": list(self.response_latencies),
            "unbounded_gaps": list(self.unbounded_gaps),
            "incidents": list(self.incidents),
        }

    def to_otel(self, **kwargs: Any) -> Any:
        """Export this report as OpenTelemetry spans (needs ``hotato[otel]``).
        Keyword arguments go to :func:`hotato.integrations.otel.export_report`."""
        from .integrations.otel import export_report

        return export_report(self.to_dict(), **kwargs)


# --- helpers -----------------------------------------------------------------

def _percentile(values: Sequence[float], q: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 3)


def _resolve_limits(overrides: Dict[str, Optional[float]]) -> Dict[str, Optional[float]]:
    limits = dict(DEFAULT_LIMITS)
    for key, value in overrides.items():
        if key not in DEFAULT_LIMITS:
            raise TypeError(f"unknown turn-taking limit {key!r}; "
                            f"known: {', '.join(sorted(DEFAULT_LIMITS))}")
        if value is not None:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value < 0 or not math.isfinite(value)):
                raise ValueError(f"{key} must be a non-negative finite number of seconds; got {value!r}")
            value = float(value)
        limits[key] = value
    return limits


def _channels(path: str) -> int:
    try:
        with wav_read(path) as wf:
            return wf.getnchannels()
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"{path!r}: not a readable PCM WAV ({exc})") from exc


def write_stereo_wav(
    path: PathArg,
    caller_pcm16: bytes,
    agent_pcm16: bytes,
    sample_rate: int,
) -> str:
    """Write two mono 16-bit little-endian PCM tracks as one two-channel WAV:
    caller on channel 0, agent on channel 1. The shorter track is padded with
    silence at its END (both tracks are assumed to start at the same instant),
    so no audio is dropped. Returns the path written."""
    import array
    import sys

    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive; got {sample_rate}")
    if len(caller_pcm16) % 2 or len(agent_pcm16) % 2:
        raise ValueError("PCM tracks must be whole 16-bit samples (even byte length)")
    c = array.array("h", caller_pcm16)
    a = array.array("h", agent_pcm16)
    if sys.byteorder == "big":
        c.byteswap()
        a.byteswap()
    n = max(len(c), len(a))
    out = array.array("h", bytes(4 * n))
    out[0:2 * len(c):2] = c
    out[1:2 * len(a):2] = a
    if sys.byteorder == "big":
        out.byteswap()
    p = os.fspath(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # Open first: a failed open can leave Wave_write only partially initialized.
    with open(p, "wb") as stream, wave.open(stream, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(out.tobytes())
    return p


# --- the checks --------------------------------------------------------------

def check_recording(
    path: PathArg,
    *,
    label: Optional[str] = None,
    max_talk_over_sec: Optional[float] = DEFAULT_LIMITS["max_talk_over_sec"],
    max_barge_in_overlap_sec: Optional[float] = DEFAULT_LIMITS["max_barge_in_overlap_sec"],
    max_dead_air_sec: Optional[float] = DEFAULT_LIMITS["max_dead_air_sec"],
    max_response_latency_sec: Optional[float] = DEFAULT_LIMITS["max_response_latency_sec"],
) -> TurnTakingReport:
    """Measure one two-channel recording (caller ch0, agent ch1) and return a
    :class:`TurnTakingReport`. Pass ``None`` for a limit to report that check
    without gating on it. Never asserts; call ``.assert_ok()`` for that. A
    recording too unclear to judge never passes: ``.not_judged`` says why, and
    one in which nothing was found raises :class:`NotJudgedError`, a
    ``ValueError`` with the report in ``.report``."""
    from . import scan as _scan
    from . import trust as _trust
    from ._engine.score import ScoreConfig
    from .autopsy import incidents_from_candidates

    limits = _resolve_limits({
        "max_talk_over_sec": max_talk_over_sec,
        "max_barge_in_overlap_sec": max_barge_in_overlap_sec,
        "max_dead_air_sec": max_dead_air_sec,
        "max_response_latency_sec": max_response_latency_sec,
    })
    p = os.fspath(path)
    if not os.path.isfile(p):
        raise ValueError(f"{p!r}: no such recording")
    channels = _channels(p)
    if channels < 2:
        raise ValueError(
            f"{p!r} has {channels} channel; the turn-taking checks need the "
            "caller on channel 0 and the agent on channel 1 so overlap can be "
            "attributed. Record the parties on separate channels.")

    cfg = ScoreConfig()
    trust_rep = _trust.trust_report(p, cfg=cfg)
    if not trust_rep.get("scorable"):
        raise ValueError(_trust.not_scorable_message(p, trust_rep))

    # Pass 1: the scanner at its default reportable-gap floor, exactly the
    # walk `hotato check` runs, so incidents match the autopsy report.
    scan = _scan.scan_recording(p, cfg=cfg)
    # Pass 2: every caller turn end with its response gap (a floor of one
    # hop), read ONLY for the per-turn response latency list.
    hop = cfg.hop_ms / 1000.0
    turns = _scan.scan_recording(p, cfg=cfg, min_gap_sec=hop)

    duration = float(scan["duration_sec"])
    incidents = []
    talk_over: List[tuple] = []
    barge_in: List[tuple] = []
    dead_air: List[tuple] = []
    unbounded: List[Dict[str, Any]] = []
    # The same incidents `hotato check` lists: an overlap inside a caller run
    # the echo check flags is the agent hearing itself, so it is an echo
    # finding and gates neither talk-over nor barge-in.
    for cand, inc in zip(scan["candidates"],
                         incidents_from_candidates(scan["candidates"])):
        incidents.append({k: v for k, v in inc.items() if k != "plain_english"})
        if inc.get("downgraded_from"):
            continue
        d = cand.get("durations") or {}
        r = cand.get("agent_reaction") or {}
        t = float(cand["t_sec"])
        kind = cand["kind"]
        if kind == "agent_start_during_caller":
            talk_over.append((float(d.get("overlap_sec") or 0.0), t, inc["detail"]))
        elif kind == "overlap_while_agent_talking":
            # A pause the agent talked on after is a warning in `hotato check`,
            # often a late stop with a quick answer, so it fails no test here.
            if (not r.get("went_silent_within_search")
                    and r.get("paused_and_went_on_sec") is None):
                barge_in.append((float(d.get("overlap_sec") or 0.0), t, inc["detail"]))
        elif kind == "long_response_gap":
            gap = float(d.get("gap_sec") or 0.0)
            if r.get("next_agent_onset_sec") is None:
                unbounded.append({"kind": "unanswered_turn", "at_sec": t, "gap_sec": gap})
            else:
                dead_air.append((gap, t, inc["detail"]))
        elif kind == "agent_stop_no_caller":
            gap = float(d.get("trailing_silence_sec") or 0.0)
            if d.get("silence_bounded", True):
                dead_air.append((gap, t, inc["detail"]))
            else:
                unbounded.append({"kind": "trailing_silence", "at_sec": t, "gap_sec": gap})

    latencies = []
    for cand in turns["candidates"]:
        if cand["kind"] != "long_response_gap":
            continue
        onset = (cand.get("agent_reaction") or {}).get("next_agent_onset_sec")
        if onset is None:
            continue
        latencies.append({"caller_turn_end_sec": float(cand["t_sec"]),
                          "agent_onset_sec": float(onset),
                          "latency_sec": float(cand["durations"]["gap_sec"])})
    latencies.sort(key=lambda x: x["caller_turn_end_sec"])
    lat_values = [x["latency_sec"] for x in latencies]

    def worst(items):
        return max(items, key=lambda x: x[0]) if items else None

    checks: List[Check] = []

    def gate(name, limit, items, *, inclusive):
        if limit is None:
            return
        w = worst(items)
        if w is None:
            checks.append(Check(name, limit, None, True))
            return
        value, at, detail = w
        failed = value >= limit if inclusive else value > limit
        checks.append(Check(name, limit, round(value, 3), not failed, at,
                            detail if failed else ""))

    gate("talk_over", limits["max_talk_over_sec"], talk_over, inclusive=False)
    gate("barge_in", limits["max_barge_in_overlap_sec"], barge_in, inclusive=False)
    gate("dead_air", limits["max_dead_air_sec"], dead_air, inclusive=True)
    gate("response_latency", limits["max_response_latency_sec"],
         [(x["latency_sec"], x["caller_turn_end_sec"],
           f"caller turn ended {x['caller_turn_end_sec']:.2f}s, agent began "
           f"{x['agent_onset_sec']:.2f}s") for x in latencies],
         inclusive=False)

    def top(items):
        w = worst(items)
        return round(w[0], 3) if w else 0.0

    metrics = {
        "turns": len(latencies),
        "talk_over_count": len(talk_over),
        "talk_over_max_sec": top(talk_over),
        "barge_in_count": len(barge_in),
        "barge_in_max_sec": top(barge_in),
        "dead_air_count": len(dead_air),
        "dead_air_max_sec": top(dead_air),
        "response_latency_p50_sec": _percentile(lat_values, 0.5),
        "response_latency_p90_sec": _percentile(lat_values, 0.9),
        "response_latency_max_sec": round(max(lat_values), 3) if lat_values else None,
        "incident_count": len(incidents),
        "critical_count": sum(1 for i in incidents if i["severity"] == "CRITICAL"),
    }
    report = TurnTakingReport(
        source=p, duration_sec=round(duration, 3), checks=checks,
        metrics=metrics, incidents=incidents, response_latencies=latencies,
        unbounded_gaps=unbounded, label=label,
        not_judged=scan["signal_check"]["message"],
    )
    if report.not_judged and not scan["candidates"]:
        # Nothing was found because nothing could be heard: not a pass.
        raise NotJudgedError(f"{p!r}: {report.not_judged}", report)
    return report


def check_tracks(
    caller_pcm16: bytes,
    agent_pcm16: bytes,
    sample_rate: int,
    *,
    keep_path: Optional[PathArg] = None,
    **limits: Optional[float],
) -> TurnTakingReport:
    """Check two in-memory mono PCM tracks (16-bit little-endian, both
    starting at the same instant). The stereo WAV is written to ``keep_path``
    when given (so a failure can be opened with ``hotato check``), else to a
    temporary file that is removed afterwards."""
    label = limits.pop("label", None)
    if keep_path is not None:
        p = write_stereo_wav(keep_path, caller_pcm16, agent_pcm16, sample_rate)
        return check_recording(p, label=label, **limits)
    workdir = tempfile.mkdtemp(prefix="hotato-turns-")
    try:
        p = write_stereo_wav(os.path.join(workdir, "session.wav"),
                             caller_pcm16, agent_pcm16, sample_rate)
        return check_recording(p, label=label, **limits)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

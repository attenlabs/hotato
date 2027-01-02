"""``hotato scan <directory>``: the folder health report.

Point ``hotato scan`` at a folder of call recordings and it runs the autopsy
engine (:func:`hotato.autopsy.run_autopsy`) over EVERY audio file -- stereo
through the existing deterministic whole-call scanner, mono best-effort with
measured confidences, exactly autopsy's own rules -- then aggregates the
incidents into one folder report:

  * the HEALTH headline is a measured share: "N of M dual-channel calls had
    no critical incidents (X%)". The denominator is DUAL-CHANNEL
    deterministic-timing calls ONLY -- a mono call never enters this rate;
    mono-analyzed calls are reported in their own "Best-effort mono
    observations" block with their own counts and an authority label. It is
    never a blended 0-100 quality score -- METHODOLOGY.md's rule (one
    blended number hides exactly the distinction the tool exists to draw)
    applies to the folder view too. Every category and every call keeps its
    own measured numbers beside the share.
  * the VOICE STABILITY SCORE is that same share, times 100 -- nothing
    blended, no weights, no other arithmetic: ``round(share x 100)``. The
    machine field is ``critical_free_call_rate``. It is printed with the
    measured share line directly beneath it as the formula, with the
    eligible sample size and the analysis-policy sha beside it, and a
    small-sample label when the eligible sample is under 20 dual-channel
    calls. With zero dual-channel calls no score renders and the report
    states why (no 0/0 theater).
  * an EVIDENCE COVERAGE block lists per-lane measured counts from what the
    run actually had -- dual-channel timing, mono best-effort, refused with
    reasons. A lane never renders as assessed when its evidence was absent
    from the run.
  * RECURRENCE lines carry a measured state: an incident kind present in
    THIS run that also appears in stored prior runs of the same directory
    prints as ``observed`` (1-2 calls in the stored window), ``RECURRING``
    (3+), ``RECURRING, LOW SAMPLE`` (3+ but the eligible dual-channel
    sample is under 20), or ``ELEVATED`` (20+ eligible dual-channel calls
    in both compared runs, same policy and coverage, and Wilson 95%
    intervals on the kind's per-call rate that do not overlap). Lines
    derive only from the stored summary envelopes (measured facts, with
    each prior run's ``recorded_at`` provenance), never extrapolation, so
    the same directory + the same prior-run store always prints the same
    lines.
  * a per-category incident breakdown: counts plus the worst measured
    magnitude in each category (overlap seconds, gap seconds, silence
    seconds -- the scanner's own numbers, restated, never combined).
  * the worst-calls ranking (critical count first, then worst measured
    magnitude), each row linking to that call's own per-call autopsy report,
    which is generated alongside.
  * a file the engine cannot score -- unreadable as call audio, or refused
    by the input-health gate (`hotato trust`) -- is listed as REFUSED with
    that reason; never skipped silently and never scored.
  * est. cost totals render ONLY under ``--cost-config`` (the operator's own
    per-incident figures; hotato ships no default dollar amount).

Everything is offline and deterministic: the walk order is the sorted
relative path list, and the same directory with the same flags produces
byte-identical CLI text and a byte-identical HTML report. Output naming is
content-addressed like autopsy's: the scan id is ``scn-`` + the first 12 hex
chars of the sha256 over the sorted (relative path, file sha256) manifest
plus the analysis flags, so the report lands at
``hotato-output/scan-<id>.html`` with a machine-readable summary envelope at
``hotato-output/scan-<id>.json``.

TREND: each summary envelope carries a ``dir_key`` (derived from the scanned
directory's resolved path) and a ``recorded_at`` provenance timestamp,
stamped once when the envelope is first written (a re-run of unchanged
content resolves to the same id and leaves the stored envelope untouched).
When prior envelopes for the same directory exist in the output dir, the
report renders a run-over-run trend strip from them; the current run's own
envelope is excluded, so the page stays byte-identical for the same
directory + the same prior-run store.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import List, Optional, Tuple

from . import autopsy as _autopsy
from . import channels as _channels
from .attribution import footer_html as _attribution_footer
from .errors import open_regular as _open_regular
from .errors import walk_recordings as _walk_recordings
from .signal_check import is_judged as _is_judged
from .signal_check import voices_leak as _voices_leak

__all__ = [
    "AUDIO_EXTS",
    "SCAN_FOLDER_NOTE",
    "SCORE_HOW_NOTE",
    "MONO_OBSERVATIONS_LABEL",
    "MONO_OBSERVATIONS_NOTE",
    "SMALL_SAMPLE_MIN_CALLS",
    "policy_sha",
    "run_scan_folder",
    "build_envelope",
    "load_prior_runs",
    "persist_run",
    "fleet_alerts",
    "fleet_alert_text",
    "build_scan_report_html",
    "render_text",
]

# The audio inputs the autopsy engine accepts: WAV natively, mp3/m4a through
# ffmpeg when it is on PATH (a missing ffmpeg surfaces per file as a refusal
# with the actionable reason, exactly like `hotato check` on that file).
AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus")

SCAN_FOLDER_NOTE = (
    "The score, when one is shown, is this measured share times 100 -- "
    "dual-channel calls with zero critical incidents over dual-channel calls "
    "analyzed -- with no weights and nothing else blended in; every category "
    "and every call keeps its own measured numbers."
)

# The one-line derivation printed beside the Voice Stability Score in the
# HTML report, pointing at the measured share line it restates.
SCORE_HOW_NOTE = (
    "How this is calculated: the score is the measured share line above, "
    "times 100 -- dual-channel calls with zero critical incidents over "
    "dual-channel calls analyzed (deterministic timing). No weights, no "
    "other arithmetic; mono calls are separate best-effort observations."
)

# The dual-channel eligible-sample bar: under this many dual-channel calls
# the score renders with a small-sample label, and a 3+ recurrence reads
# RECURRING, LOW SAMPLE instead of RECURRING.
SMALL_SAMPLE_MIN_CALLS = 20

# The separate block a mono-analyzed call reports into: its own counts under
# an authority label. A mono call never enters the Voice Stability
# denominator.
MONO_OBSERVATIONS_LABEL = "Best-effort mono observations"
MONO_OBSERVATIONS_NOTE = (
    "Measured silence timing from one mixed channel, each finding with its "
    "measured confidence; talk-over and barge-in attribution comes from a "
    "two-channel recording. These calls carry their own counts and never "
    "enter the Voice Stability denominator."
)

# incident kind key -> the measurement field that carries its magnitude, in
# lookup order (an incident reports the first of these it measured).
_MAGNITUDE_FIELDS = (
    ("overlap_sec", "overlap"),
    ("gap_sec", "gap"),
    ("silence_sec", "silence"),
    ("trailing_silence_sec", "trailing silence"),
    ("activity_sec", "activity"),
)

_CHUNK_BYTES = 1 << 20


# --- deterministic discovery + the content-derived ids ----------------------

def _iter_audio(folder: str) -> List[Tuple[str, str]]:
    """Every recording under ``folder`` (by :data:`AUDIO_EXTS`) as
    ``(relpath, abspath)``, sorted by relpath with forward slashes, so the
    walk order -- and therefore every byte of output -- is deterministic
    across runs and machines (the same normalization ``analyze`` uses)."""
    found = []
    for root, dirs, files in _walk_recordings(folder):
        dirs.sort()
        for name in files:
            if name.lower().endswith(AUDIO_EXTS):
                ap = os.path.join(root, name)
                rel = os.path.relpath(ap, folder).replace(os.sep, "/")
                found.append((rel, ap))
    found.sort(key=lambda pair: pair[0])
    return found


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with _open_regular(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest()


def _scan_id(entries: List[Tuple[str, str]], min_gap_sec: float,
             caller_channel: int = 0, require_verdict: bool = False,
             withheld: bool = False) -> str:
    """``scn-`` + 12 hex of the sha256 over the sorted (relpath, sha256)
    manifest plus the analysis flags: the same directory content analyzed
    with the same flags gets the same id -- and the same output paths -- on
    every machine."""
    lines = [f"{rel}\t{digest}" for rel, digest in entries]
    lines.append(f"min_gap_sec={min_gap_sec}")
    if caller_channel != 0:
        lines.append(f"caller_channel={caller_channel}")
    if require_verdict:
        lines.append("require_verdict=true")
    if withheld:
        # The same files with the caller's side named give another result.
        lines.append("advice_withheld=true")
    h = hashlib.sha256("\n".join(lines).encode("utf-8"))
    return "scn-" + h.hexdigest()[:12]


def policy_sha(min_gap_sec: float, caller_channel: int = 0, require_verdict: bool = False) -> str:
    """12 hex chars identifying the analysis policy behind a run: the flags
    plus the severity bars that decide what counts as critical. Printed
    beside the score, stored in the summary envelope, and required to match
    before two runs are compared for the ELEVATED recurrence state."""
    doc = {
        "min_gap_sec": float(min_gap_sec),
        "talk_over_critical_sec": _autopsy.TALK_OVER_CRITICAL_SEC,
        "dead_air_critical_sec": _autopsy.DEAD_AIR_CRITICAL_SEC,
    }
    if caller_channel != 0:
        doc["caller_channel"] = caller_channel
    if require_verdict:
        doc["require_verdict"] = True
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def _dir_key(folder: str) -> str:
    """12 hex chars keying THIS directory across runs (from its resolved
    path), so prior summary envelopes for the same directory are findable in
    the output dir whatever the directory's contents were at the time."""
    resolved = os.path.realpath(os.path.abspath(folder))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]


# --- magnitudes (the scanner's own numbers, restated, never combined) --------

def _incident_magnitude(inc: dict) -> Optional[dict]:
    """The one measured magnitude of an incident, as ``{"value", "measure"}``
    (e.g. 1.96 / "overlap"), read straight from the measurements the scanner
    reported. ``None`` when the incident carries none of the known fields."""
    m = inc.get("measurements") or {}
    for field, label in _MAGNITUDE_FIELDS:
        v = m.get(field)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return {"value": round(float(v), 3), "measure": label}
    return None


def _worse(a: Optional[dict], b: Optional[dict]) -> Optional[dict]:
    if a is None:
        return b
    if b is None or a["value"] >= b["value"]:
        return a
    return b


def _magnitude_text(mag: Optional[dict]) -> str:
    if mag is None:
        return ""
    return f"{mag['value']:.2f}s {mag['measure']}"


# --- the run -----------------------------------------------------------------

def _in_score(call: dict) -> bool:
    """Whether a call counts in the score. The recurrence rates of this run and
    of a stored one use the same calls. A run stored before ``judged`` was
    written counts as judged."""
    return (bool(call.get("mode")) and call["mode"] != "mono"
            and bool(call.get("judged", True) or call.get("critical")))


def run_scan_folder(
    folder: str,
    *,
    cost_config: Optional[dict] = None,
    min_gap_sec: float = 2.0,
    caller_channel: int = 0,
    agent_channel: Optional[int] = None,
    channel_explicit: bool = False,
    channel_note: Optional[str] = None,
    require_verdict: bool = False,
    caller_by_file: Optional[dict] = None,
    channel_known: bool = False,
    known_files: Optional[set] = None,
) -> Tuple[dict, List[Tuple[dict, str]]]:
    """Run the autopsy engine over every recording under ``folder`` and
    aggregate the incidents into the folder health result.

    Returns ``(result, calls_raw)``: ``result`` is the JSON-serializable
    aggregate, and ``calls_raw`` is the per-call ``(autopsy_result,
    report_html)`` list for the caller to write alongside (the worst-calls
    ranking links to those reports). A file ``run_autopsy`` refuses --
    unreadable, or rejected by the input-health gate -- becomes a ``refused``
    row with its reason -- never a silent skip, never a crash. Raises
    ``ValueError`` (CLI exit 2) when ``folder`` is not a directory or holds
    no recordings at all."""
    # A bad --min-gap is ONE usage mistake, not a property of any recording:
    # validate it up front (exit-2 usage error) so it can never degrade into
    # a refusal row per file (the same rule analyze.validate_scan_args pins).
    if min_gap_sec <= 0:
        raise ValueError(f"--min-gap must be > 0 seconds; got {min_gap_sec}.")
    if not os.path.isdir(folder):
        raise ValueError(
            f"{folder!r} is not a directory. Point hotato scan at a folder "
            "of call recordings (hotato scan ./calls), or scan one recording "
            "with hotato scan --stereo call.wav."
        )
    files = _iter_audio(folder)
    if not files:
        raise ValueError(
            f"{folder!r} has no call recordings "
            f"({', '.join('*' + e for e in AUDIO_EXTS)}). Choose a folder "
            "with recordings or check one file with hotato check RECORDING. "
            "No recording yet? Try hotato check --demo"
        )

    manifest: List[Tuple[str, str]] = []
    calls_raw: List[Tuple[dict, str]] = []
    calls: List[dict] = []
    refused: List[dict] = []
    total_crit = 0
    total_warn = 0
    by_kind: dict = {}

    for rel, ap in files:
        try:
            manifest.append((rel, _file_sha256(ap)))
        except (ValueError, OSError) as exc:
            manifest.append((rel, "unreadable"))
            refused.append({"file": rel, "reason": str(exc)})
            continue
        # A recording whose platform layout differs from the batch keeps its own.
        caller, agent, note = caller_channel, agent_channel, channel_note
        own = (caller_by_file or {}).get(os.path.abspath(ap))
        if own is not None:
            caller, agent = own, 1 - own
            note = _channels.platform_why("platform", own)
        try:
            call_result, call_html = _autopsy.run_autopsy(
                ap, cost_config=_autopsy.share_cost_config(cost_config), min_gap_sec=min_gap_sec,
                embed_audio=False, hide_source=True, caller_channel=caller,
                agent_channel=agent, channel_explicit=channel_explicit,
                channel_known=(channel_known or own is not None
                               or os.path.abspath(ap) in (known_files or ())),
                channel_note=note, require_verdict=require_verdict)
        except (ValueError, OSError) as exc:
            refused.append({"file": rel, "reason": str(exc)})
            continue
        calls_raw.append((call_result, call_html))

        worst = None
        kind_stats: dict = {}
        for inc in call_result["incidents"]:
            mag = _incident_magnitude(inc)
            worst = _worse(worst, mag)
            ks = kind_stats.setdefault(inc["kind_key"], {
                "critical": 0, "critical_worst_sec": None,
                "warning": 0, "warning_worst_sec": None})
            sev = "critical" if inc["severity"] == "CRITICAL" else "warning"
            ks[sev] += 1
            if mag is not None and (ks[sev + "_worst_sec"] is None
                                    or mag["value"] > ks[sev + "_worst_sec"]):
                ks[sev + "_worst_sec"] = mag["value"]
            k = inc["kind_key"]
            slot = by_kind.setdefault(
                k, {"kind_key": k, "kind": inc["kind"], "count": 0,
                    "critical": 0, "worst": None})
            slot["count"] += 1
            if inc["severity"] == "CRITICAL":
                slot["critical"] += 1
            slot["worst"] = _worse(slot["worst"], mag)
        n_crit = call_result["summary"]["critical"]
        n_warn = call_result["summary"]["warning"]
        total_crit += n_crit
        total_warn += n_warn
        mapping = call_result.get("channel_mapping") or {}
        calls.append({
            "source": rel,
            "autopsy_id": call_result["id"],
            "pin_refs": [i["id"] for i in call_result["incidents"]
                         if i.get("eligible_actions", {}).get("pin")],
            "mode": call_result["mode"],
            "duration_sec": call_result["duration_sec"],
            "channel_swap_suspected": bool((mapping.get("swap_check") or {}).get("suspected")),
            **({"advice_withheld": mapping["advice_withheld"]} if mapping.get("advice_withheld") else {}),
            "critical": n_crit,
            "warning": n_warn,
            "incidents": call_result["total_incidents"],
            # False: a voice was too unclear, so "no incidents" is not clean.
            "judged": _is_judged(call_result),
            "not_judged_reason": (call_result.get("signal_check") or {}).get("message"),
            # Every fault in one sentence, those of a call that was judged all
            # the same included; "crosstalk" is one voice on both channels.
            "signal_faults": [f["message"] for f in
                              (call_result.get("signal_check") or {}).get("faults") or []],
            "crosstalk": _voices_leak(call_result),
            "short_overlaps": len(call_result.get("short_overlaps") or []),
            "short_stops": len(call_result.get("short_stops") or []),
            "pause_starts": len(call_result.get("pause_starts") or []),
            "input_warnings": list(call_result.get("input_warnings") or []),
            # The distinct incident kinds THIS call carries (sorted for
            # determinism): what the recurrence-state check counts
            # ("<kind> in N of M calls this run").
            "kinds": sorted({inc["kind_key"]
                             for inc in call_result["incidents"]}),
            # Per kind and severity: the count and the worst primary
            # measurement (overlap_sec, gap_sec, ...). What the build-vs-build
            # gate (hotato.scangate) compares.
            "kind_stats": {k: kind_stats[k] for k in sorted(kind_stats)},
            "worst": worst,
            "report_path": call_result["report_path"],
        })

    # Worst first: critical count, then worst measured magnitude, then the
    # stable relpath tiebreak.
    calls.sort(key=lambda c: (
        -c["critical"],
        -(c["worst"]["value"] if c["worst"] else 0.0),
        c["source"],
    ))

    categories = [by_kind[k] for k in _autopsy.COST_KIND_KEYS if k in by_kind]

    n_analyzed = len(calls)
    # The Voice Stability denominator is dual-channel deterministic-timing
    # calls ONLY: a mono call never enters the rate. Mono calls report into
    # their own best-effort observations block below.
    # A dual-channel call that could not be judged and holds no critical is
    # neither clean nor bad: it leaves the rate and is listed with its reason.
    dual_calls = [c for c in calls if _in_score(c)]
    not_judged = [{"file": c["source"], "reason": c["not_judged_reason"]}
                  for c in calls if not c["judged"] and not c["critical"]]
    mono_calls = [c for c in calls if c["mode"] == "mono"]
    n_dual = len(dual_calls)
    n_dual_clean = sum(1 for c in dual_calls if c["critical"] == 0)
    if n_dual:
        pct = f"{100.0 * n_dual_clean / n_dual:.0f}"
        headline = (f"{n_dual_clean} of {n_dual} dual-channel calls had no "
                    f"critical incidents ({pct}%)")
        share = round(n_dual_clean / n_dual, 4)
        # The Voice Stability Score IS the share, times 100 -- the branded
        # number restates the measured share, with no weights and no other
        # arithmetic; the share line renders directly beneath it as the
        # formula. The machine field is critical_free_call_rate.
        critical_free_call_rate = int(round(100.0 * n_dual_clean / n_dual))
    elif not_judged:
        headline = (
            f"no score: {len(not_judged)} dual-channel call"
            f"{'s' if len(not_judged) != 1 else ''} could not be judged (the "
            "reasons are listed)")
        share = None
        critical_free_call_rate = None
    elif mono_calls:
        # No 0/0 theater, and no score over a denominator the run did not
        # have: with zero dual-channel calls the report states why instead.
        headline = (
            f"no score: 0 dual-channel calls analyzed -- the Voice "
            f"Stability denominator counts dual-channel deterministic-"
            f"timing calls only; {len(mono_calls)} mono call"
            f"{'s' if len(mono_calls) != 1 else ''} reported below as "
            "best-effort observations")
        share = None
        critical_free_call_rate = None
    else:
        headline = (f"0 calls analyzed ({len(refused)} refused; the reasons "
                    "are listed)")
        share = None
        # No 0/0 theater: with zero analyzed calls no score exists.
        critical_free_call_rate = None

    mono_block = None
    if mono_calls:
        mono_block = {
            "label": MONO_OBSERVATIONS_LABEL,
            "note": MONO_OBSERVATIONS_NOTE,
            "calls_analyzed": len(mono_calls),
            "calls_no_critical": sum(
                1 for c in mono_calls if c["critical"] == 0),
            "critical": sum(c["critical"] for c in mono_calls),
            "warning": sum(c["warning"] for c in mono_calls),
        }

    # Evidence coverage: per-lane measured counts from what THIS run
    # actually had. A lane with no evidence in the run never renders, so
    # nothing reads as assessed on absent evidence.
    coverage = []
    if n_dual:
        coverage.append({
            "lane": "dual-channel timing", "calls": n_dual,
            "detail": "deterministic two-channel timing walk",
        })
    if mono_calls:
        coverage.append({
            "lane": "mono best-effort", "calls": len(mono_calls),
            "detail": ("measured-confidence silence timing from one mixed "
                       "channel"),
        })
    if not_judged:
        coverage.append({
            "lane": "not judged", "calls": len(not_judged),
            "detail": ("a voice was too unclear on its channel; every call "
                       "listed with its reason, never scored"),
        })
    if refused:
        coverage.append({
            "lane": "refused", "calls": len(refused),
            "detail": ("unreadable as call audio, or refused by the "
                       "input-health gate; every file listed with its "
                       "reason, never scored"),
        })

    cost_summary = None
    if cost_config:
        total = 0.0
        priced = 0
        for call_result, _ in calls_raw:
            c = call_result.get("cost")
            if c:
                total += c["total"]
                priced += c["priced_incidents"]
        cost_summary = {
            "total": round(total, 2),
            "currency": cost_config["currency"],
            "priced_incidents": priced,
            "source": cost_config["source"],
        }

    # Only a channel doubt changes when the same side is explicitly named.
    scan_id = _scan_id(manifest, min_gap_sec, caller_channel, require_verdict,
                       any(_channels.assumption(c.get("advice_withheld")) for c in calls))
    used_agent = (0 if caller_channel == 1 else 1) if agent_channel is None \
        else agent_channel
    swapped_files = [c["source"] for c in calls if c["channel_swap_suspected"]]
    channel_mapping = _channels.mapping_block(
        caller_channel, used_agent, channel_explicit, None, channel_note)
    channel_mapping["swap_suspected_calls"] = len(swapped_files)
    channel_mapping["swap_suspected_files"] = sorted(swapped_files)
    result = {
        "tool": "hotato",
        "kind": "scan-folder",
        "schema_version": "1",
        "id": scan_id,
        "dir_key": _dir_key(folder),
        "directory": os.path.basename(os.path.normpath(folder)) or folder,
        "directory_path": os.path.abspath(folder),
        "note": SCAN_FOLDER_NOTE,
        "config": {"min_gap_sec": min_gap_sec},
        "counts": {
            "scanned": len(files),
            "analyzed": n_analyzed,
            "refused": len(refused),
            **({"not_judged": len(not_judged)} if not_judged else {}),
        },
        "policy_sha": policy_sha(min_gap_sec, caller_channel, require_verdict),
        "channel_mapping": channel_mapping,
        "health": {
            "calls_no_critical": n_dual_clean,
            "calls_analyzed": n_dual,
            "share": share,
            "critical_free_call_rate": critical_free_call_rate,
            "small_sample": bool(n_dual and n_dual < SMALL_SAMPLE_MIN_CALLS),
            "headline": headline,
            "no_score_reason": None if n_dual else headline,
        },
        "mono": mono_block,
        "coverage": coverage,
        "incidents": {"critical": total_crit, "warning": total_warn},
        "categories": categories,
        "calls": calls,
        "not_judged": not_judged,
        "refused": refused,
        "cost": cost_summary,
        "report_path": os.path.join(_autopsy.OUT_DIR, f"scan-{scan_id}.html"),
        "envelope_path": os.path.join(_autopsy.OUT_DIR, f"scan-{scan_id}.json"),
    }
    return result, calls_raw


# --- the summary envelope + the prior-run store -------------------------------

def _folder_advice(result: dict) -> str:
    noisy = [c["source"] for c in result["calls"]
             if c.get("advice_withheld") == _channels.NOISE_NOTICE]
    noise = f'{", ".join(noisy)}: {_channels.NOISE_NOTICE}' if noisy else ""
    affected = [c for c in result["calls"] if _channels.assumption(c.get("advice_withheld"))]
    if not affected:
        return noise
    names = ", ".join(c["source"] for c in affected)
    notices = {c["advice_withheld"] for c in affected}
    # One call's figures never stand for another call.
    notice = notices.pop() if len(notices) == 1 else _channels.withheld_notice(
        _channels.swap_flag(result["channel_mapping"]["caller_channel"],
                            result["channel_mapping"]["agent_channel"]),
        several=any(_channels.TALKS_MOST in n for n in notices))
    return (f'{names}: {notice}. '
            f'{_channels.ASSUMPTION}the incident kinds for these calls apply.'
            + (f" {noise}" if noise else ""))


def _channel_html(result: dict, esc) -> str:
    cm = result.get("channel_mapping")
    if not cm:
        return ""
    out = (f'<div class="healthnote">Channels: caller = {esc(str(cm["caller_side"]))} '
           f'(channel {cm["caller_channel"]}), agent = {esc(str(cm["agent_side"]))} '
           f'(channel {cm["agent_channel"]}); {esc(cm["why"])}.</div>')
    if cm.get("swap_suspected_calls"):
        out += ('<div class="healthnote"><b>Check the channels.</b> '
                f'{cm["swap_suspected_calls"]} call'
                f'{"s" if cm["swap_suspected_calls"] != 1 else ""} look swapped '
                'under this mapping: ' + esc(", ".join(cm["swap_suspected_files"][:5]))
                + ('' if cm["swap_suspected_calls"] <= 5 else ' ...') + '.</div>')
    notice = _folder_advice(result)
    if notice:
        out += f'<div class="healthnote">{esc(notice)}</div>'
    return out


def build_envelope(result: dict, recorded_at: str) -> dict:
    """The machine-readable scan summary envelope: the measured aggregate
    minus the cost-rendering layer (est. cost figures exist only on surfaces
    rendered under ``--cost-config``; the stored envelope is the measured
    facts, so its bytes are the same whatever flags rendered the run).
    ``recorded_at`` is provenance -- stamped once, when the envelope is first
    written; a re-run of unchanged content resolves to the same
    content-addressed path and leaves the stored file untouched."""
    return {
        "tool": "hotato",
        "kind": "scan-summary",
        "schema_version": "1",
        "id": result["id"],
        "dir_key": result["dir_key"],
        "directory": result["directory"],
        "channel_mapping": result.get("channel_mapping"),
        "recorded_at": recorded_at,
        "note": result["note"],
        "config": result["config"],
        "policy_sha": result["policy_sha"],
        "counts": result["counts"],
        "health": result["health"],
        "mono": result["mono"],
        "coverage": result["coverage"],
        "incidents": result["incidents"],
        "categories": result["categories"],
        "calls": result["calls"],
        "refused": result["refused"],
    }


def load_prior_runs(out_dir: str, dir_key: str, current_id: str) -> List[dict]:
    """Prior scan summary envelopes for the same directory (matched by
    ``dir_key``) in ``out_dir``, oldest first by their stored ``recorded_at``
    provenance. The current run's own id is excluded, so re-rendering the
    same content never lists itself as a prior run. A file that is not a
    scan-summary envelope is ignored; the store holds only what this command
    wrote."""
    rows: List[dict] = []
    if not os.path.isdir(out_dir):
        return rows
    for name in sorted(os.listdir(out_dir)):
        if not (name.startswith("scan-") and name.endswith(".json")):
            continue
        try:
            with _open_regular(os.path.join(out_dir, name), "r",
                               encoding="utf-8") as fh:
                doc = json.load(fh)
        except (ValueError, OSError):
            continue
        if not isinstance(doc, dict) or doc.get("kind") != "scan-summary":
            continue
        if doc.get("dir_key") != dir_key or doc.get("id") == current_id:
            continue
        health = doc.get("health") or {}
        incidents = doc.get("incidents") or {}
        categories = doc.get("categories") or []
        # Per-call stored facts: what the recurrence states count. Every
        # number here is read from the stored envelope, never recomputed
        # from audio.
        calls_list = [c for c in (doc.get("calls") or [])
                      if isinstance(c, dict)]
        kind_call_counts: dict = {}
        dual_kind_call_counts: dict = {}
        eligible = 0
        for c in calls_list:
            kinds = c.get("kinds") or []
            dual = _in_score(c)
            if dual:
                eligible += 1
            for k in kinds:
                kind_call_counts[k] = kind_call_counts.get(k, 0) + 1
                if dual:
                    dual_kind_call_counts[k] = (
                        dual_kind_call_counts.get(k, 0) + 1)
        lanes = sorted({"mono" if c.get("mode") == "mono" else "dual"
                        for c in calls_list if c.get("mode")})
        config = doc.get("config") or {}
        stored_policy = doc.get("policy_sha")
        if not stored_policy:
            try:
                stored_policy = policy_sha(float(config["min_gap_sec"]))
            except (KeyError, TypeError, ValueError):
                stored_policy = None
        rows.append({
            "id": doc.get("id"),
            "recorded_at": str(doc.get("recorded_at") or ""),
            "analyzed": health.get("calls_analyzed"),
            "calls_no_critical": health.get("calls_no_critical"),
            "share": health.get("share"),
            "critical_incidents": incidents.get("critical"),
            # The incident kinds that run measured (from its stored
            # per-category counts): what the recurrence check reads.
            # Stored facts only, never recomputed.
            "kind_keys": sorted({
                c["kind_key"] for c in categories
                if isinstance(c, dict) and c.get("kind_key")
                and (c.get("count") or 0) > 0
            }),
            "kind_call_counts": kind_call_counts,
            "dual_kind_call_counts": dual_kind_call_counts,
            "eligible": eligible,
            "lanes": lanes,
            "policy_sha": stored_policy,
        })
    rows.sort(key=lambda r: (r["recorded_at"], str(r["id"])))
    return rows


def _listed_faults(result: dict) -> List[dict]:
    """Calls that count in the score but have a fault of their own to show:
    those left out of it are listed under "not judged" already."""
    out = {r["file"] for r in result.get("not_judged") or []}
    return [c for c in result["calls"]
            if c.get("signal_faults") and c["source"] not in out]


def shared_summary(result: dict) -> dict:
    """Identify refused files by basename without publishing full paths or errors."""
    from .scangate import match_key
    calls = [dict(c, source=c["autopsy_id"], match_key=match_key(c["source"]),
                  report_path=os.path.basename(c["report_path"]))
             for c in result["calls"]]
    ids = {c["source"]: c["autopsy_id"] for c in result["calls"]}
    mapping = dict(result["channel_mapping"], swap_suspected_files=[
        c["source"] for c in calls if c["channel_swap_suspected"]])
    cost = dict(result["cost"], source="cost config") if result.get("cost") else None
    return dict(result, directory=result["id"], calls=calls, channel_mapping=mapping, cost=cost,
                not_judged=[dict(r, file=ids[r["file"]]) for r in result["not_judged"]],
                refused=[dict(file=os.path.basename(r["file"]), match_key=match_key(r["file"]),
                              reason="see local diagnostics")
                         for r in result["refused"]])


def persist_run(result: dict, calls_raw: List[Tuple[dict, str]]) -> List[dict]:
    """Write one folder run's artifacts exactly as ``hotato scan DIR`` does:
    the per-call autopsy reports and envelopes the worst-calls ranking links
    to, the folder report HTML, and -- only when this content was not stored
    before -- the summary envelope with its ``recorded_at`` provenance
    stamped once (a re-run of unchanged content resolves to the same
    content-addressed path and leaves the stored file untouched). Returns
    the prior runs of the same directory, loaded BEFORE this run's envelope
    lands so the current run never lists itself."""
    from . import autopsy as _autopsy
    from .cli import _atomic_write_json, _atomic_write_text

    summary = shared_summary(result)
    out_dir = os.path.dirname(result["report_path"])
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    for call_result, call_html in calls_raw:
        _atomic_write_text(call_result["report_path"], call_html)
        _autopsy.persist_envelope(call_result, _atomic_write_json)
    prior_runs = load_prior_runs(out_dir, result["dir_key"], result["id"])
    _atomic_write_text(result["report_path"],
                       build_scan_report_html(summary, prior_runs))
    if not os.path.exists(result["envelope_path"]):
        import datetime as _dt

        recorded_at = _dt.datetime.now(_dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        # --against matches calls by match_key (a hash of the name inside
        # the folder): autopsy IDs change exactly when a build changes the
        # audio, and the names of measured calls stay out of the shared
        # file. A refused file keeps its name, so the reader can find it.
        _atomic_write_json(result["envelope_path"],
                           build_envelope(summary, recorded_at))
    return prior_runs


# --- recurrence states (stored envelopes only, never extrapolation) -----------

def fleet_alerts(result: dict, prior_runs: List[dict]) -> List[dict]:
    """Recurrence lines with a measured state, for every incident kind
    present in THIS run that also appears in at least one stored prior run
    of the same directory. Every number is a stored or freshly measured
    fact -- the current run's per-call kinds and the prior envelopes'
    per-call counts with their ``recorded_at`` provenance -- so the same
    store always yields the same lines, in the category order the report
    already uses.

    States (the occurrence count is calls carrying the kind across this
    run plus the stored prior runs; the eligible sample is dual-channel
    calls, the same denominator the score uses):

      * ``observed`` -- 1-2 occurrences in the stored window;
      * ``RECURRING`` -- 3+ occurrences;
      * ``RECURRING, LOW SAMPLE`` -- 3+ occurrences but this run's eligible
        sample is under :data:`SMALL_SAMPLE_MIN_CALLS`;
      * ``ELEVATED`` -- this run and the most recent comparable prior run
        (same policy sha, same evidence lanes, both with 20+ eligible
        dual-channel calls) have Wilson 95% intervals on the kind's
        per-call rate that do not overlap, this run higher. Reuses the
        repository's Wilson helper (``simulate._wilson_ci``)."""
    alerts = []
    calls = result["calls"]
    analyzed = result["counts"]["analyzed"]
    eligible = result["health"]["calls_analyzed"]
    this_lanes = sorted({"mono" if c.get("mode") == "mono" else "dual"
                         for c in calls})
    this_policy = result.get("policy_sha")
    for cat in result["categories"]:
        kind_key = cat["kind_key"]
        in_calls = sum(1 for c in calls if kind_key in (c.get("kinds") or ()))
        in_dual = sum(1 for c in calls
                      if _in_score(c)
                      and kind_key in (c.get("kinds") or ()))
        prior_with = [r for r in prior_runs
                      if kind_key in (r.get("kind_keys") or ())]
        if not (in_calls and prior_with):
            continue
        prior_dates = [r["recorded_at"] for r in prior_with]
        occurrences = in_calls + sum(
            (r.get("kind_call_counts") or {}).get(kind_key, 0)
            for r in prior_with)
        state = "observed"
        elevated_vs = None
        if occurrences >= 3:
            if eligible < SMALL_SAMPLE_MIN_CALLS:
                state = "RECURRING, LOW SAMPLE"
            else:
                state = "RECURRING"
                comparable = [
                    r for r in prior_runs
                    if (r.get("eligible") or 0) >= SMALL_SAMPLE_MIN_CALLS
                    and this_policy
                    and r.get("policy_sha") == this_policy
                    and (r.get("lanes") or []) == this_lanes
                ]
                if comparable:
                    from .simulate import _wilson_ci

                    prior = comparable[-1]  # rows are oldest first
                    ci_now = _wilson_ci(in_dual, eligible)
                    ci_prior = _wilson_ci(
                        (prior.get("dual_kind_call_counts") or {})
                        .get(kind_key, 0),
                        prior["eligible"])
                    if (ci_now and ci_prior
                            and ci_now["low"] > ci_prior["high"]):
                        state = "ELEVATED"
                        elevated_vs = prior["recorded_at"]
        alerts.append({
            "kind_key": kind_key,
            "kind": cat["kind"],
            "state": state,
            "calls_this_run": in_calls,
            "calls_analyzed": analyzed,
            "occurrences": occurrences,
            "eligible": eligible,
            "prior_runs": len(prior_with),
            "prior_dates": prior_dates,
            "elevated_vs": elevated_vs,
        })
    return alerts


def _category_label(kind: str) -> str:
    return {"BARGE-IN": "Caller cut in while the agent was talking (barge-in)",
            "TALK-OVER": "Started before the caller finished (talk-over)"}.get(kind, kind)


def fleet_alert_text(alert: dict) -> str:
    dates = ", ".join(alert["prior_dates"])
    line = (f"{alert['state']}: {_category_label(alert['kind'])} in "
            f"{alert['calls_this_run']} of {alert['calls_analyzed']} calls "
            f"this run ({alert['occurrences']} in the stored window). Also "
            f"present in {alert['prior_runs']} prior run(s): {dates}.")
    if alert["state"] == "RECURRING, LOW SAMPLE":
        line += (f" Eligible sample: {alert['eligible']} dual-channel call"
                 f"{'s' if alert['eligible'] != 1 else ''}, under "
                 f"{SMALL_SAMPLE_MIN_CALLS}.")
    if alert.get("elevated_vs"):
        line += (f" Wilson 95% intervals do not overlap with the run "
                 f"recorded {alert['elevated_vs']} "
                 f"({SMALL_SAMPLE_MIN_CALLS}+ eligible dual-channel calls "
                 "in both runs, same policy and coverage).")
    return line


# --- CLI text ------------------------------------------------------------------

def render_text(result: dict, prior_runs: List[dict]) -> str:
    counts = result["counts"]
    lines = [
        f"hotato scan: {result['directory']}  ({counts['scanned']} recording"
        f"{'s' if counts['scanned'] != 1 else ''}: {counts['analyzed']} "
        f"analyzed, {counts['refused']} refused)",
    ]
    health = result["health"]
    score = health.get("critical_free_call_rate")
    if score is not None:
        # The branded number IS the measured share, times 100; the share
        # line renders directly beneath it as the formula, with the
        # eligible sample size and the analysis-policy sha beside the
        # score. With zero dual-channel calls no score line exists (the
        # headline states why instead; no 0/0 theater).
        n_dual = health["calls_analyzed"]
        lines.append(
            f"  Voice Stability Score: {score}/100  "
            f"({n_dual} dual-channel call{'s' if n_dual != 1 else ''}; "
            f"policy {result['policy_sha']})")
        if health.get("small_sample"):
            lines.append(
                f"  SMALL SAMPLE: {n_dual} dual-channel call"
                f"{'s' if n_dual != 1 else ''}, under the "
                f"{SMALL_SAMPLE_MIN_CALLS}-call bar")
    lines.append(f"  health: {health['headline']}")
    lines.append(f"  {SCAN_FOLDER_NOTE}")
    cm = result.get("channel_mapping")
    if cm:
        if _channels.mapping_needs_line(cm):
            lines.append(_channels.mapping_line(cm))
        if cm.get("swap_suspected_calls"):
            lines.append(
                f"  WARNING: {cm['swap_suspected_calls']} call"
                f"{'s' if cm['swap_suspected_calls'] != 1 else ''} look "
                "swapped under this mapping (the caller channel speaks first "
                "and holds the floor longer): "
                + ", ".join(cm["swap_suspected_files"][:5])
                + (" ..." if cm["swap_suspected_calls"] > 5 else "")
                + ". " + (_folder_advice(result) or
                          "Check which side is the caller and re-run with --caller-channel left|right."))
        elif _folder_advice(result):
            lines.append(f"  {_folder_advice(result)}")
    mono = result.get("mono")
    if mono:
        n_mono = mono["calls_analyzed"]
        lines.append(
            f"  {mono['label']}: {n_mono} call"
            f"{'s' if n_mono != 1 else ''}, {mono['calls_no_critical']} "
            f"with no critical findings ({mono['critical']} critical, "
            f"{mono['warning']} warning)")
        lines.append(f"    {mono['note']}")
    if result.get("coverage"):
        lines.append("  evidence coverage (measured from this run):")
        for lane in result["coverage"]:
            unit = "file" if lane["lane"] == "refused" else "call"
            lines.append(
                f"    {lane['lane']}: {lane['calls']} {unit}"
                f"{'s' if lane['calls'] != 1 else ''} -- {lane['detail']}")
    for alert in fleet_alerts(result, prior_runs):
        lines.append("  " + fleet_alert_text(alert))
    if result["categories"]:
        lines.append("  incidents by category:")
        for cat in result["categories"]:
            worst = _magnitude_text(cat["worst"])
            lines.append(
                f"    {_category_label(cat['kind']):<14} {cat['count']:>3}"
                f"  ({cat['critical']} critical)"
                + (f"  worst {worst}" if worst else "")
            )
    elif counts["analyzed"] > counts.get("not_judged", 0):
        lines.append("  0 incidents across the judged calls: no overlap "
                     "onsets and no silence gaps crossed the bar")
    if result["calls"]:
        lines.append("  worst calls (critical count, then worst measured "
                     "magnitude):")
        for i, c in enumerate(result["calls"][:10], 1):
            worst = _magnitude_text(c["worst"])
            lines.append(
                f"    {i:>2}. {c['source']}  {c['autopsy_id']}  "
                f"{c['critical']} critical, {c['warning']} warning"
                + ("" if c.get("judged", True) else ", not judged")
                + (", crosstalk" if c.get("crosstalk") else "")
                + (f"  worst {worst}" if worst else "")
            )
        if len(result["calls"]) > 10:
            lines.append(f"    ... and {len(result['calls']) - 10} more in "
                         "the report")
    if result.get("not_judged"):
        lines.append("  not judged (with the reason; never scored):")
        for r in result["not_judged"]:
            lines.append(f"    {r['file']}: {r['reason']}")
    unclear = _listed_faults(result)
    if unclear:
        lines.append("  counted, but the recording has a fault:")
        for c in unclear:
            lines += [f"    {c['source']}: {m}" for m in c["signal_faults"]]
    if result["refused"]:
        lines.append("  refused (with the reason; never scored):")
        for r in result["refused"]:
            lines.append(f"    {r['file']}: {r['reason']}")
    cost = result.get("cost")
    if cost and cost["priced_incidents"]:
        lines.append(
            f"  est. cost total: {_autopsy._money(cost['total'], cost['currency'])} "
            f"({cost['priced_incidents']} priced incident"
            f"{'s' if cost['priced_incidents'] != 1 else ''}; "
            f"your figures from {cost['source']})"
        )
    if prior_runs:
        lines.append(
            f"  trend: {len(prior_runs)} prior run"
            f"{'s' if len(prior_runs) != 1 else ''} of this directory in the "
            "store; the report renders the run-over-run strip"
        )
    lines.append(f"  report:   {result['report_path']}")
    lines.append(f"  envelope: {result['envelope_path']}")
    example = next((ref for c in result["calls"][:10] for ref in c.get("pin_refs", [])), None)
    if example:
        lines.append(f"  pin a barge-in or talk-over, e.g. hotato pin {example}")
    return "\n".join(lines)


# --- the self-contained HTML report --------------------------------------------

_EXTRA_CSS = """
.scoreline{font-size:27px;font-weight:800;margin:2px 0 4px}
.healthline{font-size:22px;font-weight:750;margin:2px 0 6px}
.healthnote{color:%(muted)s;font-size:12.5px}
.alertrow{color:%(red)s;font-weight:700;font-size:13px;margin:6px 0}
.trow{display:flex;gap:12px;align-items:baseline;margin:5px 0}
.tstamp{min-width:180px;color:%(muted)s;font-size:12.5px;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.tshare{color:%(cream)s;font-size:13px;font-weight:600}
.tcrit{color:%(muted)s;font-size:12.5px}
.catrow{display:flex;gap:12px;align-items:baseline;margin:6px 0}
.catk{min-width:150px;font-weight:650;font-size:13.5px}
.catn{color:%(cream)s;font-size:13px}
.catw{color:%(muted)s;font-size:12.5px}
.crow{display:flex;gap:12px;align-items:baseline;margin:6px 0;flex-wrap:wrap}
.crank{font-weight:800;font-size:12.5px;color:%(on_accent)s;background:%(caller)s;
 border-radius:7px;padding:2px 9px}
.cfile{min-width:240px;font-size:12.5px;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.cfile a{color:%(cream)s}
.cnum{color:%(muted)s;font-size:12.5px}
.ccrit{color:%(red)s;font-weight:700;font-size:12.5px}
.skiprow{display:flex;gap:10px;margin:6px 0 2px}
.skipf{min-width:220px;color:%(cream)s;font-size:12.5px;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.skipr{color:%(muted)s;font-size:12.5px}
.scopenote{color:%(muted)s;font-size:12.5px;margin:6px 0 12px}
"""


def build_scan_report_html(result: dict, prior_runs: List[dict]) -> str:
    """ONE self-contained HTML folder report in the report/autopsy house
    style: the measured health share as the headline (never a blended
    score), the run-over-run trend strip when prior envelopes exist, the
    per-category breakdown, the worst-calls ranking (each row linking to
    that call's per-call autopsy report next to this file), and the refused
    list with reasons. Zero external requests, zero scripts, no wall clock
    of its own -- the only timestamps on the page are the stored provenance
    of prior runs -- so the same directory + the same prior-run store render
    the same bytes."""
    from . import report as _report

    esc = _report._esc
    css = _report._CSS % _report._C + _EXTRA_CSS % _report._C
    counts = result["counts"]
    health = result["health"]
    inc = result["incidents"]

    body = [
        '<main class="wrap">',
        '<header class="top"><div class="logo"></div><div>',
        '<h1 class="h1">hotato scan</h1>',
        f'<div class="tagline">{esc(result["directory"])} &middot; '
        f'{counts["scanned"]} recording{"s" if counts["scanned"] != 1 else ""}'
        '</div>',
        '<div class="metarow">'
        f'<span class="pill"><b>{counts["analyzed"]}</b> analyzed</span>'
        f'<span class="pill"><b>{counts["refused"]}</b> refused</span>'
        f'<span class="pill"><b>{inc["critical"]}</b> critical incident'
        f'{"" if inc["critical"] == 1 else "s"}</span>'
        f'<span class="pill"><b>{inc["warning"]}</b> warning'
        f'{"" if inc["warning"] == 1 else "s"}</span>'
        '<span class="pill">offline <b>yes</b></span>'
        f'<span class="pill">id <b>{esc(result["id"])}</b></span>'
        '</div></div></header>',
    ]

    gate = result.get("gate")
    if gate:
        label = ("No overall comparison: one or more pairs not judged"
                 if gate["result"] == "not_judged" else gate["result"])
        if gate.get("silences_only"):
            label += (". Only silences were compared, not talk-over, in "
                      f"{len(gate['silences_only'])} one-channel recording(s)")
        body.append(f'<section class="card">Build gate: {esc(label)}</section>')

    score = health.get("critical_free_call_rate")
    health_bits = ['<section class="card"><div class="ctitle">Health</div>']
    if score is not None:
        # The score IS the measured share, times 100; the share line sits
        # directly beneath it as the formula, the eligible sample size and
        # the analysis-policy sha beside the score, and the derivation note
        # points at the share line. Zero dual-channel calls render no score
        # (the headline states why; no 0/0 theater).
        n_dual = health["calls_analyzed"]
        health_bits.append(
            f'<div class="scoreline">Voice Stability Score: {score}/100</div>'
        )
        health_bits.append(
            f'<div class="healthnote">{n_dual} dual-channel call'
            f'{"s" if n_dual != 1 else ""} &middot; policy '
            f'{esc(result["policy_sha"])}</div>')
        if health.get("small_sample"):
            health_bits.append(
                f'<div class="alertrow">SMALL SAMPLE: {n_dual} dual-channel '
                f'call{"s" if n_dual != 1 else ""}, under the '
                f'{SMALL_SAMPLE_MIN_CALLS}-call bar</div>')
    health_bits.append(
        f'<div class="healthline">{esc(health["headline"])}</div>')
    if score is not None:
        health_bits.append(
            f'<div class="healthnote">{esc(SCORE_HOW_NOTE)}</div>')
    health_bits.append(
        f'<div class="healthnote">{esc(SCAN_FOLDER_NOTE)}</div>'
        + _channel_html(result, esc) + '</section>')
    body.append("".join(health_bits))

    mono = result.get("mono")
    if mono:
        n_mono = mono["calls_analyzed"]
        body.append(
            '<section class="card"><div class="ctitle">'
            f'{esc(mono["label"])}</div>'
            f'<div class="healthline">{n_mono} call'
            f'{"s" if n_mono != 1 else ""}, {mono["calls_no_critical"]} '
            f'with no critical findings ({mono["critical"]} critical, '
            f'{mono["warning"]} warning)</div>'
            f'<div class="scopenote">{esc(mono["note"])}</div></section>'
        )

    if result.get("coverage"):
        rows = "".join(
            '<div class="catrow">'
            f'<span class="catk">{esc(lane["lane"])}</span>'
            f'<span class="catn">{lane["calls"]} '
            f'{"file" if lane["lane"] == "refused" else "call"}'
            f'{"s" if lane["calls"] != 1 else ""}</span>'
            f'<span class="catw">{esc(lane["detail"])}</span>'
            '</div>'
            for lane in result["coverage"]
        )
        body.append(
            '<section class="card"><div class="ctitle">Evidence coverage'
            '</div><div class="scopenote">Per-lane measured counts from '
            'what this run actually had; a lane with no evidence in the '
            'run never renders as assessed.</div>' + rows + '</section>'
        )

    alerts = fleet_alerts(result, prior_runs)
    if alerts:
        rows = "".join(
            f'<div class="alertrow">{esc(fleet_alert_text(a))}</div>'
            for a in alerts
        )
        body.append(
            '<section class="card"><div class="ctitle">Recurrence</div>'
            '<div class="scopenote">Incident kinds present in this run that '
            'also appear in stored prior runs of this directory, each with '
            'its measured state (observed / RECURRING / RECURRING, LOW '
            'SAMPLE / ELEVATED); every count and date comes from a measured '
            'aggregate or a stored summary envelope.</div>'
            + rows + '</section>'
        )

    if prior_runs:
        rows = "".join(
            '<div class="trow">'
            f'<span class="tstamp">{esc(r["recorded_at"])}</span>'
            f'<span class="tshare">{r["calls_no_critical"]} of '
            f'{r["analyzed"]} calls with no critical incidents</span>'
            f'<span class="tcrit">{r["critical_incidents"]} critical '
            f'incident{"" if r["critical_incidents"] == 1 else "s"}</span>'
            '</div>'
            for r in prior_runs
        )
        rows += (
            '<div class="trow"><span class="tstamp">this run</span>'
            f'<span class="tshare">{health["calls_no_critical"]} of '
            f'{health["calls_analyzed"]} calls with no critical incidents'
            '</span>'
            f'<span class="tcrit">{inc["critical"]} critical incident'
            f'{"" if inc["critical"] == 1 else "s"}</span></div>'
        )
        body.append(
            '<section class="card"><div class="ctitle">Run over run</div>'
            '<div class="scopenote">Prior runs of this directory, from the '
            'summary envelopes stored beside this report; each timestamp is '
            'the provenance recorded when that envelope was first written.'
            '</div>' + rows + '</section>'
        )

    if result["categories"]:
        rows = "".join(
            '<div class="catrow">'
            f'<span class="catk">{esc(_category_label(cat["kind"]))}</span>'
            f'<span class="catn">{cat["count"]} incident'
            f'{"" if cat["count"] == 1 else "s"} &middot; '
            f'{cat["critical"]} critical</span>'
            + (f'<span class="catw">worst {esc(_magnitude_text(cat["worst"]))}'
               '</span>' if cat["worst"] else '')
            + '</div>'
            for cat in result["categories"]
        )
        body.append(
            '<section class="card"><div class="ctitle">Incidents by category'
            '</div>' + rows + '</section>'
        )
    elif counts["analyzed"] > counts.get("not_judged", 0):
        body.append(
            '<section class="card"><div class="subtle">0 incidents across '
            'the judged calls: no overlap onsets and no silence gaps '
            'crossed the bar.</div></section>'
        )

    if result["calls"]:
        rows = []
        for i, c in enumerate(result["calls"], 1):
            href = os.path.basename(c["report_path"])
            worst = _magnitude_text(c["worst"])
            crit_html = (
                f'<span class="ccrit">{c["critical"]} critical</span>'
                if c["critical"] else
                '<span class="cnum">0 critical</span>'
                if c.get("judged", True) else
                '<span class="cnum">not judged</span>'
            )
            rows.append(
                '<div class="crow">'
                f'<span class="crank">#{i}</span>'
                + (f'<span class="cfile"><a href="{esc(href)}">{esc(c["source"])}</a></span>'
                   if href else f'<span class="cfile">{esc(c["source"])}</span>')
                + crit_html +
                f'<span class="cnum">{c["warning"]} warning'
                f'{"" if c["warning"] == 1 else "s"} &middot; '
                f'{c["duration_sec"]:.1f}s &middot; {esc(c["mode"])}</span>'
                + (f'<span class="cnum">worst {esc(worst)}</span>'
                   if worst else '')
                + ('' if c.get("judged", True) or not c["critical"] else
                   '<span class="cnum">not fully judged</span>')
                + ('<span class="cnum">crosstalk</span>'
                   if c.get("crosstalk") else '')
                + '</div>'
            )
        body.append(
            '<section class="card"><div class="ctitle">Worst calls</div>'
            '<div class="scopenote">Ranked by critical count, then worst '
            'measured magnitude; each call links to its own autopsy report '
            'next to this file.</div>' + "".join(rows) + '</section>'
        )

    if result.get("not_judged"):
        rows = "".join(
            f'<div class="skiprow"><span class="skipf">{esc(r["file"])}</span>'
            f'<span class="skipr">{esc(r["reason"])}</span></div>'
            for r in result["not_judged"]
        )
        body.append(
            '<section class="card"><div class="ctitle">Not judged</div>'
            '<div class="scopenote">A voice was too unclear on its channel to '
            'say whether these calls are clean; never counted in the health '
            'share.</div>' + rows + '</section>'
        )

    unclear = _listed_faults(result)
    if unclear:
        rows = "".join(
            f'<div class="skiprow"><span class="skipf">{esc(c["source"])}</span>'
            f'<span class="skipr">{esc(m)}</span></div>'
            for c in unclear for m in c["signal_faults"]
        )
        body.append(
            '<section class="card"><div class="ctitle">Counted, but the '
            'recording has a fault</div>' + rows + '</section>'
        )

    if result["refused"]:
        rows = "".join(
            f'<div class="skiprow"><span class="skipf">{esc(r["file"])}</span>'
            f'<span class="skipr">{esc(r["reason"])}</span></div>'
            for r in result["refused"]
        )
        body.append(
            '<section class="card"><div class="ctitle">Refused files</div>'
            '<div class="scopenote">Not scorable as call audio, reported '
            'with the reason; never scored, never counted in the health '
            'share.</div>' + rows + '</section>'
        )

    cost = result.get("cost")
    if cost and cost["priced_incidents"]:
        body.append(
            '<section class="card"><div class="ctitle">est. cost total: '
            f'{esc(_autopsy._money(cost["total"], cost["currency"]))}</div>'
            f'<div class="scopenote">{cost["priced_incidents"]} priced '
            f'incident{"" if cost["priced_incidents"] == 1 else "s"} across '
            f'the analyzed calls, your figures from {esc(cost["source"])}; '
            'with no cost config no figure renders.</div></section>'
        )

    body.append(
        '<footer class="foot"><div class="scopenote"><b>Method.</b> '
        'The autopsy engine over every recording: deterministic energy '
        'measurement over time, per-frame RMS, a transparent activity '
        'threshold, and the timing walk. The health figure is the measured '
        'share of analyzed calls with zero critical incidents; categories '
        'and calls keep their own measured numbers beside it. Offline; '
        'nothing leaves this file.</div></footer>'
    )
    body.append('</main>')

    if health.get("share") is not None:
        title = (f"hotato scan: {result['directory']}, "
                 f"{health['calls_no_critical']} of "
                 f"{health['calls_analyzed']} dual-channel calls with no "
                 "critical incidents")
    else:
        title = f"hotato scan: {result['directory']}"
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{esc(title)}</title>"
        f"<style>{css}</style></head><body>"
        + "".join(body)
        + f"{_attribution_footer()}</body></html>\n"
    )

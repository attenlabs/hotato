"""``hotato.catalog``: one list of every metric hotato computes or judges.

Buyers compare voice-QA tools by their metric list, and hotato's metrics live
in several places: the audio timing fields of the scored ``envelope.v1``
events, the per-stage latency computed from OTel spans, the per-channel
acoustic and speech-quality measures, the deterministic assertion kinds, the
bundled assertion and judge rubric packs, the scorecard's reliability rates,
and any custom metric plugins a team has loaded. :func:`catalog` gathers them
into one list.

Built from the registries, never from a hand-kept list:

* timing: the ``verdict`` and ``signals`` properties of the shipped
  ``envelope.v1`` schema;
* latency by stage: :data:`hotato.latency_stages.STAGES`;
* acoustic: the keys :func:`hotato.acoustic.channel_acoustics` returns;
* speech quality: :data:`hotato.metrics.SPEECH_QUALITY_FIELDS`;
* assertion kinds: :data:`hotato.assert_.ALL_KINDS`;
* packs: the assertion pack manifest and the judge rubric pack manifest;
* reliability: the keys :func:`hotato.simulate.reliability` returns;
* custom: :func:`hotato.metrics.registry` (only plugins already loaded).

The labels below (a readable name, a family, a unit) are keyed by registry
entry. A registry entry with no label is still listed, under a name derived
from its id, so the catalog never drops a metric; the test suite fails on any
such entry, and on any label whose registry entry no longer exists.

Every entry carries ``id``, ``name``, ``family`` (one of :data:`FAMILIES`),
``measured`` (one of :data:`METHODS`), ``unit``, ``produced_by`` (the command
or config that yields it), ``source`` (the registry it was read from) and
``description``. Pure and deterministic: same package, same list.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "FAMILIES",
    "METHODS",
    "catalog",
    "family_counts",
    "unlabelled",
    "stale_labels",
    "render_text",
    "render_markdown",
    "catalog_json",
]

FAMILIES: Tuple[str, ...] = (
    "Timing and turn-taking",
    "Latency by stage",
    "Conversation and task",
    "Safety and compliance",
    "Speech and audio",
    "Custom",
)

# How a metric is measured. audio: from the decoded recording; trace: from
# OTel / voice_trace.v1 spans; transcript: a deterministic check over the
# transcript text; assertion: a deterministic check over the trace, backend
# state or scored timing; judge: the model-judged rubric lane (advisory unless
# gated); human: a person decides.
METHODS: Tuple[str, ...] = ("audio", "trace", "transcript", "assertion", "judge", "human")

_TIMING = "Timing and turn-taking"
_LATENCY = "Latency by stage"
_TASK = "Conversation and task"
_SAFETY = "Safety and compliance"
_SPEECH = "Speech and audio"
_CUSTOM = "Custom"

# ---------------------------------------------------------------------------
# Labels, keyed by registry entry
# ---------------------------------------------------------------------------

_TIMING_CMD = "hotato check call.wav --onset SECONDS --expect yield --format json"

# envelope.v1 event field path -> (id, name, unit, description)
_TIMING_LABELS: Dict[str, Tuple[str, str, str, str]] = {
    "verdict.did_yield": (
        "timing.did_yield", "Agent yielded", "bool",
        "whether the agent stopped talking after the caller took the floor"),
    "verdict.seconds_to_yield": (
        "timing.seconds_to_yield", "Time to yield", "s",
        "seconds from the caller's onset to the agent going quiet"),
    "verdict.talk_over_sec": (
        "timing.talk_over_sec", "Talk-over", "s",
        "seconds both voices were active at once after the caller's onset"),
    "signals.latency.response_gap_sec": (
        "timing.response_gap_sec", "Response gap", "s",
        "seconds from the end of the caller's turn to the agent's next onset"),
    "signals.latency.premature_start_sec": (
        "timing.premature_start_sec", "Premature start", "s",
        "seconds the agent started before the caller finished"),
    "signals.resume.resumed": (
        "timing.resumed", "Resumed after yield", "bool",
        "whether the agent started speaking again within the window after yielding"),
    "signals.resume.resume_gap_sec": (
        "timing.resume_gap_sec", "Resume gap", "s",
        "seconds from the yield to the agent's fresh onset"),
    "signals.resume.restart_suspected": (
        "timing.restart_suspected", "Restart suspected", "bool",
        "the longest post-resume run is unusually long, a timing sign of "
        "re-answering from the top"),
}
# Schema fields that are not metrics of their own, with the reason.
_TIMING_EXCLUDED: Dict[str, str] = {
    "verdict.passed": "the gate verdict built from the measures, not a measure",
    "verdict.reasons": "the plain-language reasons behind the verdict",
    "signals.barge_in.did_yield": "mirror of verdict.did_yield on the signal bus",
    "signals.barge_in.time_to_yield_sec": "mirror of verdict.seconds_to_yield",
    "signals.barge_in.talk_over_sec": "mirror of verdict.talk_over_sec",
}

_LATENCY_CMD = "hotato trace latency --otel trace.jsonl"
# latency_stages.STAGES key -> description (the name is the stage's own label)
_LATENCY_LABELS: Dict[str, str] = {
    "stt": "speech-to-text latency per turn, with the call's P50 and P95",
    "turn_detection": "end-of-turn decision delay per turn (lk.end_of_turn_delay or "
                      "an eou_detection span), with the call's P50 and P95",
    "llm_ttft": "LLM time to first token per turn, with the call's P50 and P95",
    "llm_total": "LLM call duration per turn, with the call's P50 and P95",
    "tts_ttfb": "text-to-speech time to first byte per turn, with the call's P50 and P95",
    "e2e": "end of caller speech to first agent audio per turn, with the call's "
           "P50 and P95",
}

_ACOUSTIC_CMD = "hotato check call.wav --out report.html (acoustic table)"
# channel_acoustics key -> (name, unit, description)
_ACOUSTIC_LABELS: Dict[str, Tuple[str, str, str]] = {
    "snr_db": ("Signal-to-noise estimate", "dB",
               "speech-frame RMS against noise-floor-frame RMS, per channel"),
    "percent_silence": ("Silence share", "%",
                        "share of frames the energy VAD marks inactive, per channel"),
    "energy_burst_rate_per_min": ("Energy burst rate", "per min",
                                  "sustained bursts of acoustic energy per minute "
                                  "(bursts, never words)"),
    "clipping_fraction": ("Clipping fraction", "ratio",
                          "share of samples at or above 0.99 of full scale, "
                          "per channel"),
}
_ACOUSTIC_EXCLUDED: Dict[str, str] = {
    "channel": "the channel index",
    "role": "the mapped party label",
    "duration_sec": "the channel's decoded length",
    "snr_null_reason": "why snr_db is null",
    "energy_bursts": "the count behind energy_burst_rate_per_min",
}

_SPEECH_QUALITY_CMD = "hotato metrics speech-quality call.wav"
_SPEECH_QUALITY_NAMES: Dict[str, str] = {
    "clipping_ratio": "Clipping ratio",
    "silence_ratio": "Silence ratio",
    "active_level_dbfs": "Active speech level",
    "loudness_range_db": "Loudness range",
}

# assert_.ALL_KINDS entry -> (name, family, measured, description)
_KIND_LABELS: Dict[str, Tuple[str, str, str, str]] = {
    "phrase": ("Phrase spoken or absent", _TASK, "transcript",
               "a phrase or pattern is (or is not) said, optionally by role and position"),
    "pii": ("PII detector", _SAFETY, "transcript",
            "SSN, card (Luhn), email or phone detected in the transcript"),
    "policy": ("Policy rules", _SAFETY, "transcript",
               "banned and required phrasing from a policy pack"),
    "tool_call": ("Tool called", _TASK, "assertion",
                  "a named tool call with matching arguments, from the trace"),
    "outcome": ("Say-do outcome", _TASK, "assertion",
                "what the agent said matches what the backend did"),
    "tool_result": ("Tool result", _TASK, "assertion",
                    "a tool span returned the expected result"),
    "tool_error": ("Tool error", _TASK, "assertion",
                   "a tool span errored (or did not)"),
    "http_result": ("HTTP result", _TASK, "assertion",
                    "an HTTP span returned the expected status"),
    "state": ("Backend state", _TASK, "assertion",
              "the post-call system of record holds the expected value"),
    "state_change": ("Backend state change", _TASK, "assertion",
                     "a value in the system of record changed as expected"),
    "handoff": ("Handoff", _TASK, "assertion",
                "the call was transferred to the expected destination"),
    "dtmf": ("DTMF digits", _TASK, "assertion",
             "the expected touch-tone digits were sent"),
    "termination": ("Call termination", _TASK, "assertion",
                    "the call ended the expected way"),
    "latency": ("Latency budget", _LATENCY, "assertion",
                "a timing field, or the slowest matching span, stays under a maximum"),
    "timing_contract": ("Timing contract", _TIMING, "assertion",
                        "a pinned turn-taking contract bundle re-scores as passing"),
    "entity_accuracy": ("Entity accuracy", _TASK, "assertion",
                        "tool arguments match the reference entities"),
    "sequence": ("Tool sequence", _TASK, "assertion",
                 "tool calls happen in the expected order"),
    "count": ("Count bound", _TASK, "assertion",
              "a phrase or span occurs within a count range"),
    "formula": ("Formula", _CUSTOM, "assertion",
                "a boolean formula over other assertion results"),
    "order": ("Phrase order", _TASK, "transcript",
              "one phrase is said before another"),
    "custom": ("Custom metric", _CUSTOM, "assertion",
               "a team's own deterministic metric, written as a Python function"),
    "judge_rubric": ("Judge rubric", _CUSTOM, "judge",
                     "your own criterion, scored by the pinned local judge"),
    "human_rubric": ("Human rubric", _CUSTOM, "human",
                     "your own criterion, decided by a person"),
}

# simulate.reliability key -> (id, name, description)
_RELIABILITY_CMD = "hotato test run FILE --repetitions N"
_RELIABILITY_LABELS: Dict[str, Tuple[str, str, str]] = {
    "pass_at_1": ("reliability.pass_at_1", "pass@1",
                  "share of runs that passed"),
    "pass_at_k": ("reliability.pass_at_k", "pass@k",
                  "whether at least one of k runs passed"),
    "pass_caret_k": ("reliability.pass_caret_k", "pass^k",
                     "whether all k runs passed"),
    "ci": ("reliability.wilson_ci", "Wilson interval",
           "95% Wilson score interval on pass@1"),
}
# assertion pack set -> family (every pack in a set shares its family)
_ASSERTION_PACK_SET_FAMILY: Dict[str, str] = {
    "hotato-compliance-packs": _SAFETY,
}

_RELIABILITY_EXCLUDED: Dict[str, str] = {
    "n": "the run count", "k": "the run count", "passes": "the pass count",
    "note": "the method statement",
}


# ---------------------------------------------------------------------------
# Registry readers
# ---------------------------------------------------------------------------

def _entry(id_: str, name: str, family: str, measured: str, unit: str,
           produced_by: str, source: str, description: str) -> Dict[str, Any]:
    return {"id": id_, "name": name, "family": family, "measured": measured,
            "unit": unit, "produced_by": produced_by, "source": source,
            "description": description}


def _envelope_timing_fields() -> List[str]:
    """Every field path under the ``verdict`` and ``signals`` objects of the
    shipped envelope.v1 event schema (``signals.<ns>.<field>``; a namespace
    with no ``properties`` contributes its ``required`` names)."""
    from importlib import resources

    # open-ok: bundled importlib resource (installed package data, not a user path)
    text = resources.files("hotato").joinpath("schema", "envelope.v1.json").read_text(
        encoding="utf-8")
    event = json.loads(text)["definitions"]["event"]["properties"]
    out = [f"verdict.{k}" for k in event["verdict"].get("properties", {})]
    for ns, block in event["signals"].get("properties", {}).items():
        fields = list(block.get("properties", {})) or list(block.get("required", []))
        out.extend(f"signals.{ns}.{k}" for k in fields)
    return out


def _acoustic_fields() -> List[str]:
    """The keys of one channel's acoustic block, read by running
    :func:`hotato.acoustic.channel_acoustics` on a fixed tiny signal."""
    from .acoustic import channel_acoustics

    probe = [0.0] * 1600 + [0.25] * 1600
    return list(channel_acoustics(probe, 16000, channel=0))


def _reliability_fields() -> List[str]:
    from .simulate import reliability

    return list(reliability([True, False]))


def _timing_entries() -> List[Dict[str, Any]]:
    out = []
    for path in _envelope_timing_fields():
        if path in _TIMING_EXCLUDED:
            continue
        id_, name, unit, desc = _TIMING_LABELS.get(
            path, (f"timing.{path.rsplit('.', 1)[-1]}", path, "", ""))
        out.append(_entry(id_, name, _TIMING, "audio", unit, _TIMING_CMD,
                          f"envelope.v1 events[].{path}", desc))
    return out


def _latency_entries() -> List[Dict[str, Any]]:
    from .latency_stages import STAGES

    return [_entry(f"latency.{key}", label, _LATENCY, "trace", "ms", _LATENCY_CMD,
                   "latency_stages.STAGES", _LATENCY_LABELS.get(key, ""))
            for key, label in STAGES]


def _speech_entries() -> List[Dict[str, Any]]:
    from .metrics import SPEECH_QUALITY_FIELDS

    out = []
    for key in _acoustic_fields():
        if key in _ACOUSTIC_EXCLUDED:
            continue
        name, unit, desc = _ACOUSTIC_LABELS.get(key, (key, "", ""))
        out.append(_entry(f"audio.{key}", name, _SPEECH, "audio", unit, _ACOUSTIC_CMD,
                          "acoustic.channel_acoustics", desc))
    for key, unit, desc in SPEECH_QUALITY_FIELDS:
        out.append(_entry(f"speech_quality.{key}", _SPEECH_QUALITY_NAMES.get(key, key),
                          _SPEECH, "audio", unit, _SPEECH_QUALITY_CMD,
                          "metrics.SPEECH_QUALITY_FIELDS", desc))
    return out


def _kind_command(kind: str) -> str:
    if kind == "judge_rubric" or kind == "human_rubric":
        return f"hotato test run --rubric FILE (kind: {kind})"
    if kind == "custom":
        return "hotato test run --assert FILE --metrics PATH (kind: custom)"
    return f"hotato test run --assert FILE (kind: {kind})"


def _kind_entries() -> List[Dict[str, Any]]:
    from .assert_ import ALL_KINDS

    out = []
    for kind in ALL_KINDS:
        name, family, measured, desc = _KIND_LABELS.get(
            kind, (kind, _CUSTOM, "assertion", ""))
        unit = "pass/fail/inconclusive"
        out.append(_entry(f"assert.{kind}", name, family, measured, unit,
                          _kind_command(kind), "assert_.ALL_KINDS", desc))
    return out


def _assertion_pack_entries() -> List[Dict[str, Any]]:
    from . import assert_packs as AP
    from .assert_ import KINDS

    transcript_kinds = {k for k in KINDS if _KIND_LABELS.get(k, ("", "", ""))[2] == "transcript"}
    out = []
    for e in AP.list_entries():
        measured = ("transcript" if set(e["kinds"]) <= transcript_kinds else "assertion")
        out.append(_entry(
            f"pack.{e['name']}", e.get("title") or e["name"],
            _ASSERTION_PACK_SET_FAMILY.get(AP.PACK_SET_NAME, _CUSTOM), measured,
            "pass/fail/inconclusive",
            f"hotato test run --assert {e['name']} --transcript call.json",
            f"assertion packs ({AP.PACK_SET_NAME})", e.get("description") or ""))
    return out


def _rubric_pack_entries() -> List[Dict[str, Any]]:
    from . import rubric as R

    out = []
    for e in R.rubric_pack_entries():
        family = e.get("family")
        if family not in FAMILIES:
            raise ValueError(
                f"rubric pack {e['name']!r}: family {family!r} is not one of {FAMILIES}")
        cmd = f"hotato test run --rubric {e['name']} --transcript call.json"
        if e["knowledge"]:
            cmd += " --knowledge FILE"
        for rid in e["rubric_ids"]:
            out.append(_entry(
                f"rubric.{rid}", e.get("title") or rid, family, "judge",
                "pass/fail/inconclusive", cmd, f"rubric packs ({R.RUBRIC_PACK_SET})",
                e.get("description") or ""))
    return out


def _reliability_entries() -> List[Dict[str, Any]]:
    out = []
    for key in _reliability_fields():
        if key in _RELIABILITY_EXCLUDED:
            continue
        id_, name, desc = _RELIABILITY_LABELS.get(key, (f"reliability.{key}", key, ""))
        unit = {"ci": "interval", "pass_at_1": "rate 0-1"}.get(key, "indicator 0/1")
        out.append(_entry(id_, name, _TASK, "assertion", unit, _RELIABILITY_CMD,
                          "simulate.reliability", desc))
    return out


def _plugin_entries() -> List[Dict[str, Any]]:
    from . import metrics as M

    out = []
    for name, spec in sorted(M.registry().items()):
        cmd = ("hotato test run --rubric FILE --metrics PATH (kind: custom)"
               if spec.judged else
               "hotato test run --assert FILE --metrics PATH (kind: custom)")
        out.append(_entry(f"custom.{name}", name, _CUSTOM,
                          "judge" if spec.judged else "assertion",
                          "pass/fail/inconclusive", cmd,
                          f"custom metric plugin ({spec.source})", spec.description))
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def catalog(*, include_plugins: bool = False) -> List[Dict[str, Any]]:
    """Every metric hotato computes or judges, in family order (see
    :data:`FAMILIES`), then by id. ``include_plugins`` adds the custom metric
    plugins already in :func:`hotato.metrics.registry` (this function never
    loads plugin code itself)."""
    entries = (_timing_entries() + _latency_entries() + _kind_entries()
               + _assertion_pack_entries() + _rubric_pack_entries()
               + _reliability_entries() + _speech_entries())
    if include_plugins:
        entries += _plugin_entries()
    ids = [e["id"] for e in entries]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:  # pragma: no cover - a registry collision is a packaging defect
        raise ValueError(f"metric catalog has duplicate id(s): {dupes}")
    order = {f: i for i, f in enumerate(FAMILIES)}
    return sorted(entries, key=lambda e: (order[e["family"]], e["id"]))


def family_counts(entries: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Metric count per family, every family listed (zero included)."""
    counts = {f: 0 for f in FAMILIES}
    for e in entries:
        counts[e["family"]] += 1
    return counts


def unlabelled() -> List[str]:
    """Registry entries the catalog lists without a curated label (the test
    suite requires this to be empty)."""
    from .assert_ import ALL_KINDS
    from .latency_stages import STAGES
    from .metrics import SPEECH_QUALITY_FIELDS

    out = [f"envelope:{p}" for p in _envelope_timing_fields()
           if p not in _TIMING_LABELS and p not in _TIMING_EXCLUDED]
    out += [f"stage:{k}" for k, _ in STAGES if k not in _LATENCY_LABELS]
    out += [f"acoustic:{k}" for k in _acoustic_fields()
            if k not in _ACOUSTIC_LABELS and k not in _ACOUSTIC_EXCLUDED]
    out += [f"speech_quality:{k}" for k, _, _ in SPEECH_QUALITY_FIELDS
            if k not in _SPEECH_QUALITY_NAMES]
    out += [f"kind:{k}" for k in ALL_KINDS if k not in _KIND_LABELS]
    out += [f"reliability:{k}" for k in _reliability_fields()
            if k not in _RELIABILITY_LABELS and k not in _RELIABILITY_EXCLUDED]
    from .assert_packs import PACK_SET_NAME

    if PACK_SET_NAME not in _ASSERTION_PACK_SET_FAMILY:
        out.append(f"pack_set:{PACK_SET_NAME}")
    return out


def stale_labels() -> List[str]:
    """Curated labels whose registry entry no longer exists (the test suite
    requires this to be empty, so a removed field cannot linger as a label)."""
    from .assert_ import ALL_KINDS
    from .latency_stages import STAGES
    from .metrics import SPEECH_QUALITY_FIELDS

    fields = set(_envelope_timing_fields())
    out = [f"envelope:{p}" for p in list(_TIMING_LABELS) + list(_TIMING_EXCLUDED)
           if p not in fields]
    stages = {k for k, _ in STAGES}
    out += [f"stage:{k}" for k in _LATENCY_LABELS if k not in stages]
    acoustic = set(_acoustic_fields())
    out += [f"acoustic:{k}" for k in list(_ACOUSTIC_LABELS) + list(_ACOUSTIC_EXCLUDED)
            if k not in acoustic]
    sq = {k for k, _, _ in SPEECH_QUALITY_FIELDS}
    out += [f"speech_quality:{k}" for k in _SPEECH_QUALITY_NAMES if k not in sq]
    out += [f"kind:{k}" for k in _KIND_LABELS if k not in ALL_KINDS]
    rel = set(_reliability_fields())
    out += [f"reliability:{k}" for k in list(_RELIABILITY_LABELS)
            + list(_RELIABILITY_EXCLUDED) if k not in rel]
    return out


def catalog_json(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The ``hotato metrics --format json`` payload."""
    from . import errors as _errors

    return {
        "tool": _errors.TOOL,
        "schema_version": _errors.SCHEMA_VERSION,
        "kind": "metric-catalog",
        "families": list(FAMILIES),
        "methods": list(METHODS),
        "counts": family_counts(entries),
        "total": len(entries),
        "metrics": list(entries),
    }


def _table(rows: List[List[str]], head: List[str]) -> List[str]:
    widths = [max(len(r[i]) for r in [head] + rows) for i in range(len(head))]
    return ["  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip()
            for r in [head] + rows]


def render_text(entries: Sequence[Dict[str, Any]],
                family: Optional[str] = None) -> str:
    """The catalog as a plain-text table, one block per family."""
    lines = [f"{len(entries)} metric(s) hotato computes or judges"]
    counts = family_counts(entries)
    for fam in FAMILIES:
        if family is not None and fam != family:
            continue
        rows = [[e["id"], e["name"], e["measured"], e["unit"]]
                for e in entries if e["family"] == fam]
        if not rows:
            continue
        lines.append("")
        lines.append(f"{fam} ({counts[fam]})")
        lines.extend(_table(rows, ["id", "name", "measured", "unit"]))
    lines.append("")
    lines.append("JSON with the producing command per metric: hotato metrics --format json")
    return "\n".join(lines) + "\n"


def _md_cell(text: str) -> str:
    return str(text).replace("|", "\\|")


def render_markdown(entries: Sequence[Dict[str, Any]]) -> str:
    """``docs/metrics.md``: the catalog as Markdown (``scripts/build_metrics_doc.py``
    writes it; a test keeps the committed copy equal to this output)."""
    counts = family_counts(entries)
    out = [
        "# Metric catalog",
        "",
        "<!-- Generated by scripts/build_metrics_doc.py from hotato.catalog. "
        "Do not edit by hand. -->",
        "",
        "Every metric hotato computes or judges, in one list. The list is read "
        "from hotato's own registries (the envelope schema, the latency stages, "
        "the acoustic and speech-quality measures, the assertion kinds, the "
        "bundled assertion and rubric packs, and the reliability rates), so it "
        "matches the installed version. Print it from the CLI:",
        "",
        "```bash",
        "hotato metrics                 # table, grouped by family",
        "hotato metrics --format json   # every field, including the producing command",
        "hotato metrics --metrics PATH  # also list your custom metric plugins",
        "```",
        "",
        "Columns: **measured** is how the number is produced: `audio` (the "
        "decoded two-channel recording), `trace` (OTel or voice_trace.v1 "
        "spans), `transcript` (a deterministic check over the transcript "
        "text), `assertion` (a deterministic check over the trace, backend "
        "state or scored timing), `judge` (the model-judged rubric lane, "
        "advisory unless gated, see [RUBRIC.md](RUBRIC.md)) or `human` (a "
        "person decides). **Produced by** is the command or config that "
        "yields it.",
        "",
        "## Count by family",
        "",
        "| Family | Metrics |",
        "| --- | ---: |",
    ]
    for fam in FAMILIES:
        out.append(f"| {fam} | {counts[fam]} |")
    out.append(f"| **Total** | **{len(entries)}** |")
    for fam in FAMILIES:
        rows = [e for e in entries if e["family"] == fam]
        out += ["", f"## {fam}", ""]
        if not rows:
            out.append("Custom metric plugins you load with `--metrics PATH` "
                       "are listed here by `hotato metrics --metrics PATH`; see "
                       "[CUSTOM-METRICS.md](CUSTOM-METRICS.md).")
            continue
        out += ["| ID | Name | Measured | Unit | Produced by | Description |",
                "| --- | --- | --- | --- | --- | --- |"]
        for e in rows:
            out.append("| " + " | ".join([
                f"`{e['id']}`", _md_cell(e["name"]), e["measured"],
                _md_cell(e["unit"]), f"`{_md_cell(e['produced_by'])}`",
                _md_cell(e["description"]),
            ]) + " |")
    out += [
        "",
        "## Speech-quality proxy",
        "",
        "`hotato metrics speech-quality call.wav` measures each channel of a "
        "WAV with the same decoder, framing (20 ms frames, 10 ms hop) and "
        "energy VAD the scorer uses. `clipping_ratio` counts samples at or "
        "above 0.99 of full scale (the same measure as `audio.clipping_fraction`, "
        "reported here beside the level measures); `silence_ratio` counts frames below the channel's "
        "energy gate (noise floor plus the VAD's relative threshold); "
        "`active_level_dbfs` and `loudness_range_db` are the median and the "
        "95th minus 10th percentile (nearest rank) of the frames at or above "
        "that gate, reported once at least 20 frames reach it. The range is "
        "over unweighted frame RMS, not EBU R128 loudness range. These are "
        "capture-quality signal measures: none of them measures "
        "intelligibility, word content, or a listener's opinion score.",
        "",
    ]
    return "\n".join(out)

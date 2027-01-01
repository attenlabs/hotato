"""``hotato check <recording>``: the zero-config forensics front door.

Drop one call recording in; get the incidents out. No scenarios, no labels,
no flags required: a WAV reads natively, an mp3/m4a converts through ffmpeg
when it is on PATH, and the output is the incident list -- barge-in,
talk-over, dead air, latency spikes -- each with a timestamp and the measured
magnitude, plus ONE self-contained HTML report (waveform, incident markers,
per-incident cards). Scoring runs offline; hotato connects only to services you configure.

Two analysis modes, split by what the recording physically supports:

  * STEREO (two channels: caller on one, agent on the other) runs the
    EXISTING deterministic whole-call scanner (``hotato.scan``) unchanged --
    the same walk, the same numbers, byte-for-byte. Same file in, same bytes
    out, every run.
  * MONO (one mixed channel) is analyzed BEST-EFFORT with the same energy
    VAD: silence timing -- dead air, long gaps -- is measurable from one
    channel and is reported with a MEASURED confidence (how far the gap's
    energy sits below the speech-activity threshold). Talk-over and barge-in
    attribution comes from a two-channel recording, where the caller and the
    agent are physically separated; that functional scope is stated once in
    the output. Nothing is guessed: every mono finding is a measured silence
    span, and its confidence is derived from the measured energy margin.

An unreadable input is refused with the reason (exit 2), never scored, and so
is a two-channel recording the input-health gate refuses (identical channels,
a silent channel, too little speech to attribute a turn) -- the same gate,
reason and next step ``hotato trust`` applies, so the front door and the
input-health check never disagree about one file.

Incident vocabulary (mapped 1:1 from the scanner's candidate kinds; the
scanner's ``candidate_plain_english`` sentence rides along unchanged):

  BARGE-IN        the caller took the floor while the agent was talking
                  (scan: ``overlap_while_agent_talking``). CRITICAL when the
                  agent kept talking over the caller for more than the
                  prompt-yield ceiling (0.815 s, the same bar
                  ``investigate label`` pins) or never went quiet in the
                  search window.
  TALK-OVER       the agent started a fresh utterance over the caller
                  (scan: ``agent_start_during_caller``). CRITICAL past the
                  same 0.815 s ceiling.
  DEAD AIR        a long everything-stopped gap (scan: ``long_response_gap``
                  at >= 5.0 s, ``agent_stop_no_caller``, or a mono silence
                  span >= 5.0 s). CRITICAL at >= 5.0 s.
  LATENCY SPIKE   a response gap over the 2.0 s minimum but under the
                  dead-air bar (scan: ``long_response_gap`` in 2.0..5.0 s,
                  or the mono equivalent).
  ECHO SUSPECTED  the caller channel rises and falls with the agent's audio (scan:
                  ``echo_correlated_activity``); always a WARNING caveat.
                  A BARGE-IN or TALK-OVER whose onset falls inside a caller
                  run the echo check flags may be the agent hearing itself, so it
                  is listed as ECHO SUSPECTED too (same rank, measured
                  overlap kept, ``downgraded_from`` says what it was).

The AUTOPSY ID is content-derived: ``apx-`` + the first 12 hex chars of the
sha256 of the INPUT file's bytes, so the same recording gets the same id on
every machine, every run (an mp3's id hashes the mp3 bytes, not the converted
WAV, so it is independent of the local ffmpeg build). Incidents are addressed
as ``<autopsy-id>#<rank>`` -- the id shape a later ``hotato pin <id>`` can
resolve without re-running the analysis. The HTML report is content-addressed
too (``hotato-output/autopsy-<id>.html``), so its path -- and, with no wall
clock anywhere on the page, its bytes -- are stable across runs of the same
file. The page carries the source file's name, so the same recording under two
names renders two reports at that one content-addressed path: the later run
wins.

est. cost lines render ONLY when the operator supplies a cost config
(``--cost-config FILE``); with no config there is no dollar figure anywhere.
The config maps incident kinds to the operator's OWN per-incident figures:

    {"currency": "USD",
     "per_incident": {"dead-air": 3.0, "barge-in": 2.0,
                      "talk-over": 2.0, "latency-spike": 1.0}}
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import tempfile
import wave
from typing import List, Optional, Tuple

from . import channels as _channels
from . import words as _words
from ._engine.audio import to_dbfs
from ._engine.score import ScoreConfig
from ._engine.vad import energy_vad
from .atlas_ids import atlas_for_kind
from .attribution import footer_html as _attribution_footer
from .errors import open_regular as _open_regular
from .errors import wav_read as _wav_read
from .pause import TALK_OVER_CRITICAL_SEC
from .signal_check import is_judged
from .signal_check import noise_counted as _noise_counted

__all__ = [
    "OUT_DIR",
    "DEAD_AIR_CRITICAL_SEC",
    "TALK_OVER_CRITICAL_SEC",
    "MONO_SCOPE_NOTE",
    "COST_KIND_KEYS",
    "autopsy_id",
    "echo_covered",
    "incidents_from_candidates",
    "load_cost_config",
    "run_autopsy",
    "envelope_dict",
    "build_report_html",
    "render_text",
    "quick_start_text",
]

# Artifacts land here (created on demand, project-local, git-ignorable) --
# the report path stays relative so the printed line is machine-independent.
OUT_DIR = "hotato-output"

# Severity bars. The talk-over ceiling is the SAME acceptable prompt-yield
# bar `investigate label --expect yield` auto-pins (see
# investigate.YIELD_TALK_OVER_CEILING_SEC); dead air at/over 5 s is critical,
# a shorter response gap (the scanner's 2.0 s minimum applies) is a latency
# spike warning.
# 1.0 -> 0.815 in 1.20.0, tracking its twin in investigate, because the overlap
# it grades now reads the trimmed track and lost the tail pad it used to count.
# See investigate.YIELD_TALK_OVER_CEILING_SEC for the calibration. Dead air is a
# SILENCE duration, not an active one, so 5.0 is untouched.
DEAD_AIR_CRITICAL_SEC = 5.0

# The measured-energy margin (dB below the speech-activity threshold) at which
# a mono silence finding's confidence saturates at 1.00. The confidence is
# derived from a measurement, and the derivation is printed with the number.
_MONO_CONF_FULL_MARGIN_DB = 20.0

# The one-line functional scope for a mono recording, stated once per run:
# what the single-channel evidence supports, and where attribution comes from.
MONO_SCOPE_NOTE = (
    "Mono scope: one mixed channel measures silence timing (dead air, "
    "latency gaps); talk-over and barge-in attribution comes from a "
    "two-channel recording (caller and agent on separate channels)."
)

# The optional separation check is a preflight, not a talk-over score.
MONO_DIARIZE_HINT = (
    "To check if the voices can be separated, add --trust-only --diarize.\n"
    "  This does not score talk-over. Setup requires a Hugging Face token and\n"
    "  pip install 'hotato[diarize]'. See https://github.com/attenlabs/hotato/blob/main/docs/DIARIZE.md"
)

# incident kind key (the cost-config key + JSON `kind_key`) -> display label
_KIND_LABELS = {
    "barge-in": "BARGE-IN",
    "talk-over": "TALK-OVER",
    "dead-air": "DEAD AIR",
    "latency-spike": "LATENCY SPIKE",
    "echo-suspected": "ECHO SUSPECTED",
}
COST_KIND_KEYS = tuple(_KIND_LABELS)


# Samples decoded per read while hashing / walking the mono file.
_CHUNK_BYTES = 1 << 20


# --- the content-derived id --------------------------------------------------

# The gap behind every plain ``apx-`` name. Another gap gets another name.
_PLAIN_ID_GAP_SEC = 2.0


def autopsy_id(path: str, caller_channel: int = 0,
               min_gap_sec: float = _PLAIN_ID_GAP_SEC) -> str:
    """``apx-`` + the first 12 hex chars of sha256(input file bytes): the same
    recording hashes to the same id on any machine, so an incident ref
    (``<id>#<rank>``) and the report path are stable across runs. The default
    mapping (caller on channel 0) hashes the bytes alone, so existing ids are
    unchanged; a recording read with the caller on another channel is a
    different measurement and gets its own id. A different gap threshold
    also gets its own id: adding a gap can renumber every later pin."""
    h = hashlib.sha256()
    with _open_regular(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_BYTES), b""):
            h.update(chunk)
    if caller_channel != 0:
        h.update(f"\0caller-channel={caller_channel}".encode("ascii"))
    if min_gap_sec != _PLAIN_ID_GAP_SEC:
        h.update(f"\0min-gap={float(min_gap_sec)}".encode("ascii"))
    return "apx-" + h.hexdigest()[:12]


# --- input resolve: WAV native, mp3/m4a through ffmpeg -----------------------

def _require_regular_file(path: str) -> None:
    """Refuse a missing path or a non-regular one (FIFO, device, directory)
    with one line, before anything opens it."""
    if os.path.exists(path) and not os.path.isfile(path):
        raise ValueError(
            f"{path!r} is not a regular file (found a named pipe/FIFO, "
            "directory or other special file); hotato can only read a plain "
            "audio file. Write the recording to a real file first, then pass "
            "that path.")
    if not os.path.isfile(path):
        raise ValueError(
            f"{path!r}: no such file. No recording yet? The call "
            "bundled in this install runs with:  hotato check --demo")


def _resolve_input(path: str, workdir: str) -> str:
    """Return a local WAV path for ``path``: the file itself for a WAV (or any
    unknown extension, which the WAV reader will refuse with its own honest
    reason), or an ffmpeg conversion into ``workdir`` for mp3/m4a. A missing
    ffmpeg is a clean, one-line actionable refusal, never a traceback."""
    _require_regular_file(path)
    from . import audioin as _audioin

    with open(path, "rb") as fh:  # open-ok: isfile checked above, never a FIFO
        head = fh.read(16)
    kind = _audioin.sniff_kind(head, os.path.splitext(path)[1].lower())
    if kind is None:
        return path
    return _audioin.ffmpeg_to_wav(path, kind, workdir, "autopsy-input.wav")


def _probe_channels(path: str) -> int:
    """Channel count of ``path``, with the same honest refusal shape the
    scanner uses for an unreadable input (a text file, a truncated header, a
    non-audio blob all land here with the reason; exit 2 at the CLI)."""
    _require_regular_file(path)
    try:
        with _wav_read(path) as wf:
            return wf.getnchannels()
    except (wave.Error, EOFError, struct.error, OSError, RuntimeError) as exc:
        raise ValueError(
            f"{path!r} is not a readable PCM WAV ({str(exc) or 'the file is empty or too short to be a WAV'}). "
            "Export a PCM WAV, e.g. ffmpeg -i input -acodec pcm_s16le output.wav"
        ) from exc


# --- mono: best-effort silence-timing findings -------------------------------

def _mono_frame_rms(
    path: str, frame_ms: float, hop_ms: float,
) -> Tuple[List[float], float, int, float]:
    """One windowed pass over a one-channel WAV: the per-frame RMS track,
    mirroring ``scan.windowed_frame_rms``'s framing math and its corrupt-file
    guards, minus the two-channel requirement (this IS the mono path).
    Returns ``(rms, hop_sec, sample_rate, duration_sec)``."""
    from . import scan as _scan

    _require_regular_file(path)
    try:
        wf = _wav_read(path)
    except (wave.Error, EOFError, struct.error, RuntimeError) as exc:
        raise ValueError(
            f"{path!r} is not a readable PCM WAV ({str(exc) or 'the file is empty or too short to be a WAV'}). "
            "Export a PCM WAV, e.g. ffmpeg -i input -acodec pcm_s16le output.wav"
        ) from exc
    with wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        declared_frames = wf.getnframes()
        if sample_rate <= 0:
            raise ValueError(
                f"{path!r} declares an invalid sample rate ({sample_rate} Hz); "
                "the file is corrupt or was mis-exported. Re-export a PCM WAV."
            )
        frame_len = max(1, int(round(sample_rate * frame_ms / 1000.0)))
        hop = max(1, int(round(sample_rate * hop_ms / 1000.0)))
        hop_sec = hop / sample_rate

        buf: List[float] = []
        buf_offset = 0
        next_start = 0
        rms: List[float] = []

        while True:
            try:
                raw = wf.readframes(_scan._CHUNK_FRAMES)
            except (wave.Error, EOFError, struct.error, RuntimeError) as exc:
                raise ValueError(
                    f"{path!r} is not a readable PCM WAV "
                    f"({str(exc) or 'the file is empty or too short to be a WAV'}). Export a PCM WAV."
                ) from exc
            if not raw:
                break
            frame_bytes = sampwidth * n_channels
            whole = len(raw) - (len(raw) % frame_bytes)
            if whole == 0:
                break
            samples = _scan._decode(raw[:whole], sampwidth)
            buf.extend(samples[0::n_channels])
            end = buf_offset + len(buf)
            while next_start + frame_len <= end:
                s = next_start - buf_offset
                rms.append(_scan._rms(buf[s:s + frame_len]))
                next_start += hop
            drop = next_start - buf_offset
            if drop > 0:
                buf = buf[drop:]
                buf_offset = next_start

        n_total = buf_offset + len(buf)
        if n_total == 0 and not rms:
            raise ValueError(
                f"{path!r} contains no audio samples (empty or header-only WAV)."
            )
        if declared_frames and n_total < declared_frames:
            raise ValueError(
                f"{path!r} is truncated or corrupt: its header declares "
                f"{declared_frames} frames but only {n_total} are present. "
                "Re-export the full recording."
            )
        while next_start < n_total:
            s = next_start - buf_offset
            rms.append(_scan._rms(buf[s:s + frame_len]))
            next_start += hop
        return rms, hop_sec, sample_rate, n_total / sample_rate


def _mono_findings(
    rms: List[float], hop: float, cfg: ScoreConfig, min_gap_sec: float,
) -> List[dict]:
    """Silence-timing findings from ONE mixed channel: every gap of
    ``min_gap_sec`` or more between sustained activity runs (plus a trailing
    all-quiet span at the end of the recording), each carrying a confidence
    DERIVED FROM A MEASUREMENT: how far the gap's mean energy sits below the
    speech-activity threshold the VAD measured for this recording
    (saturating at a 20 dB margin). No attribution is claimed anywhere:
    a mono gap says everything stopped, not who stopped."""
    from . import scan as _scan

    vad = energy_vad(rms, hop, cfg.caller_vad)
    active = vad.active
    n = len(active)
    min_run = max(1, int(round(cfg.onset_min_run_sec / hop)))
    runs = _scan._runs(active, min_run)
    db = to_dbfs(rms)

    def _confidence(f0: int, f1: int) -> Tuple[float, float]:
        seg = db[f0:f1]
        mean_db = sum(seg) / len(seg) if seg else vad.threshold_db
        margin = vad.threshold_db - mean_db
        conf = max(0.0, min(1.0, margin / _MONO_CONF_FULL_MARGIN_DB))
        return round(conf, 2), round(margin, 1)

    gaps: List[Tuple[int, int, bool]] = []  # (start_frame, end_frame, trailing)
    for (s0, e0), (s1, _e1) in zip(runs, runs[1:]):
        gaps.append((e0, s1, False))
    if runs and n - runs[-1][1] > 0:
        gaps.append((runs[-1][1], n, True))

    findings = []
    for f0, f1, trailing in gaps:
        gap_sec = (f1 - f0) * hop
        if gap_sec < min_gap_sec:
            continue
        conf, margin_db = _confidence(f0, f1)
        t0 = round(f0 * hop, 3)
        if trailing:
            plain = (f"all activity stopped {gap_sec:.2f} s before the end "
                     "of the recording")
        else:
            plain = (f"all activity stopped for {gap_sec:.2f} s before "
                     "speech-band energy resumed")
        kind_key = ("dead-air" if gap_sec >= DEAD_AIR_CRITICAL_SEC
                    else "latency-spike")
        findings.append({
            "t_sec": t0,
            "kind_key": kind_key,
            "severity": ("CRITICAL" if gap_sec >= DEAD_AIR_CRITICAL_SEC
                         else "WARNING"),
            "measurements": {"silence_sec": round(gap_sec, 3),
                             "trailing": trailing},
            "detail": (f"silence={gap_sec:.2f}s  from t={t0:.2f}s to "
                       f"t={round(f1 * hop, 3):.2f}s"),
            "plain_english": plain,
            "confidence": conf,
            "confidence_basis": (
                f"measured: the gap's mean energy sits {margin_db:.1f} dB "
                "below the speech-activity threshold; a 20 dB margin or more "
                "scores 1.00"
            ),
            "_salience": gap_sec,
        })
    findings.sort(key=lambda f: (-f["_salience"], f["t_sec"]))
    for f in findings:
        del f["_salience"]
    return findings


# --- stereo: the existing deterministic scan path, relabeled -----------------

# The overlap kinds an echo run can produce. When the echo detector flags the
# caller run an overlap sits in, the "caller" is the agent's own leaked audio,
# so the overlap is not a person talked over and is never scored as one.
_ECHO_DOWNGRADABLE = ("overlap_while_agent_talking", "agent_start_during_caller")
_ECHO_SLACK_SEC = 0.05  # one frame either side of the echo run


def echo_covered(candidates: List[dict]) -> dict:
    """``{candidate index: echo lag sec}`` for every overlap candidate whose
    onset falls inside a caller run the echo detector flagged
    (``echo_correlated_activity``). The caller channel there may
    carry the agent's own audio, so the overlap is listed as a suspected echo,
    not as a barge-in or a talk-over. Indexes, not a filtered list, so every surface keeps the
    scanner's ranks."""
    runs = []
    for c in candidates:
        if c.get("kind") == "echo_correlated_activity":
            d = c.get("durations") or {}
            t0 = float(c["t_sec"])
            runs.append((t0, t0 + float(d.get("activity_sec") or 0.0),
                         d.get("lag_sec")))
    out = {}
    if not runs:
        return out
    for i, c in enumerate(candidates):
        if c.get("kind") not in _ECHO_DOWNGRADABLE:
            continue
        t = float(c["t_sec"])
        for a, b, lag in runs:
            if a - _ECHO_SLACK_SEC <= t <= b + _ECHO_SLACK_SEC:
                out[i] = lag
                break
    return out


def _echo_downgraded_incident(c: dict, echo_lag_sec) -> dict:
    """An overlap inside an echo-flagged caller run, reported as a suspicion,
    never as a fact: an ECHO SUSPECTED warning. Two people who speak in the same
    rhythm can look like an echo, so the sentence asks the reader to listen.
    The measured overlap rides along, and ``downgraded_from`` names what the
    timing walk alone would have called it, so nothing is hidden."""
    from . import scan as _scan

    d = c.get("durations") or {}
    overlap = float(d.get("overlap_sec") or 0.0)
    was_key = ("barge-in" if c["kind"] == "overlap_while_agent_talking"
               else "talk-over")
    measurements = {"overlap_sec": overlap, "activity_sec": overlap}
    if echo_lag_sec is not None:
        measurements["lag_sec"] = echo_lag_sec
    return {
        "t_sec": c["t_sec"],
        "kind_key": "echo-suspected",
        "severity": "WARNING",
        "measurements": measurements,
        "detail": (f"overlap={overlap:.2f}s  on a caller-channel run the echo "
                   "check flags as possibly the agent's own audio; not scored as "
                   f"{_KIND_LABELS[was_key]}"),
        "plain_english": (
            "the caller channel rises and falls with the agent's own audio here, "
            f"so this {overlap:.2f} s overlap may be the agent hearing itself. "
            "Timing alone cannot tell that from a caller it talked over: listen "
            f"to this moment. If you hear the caller, it is a real {was_key}"),
        "scan_kind": "echo_correlated_activity",
        "downgraded_from": {
            "kind_key": was_key,
            "scan_kind": c["kind"],
            "detail": _scan.candidate_detail(c),
        },
        "agent_reaction": c.get("agent_reaction"),
    }


def incidents_from_candidates(candidates: List[dict]) -> List[dict]:
    """Every scan candidate as an incident, in the scanner's order, with any
    overlap the echo check covers downgraded to an echo finding."""
    cov = echo_covered(candidates)
    return [_echo_downgraded_incident(c, cov[i]) if i in cov
            else _incident_from_candidate(c)
            for i, c in enumerate(candidates)]


def _incident_from_candidate(c: dict) -> dict:
    """Map one scan candidate to an autopsy incident: severity + display kind
    from the measured numbers, with the scanner's own detail and plain-English
    sentence riding along unchanged (a slow reply's sentence says so). One
    candidate alone cannot see the echo check; :func:`incidents_from_candidates`
    applies it."""
    from . import scan as _scan

    kind = c["kind"]
    d = c.get("durations") or {}
    r = c.get("agent_reaction") or {}
    plain = None
    if kind == "overlap_while_agent_talking":
        overlap = float(d.get("overlap_sec") or 0.0)
        # BOTH, not either. `or` made magnitude optional: any overlap of any
        # size was CRITICAL whenever the agent's run happened not to end
        # inside the search window, so a 30 ms backchannel -- a listener
        # saying "mhm", which the agent is CORRECT to talk through -- was
        # rated the same as a caller talked over for four seconds. Measured
        # against the 12 scripted clips in hotato-recordings, that single
        # `or` was the whole of the backchannel inversion.
        critical = (overlap > TALK_OVER_CRITICAL_SEC
                    and not r.get("went_silent_within_search")
                    and r.get("paused_and_went_on_sec") is None)
        kind_key = "barge-in"
    elif kind == "agent_start_during_caller":
        overlap = float(d.get("overlap_sec") or 0.0)
        critical = overlap > TALK_OVER_CRITICAL_SEC
        kind_key = "talk-over"
    elif kind == "long_response_gap":
        gap = float(d.get("gap_sec") or 0.0)
        critical = gap >= DEAD_AIR_CRITICAL_SEC
        kind_key = "dead-air" if critical else "latency-spike"
        # The wait ends at the agent's reply, the caller's next turn or the
        # end of the recording, and the scanner records which. Only a reply
        # is a slow reply.
        replied = (r.get("wait_ended_by", "agent") == "agent"
                   and not _scan.no_reply_seen(c))
        if not critical and not replied:
            # No reply to time: say that first, then how the wait ended.
            ended = ("the caller spoke again before the agent replied"
                     if r.get("wait_ended_by") == "caller"
                     and not _scan.no_reply_seen(c)
                     else _scan.NO_REPLY_END)
            plain = (f"the caller finished and no reply was detected for "
                     f"{gap:.2f} s, under the "
                     f"{DEAD_AIR_CRITICAL_SEC:.1f} s dead-air bar; {ended}")
        elif not critical:
            # A gap under the dead-air bar is a slow reply: say so, so the
            # label (LATENCY SPIKE) and the sentence under it agree.
            plain = (f"the caller finished and the agent took {gap:.2f} s to "
                     f"respond: a slow reply, under the "
                     f"{DEAD_AIR_CRITICAL_SEC:.1f} s dead-air bar")
    elif kind == "agent_stop_no_caller":
        # An unbounded tail -- silence that runs to the end of the recording
        # with nothing after it on either track -- is not critical on
        # duration alone, because its duration is a property of when someone
        # stopped recording rather than of what the caller endured.
        critical = (float(d.get("trailing_silence_sec") or 0.0) >= DEAD_AIR_CRITICAL_SEC
                    and d.get("silence_bounded", True))
        kind_key = "dead-air"
    else:  # echo_correlated_activity: a caveat, never critical
        critical = False
        kind_key = "echo-suspected"
    if c.get("reason"):  # what the caller's words showed (hotato check --words)
        plain = _words.PLAIN[c["reason"]]
    return {
        "t_sec": c["t_sec"],
        "kind_key": kind_key,
        "severity": "CRITICAL" if critical else "WARNING",
        "measurements": d,
        "detail": _scan.candidate_detail(c),
        "plain_english": plain or _scan.candidate_plain_english(c),
        "scan_kind": kind,
        # What the agent did after the moment (did it go quiet within the
        # search window, and when): the scorecard's "agent stopped" count
        # and the barge-in title read it from the incident.
        "agent_reaction": c.get("agent_reaction"),
        **{key: c[key] for key in ("reason", "words", "words_would_clear", "agent_paused")
           if key in c},
    }


# --- cost config: the operator's own figures, never a default ----------------

def load_cost_config(path: str) -> dict:
    """Read and validate a cost config: ``{"currency": "USD", "per_incident":
    {kind-key: number}}``. Every figure is the operator's own; hotato ships no
    default dollar amount, so with no config no cost renders anywhere."""
    try:
        with _open_regular(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"--cost-config {path!r} is not readable JSON ({exc})."
        ) from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("per_incident"), dict):
        raise ValueError(
            f"--cost-config {path!r} must be a JSON object with a "
            "'per_incident' mapping, e.g. "
            '{"currency": "USD", "per_incident": {"dead-air": 3.0}}'
        )
    currency = obj.get("currency", "USD")
    if not isinstance(currency, str) or not currency:
        raise ValueError(f"--cost-config {path!r}: 'currency' must be a string.")
    per = {}
    for k, v in obj["per_incident"].items():
        if k not in COST_KIND_KEYS:
            raise ValueError(
                f"--cost-config {path!r}: unknown incident kind {k!r}; "
                f"the keys are {', '.join(COST_KIND_KEYS)}."
            )
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError(
                f"--cost-config {path!r}: per_incident[{k!r}] must be a "
                f"non-negative number, got {v!r}."
            )
        per[k] = float(v)
    return {"currency": currency, "per_incident": per, "source": os.path.basename(path)}


def share_cost_config(config: Optional[dict]) -> Optional[dict]:
    """Keep prices without copying configuration names or free text."""
    import re

    if not config:
        return None
    if not re.fullmatch("[A-Z]{3}", config["currency"]):
        raise ValueError("shareable reports need a three-letter currency code")
    return dict(config, source="cost config")


def _money(amount: float, currency: str) -> str:
    return (f"${amount:.2f}" if currency == "USD"
            else f"{amount:.2f} {currency}")


def _apply_costs(incidents: List[dict], cost_config: Optional[dict]) -> Optional[dict]:
    """Attach ``est_cost`` to each incident whose kind the operator priced, and
    return the summary total. With no config: attach nothing, return None --
    no dollar figure exists anywhere on any surface."""
    if not cost_config:
        return None
    currency = cost_config["currency"]
    per = cost_config["per_incident"]
    total = 0.0
    priced = 0
    for inc in incidents:
        amount = per.get(inc["kind_key"])
        if amount is None:
            continue
        inc["est_cost"] = {"amount": round(amount, 2), "currency": currency}
        total += amount
        priced += 1
    return {
        "total": round(total, 2),
        "currency": currency,
        "priced_incidents": priced,
        "source": cost_config["source"],
    }


# --- the run -----------------------------------------------------------------

def run_autopsy(
    path: str,
    *,
    cost_config: Optional[dict] = None,
    min_gap_sec: float = 2.0,
    trace: Optional[dict] = None,
    embed_audio: bool = False,
    hide_source: bool = False,
    stack: Optional[str] = None,
    caller_channel: int = 0,
    agent_channel: Optional[int] = None,
    channel_explicit: bool = False,
    channel_note: Optional[str] = None,
    platforms: Optional[List[str]] = None,
    live: Optional[dict] = None,
    fix_notes: Optional[List[str]] = None,
    require_verdict: bool = False,
    words: Optional[dict] = None,
    channel_source: Optional[str] = None,
    channel_known: bool = False,
) -> Tuple[dict, str]:
    """Analyze one recording end to end and return ``(result, report_html)``.

    Stereo runs the existing deterministic scanner unchanged; mono runs the
    best-effort silence-timing pass; an unreadable input raises ``ValueError``
    with the reason (exit 2 at the CLI). The caller writes the HTML to
    ``result["report_path"]``.

    ``trace`` is an optional already-validated voice trace
    (:func:`hotato.autopsy_trace.load_trace`): it adds the additive ``trace``
    block, a per-incident ``trace_evidence`` string where spans fall near the
    incident, and a trace row in the report. Without it the output is
    unchanged.

    ``embed_audio`` (default False) puts one short clip per problem into the
    report (capped at 2 MB in all), which makes the file contain audio: only
    the local listening view and ``--include-audio`` turn it on; ``stack`` names the voice platform so the suggested
    setting is that platform's own.

    ``platforms`` (vapi, retell, livekit, pipecat) adds a ``fix`` list to
    every incident: one "change this" entry per platform from
    :mod:`hotato.fixline`; ``live`` is the agent's live config read with
    ``check --from``, so an entry says from what value to what value.

    ``words`` is a transcript with times (:func:`hotato.words.load_words`): it
    changes which moments count, see :mod:`hotato.words`. Without it the output
    is unchanged. With ``hide_source`` no word of it is in the result."""
    from . import autopsy_view as _view
    from . import scan as _scan
    from . import trust as _trust

    _require_regular_file(path)
    if agent_channel is None:
        agent_channel = 0 if caller_channel == 1 else 1
    if caller_channel == agent_channel:
        raise ValueError(
            f"--caller-channel and --agent-channel must be different (both "
            f"are {caller_channel}); the caller and the agent are on "
            "separate channels.")
    apx = autopsy_id(path, caller_channel, min_gap_sec)
    cfg = ScoreConfig()
    workdir = tempfile.mkdtemp(prefix="hotato-autopsy-")
    try:
        wav_path = _resolve_input(path, workdir)
        channels = _probe_channels(wav_path)

        if channels >= 2:
            mode = "stereo"
            input_warnings: List[str] = []
            # The SAME input-health gate `hotato trust` and `hotato
            # investigate` apply, on the SAME decoded audio, BEFORE any
            # attribution is measured. Two channels are not two parties: in a
            # mono recording duplicated into two channels every caller frame
            # is also an agent frame, so the scanner reports guaranteed
            # talk-over and barge-in that are artifacts of the export, not
            # measurements of the call. Refusing here is what stops one binary
            # giving two answers about one file -- and, because no envelope is
            # written, it is also what stops `hotato pin` minting a contract
            # from a recording that cannot carry one.
            # One streaming decode serves all three readers: the health
            # gate's frame pass is handed to the scan and reused below, so
            # a long call is decoded once, not three times.
            shared: dict = {}
            trust_rep = _trust.trust_report(
                wav_path, cfg=cfg, caller_channel=caller_channel,
                agent_channel=agent_channel, frames_out=shared,
                mode=_trust.VERDICT_MODE_CONTRACT,
                # Naming the caller's channel answers the "are they swapped?" question.
                channel_map_confirmed=channel_explicit)
            if not trust_rep.get("scorable"):
                refusal = ValueError(_trust.not_scorable_message(path, trust_rep))
                refusal.reason = trust_rep.get("not_scorable_reason")
                raise refusal
            input_warnings = _trust.input_warnings(trust_rep)
            # Exploration can still show candidate incidents. A severity gate
            # requires the same leakage decision as an explicit yield/hold gate,
            # not the broader echo warning or a possible channel swap.
            if require_verdict and trust_rep.get("crosstalk_verdict_refused"):
                raise ValueError(_trust.CROSSTALK_VERDICT_REASON)
            frames = shared.get("frames") or _scan.windowed_frame_rms(
                wav_path, caller_channel, agent_channel, cfg.frame_ms,
                cfg.hop_ms)
            pitched = _scan.pitch_reader(wav_path, caller_channel, frames[2], frames[3])
            scan_result = _scan.scan_recording(
                wav_path, cfg=cfg, min_gap_sec=min_gap_sec,
                caller_channel=caller_channel, agent_channel=agent_channel,
                frames=frames, health=trust_rep, pitched=pitched)
            duration = scan_result["duration_sec"]
            rms_c, rms_a, _hop, _sr, _dur = frames
            own = _scan.voice_tracks(rms_c, rms_a, _hop, cfg, _scan.ScanConfig(), pitched)
            if words is not None:
                _words.apply(scan_result, words, own, _hop, keep_text=not hide_source,
                             pitched=pitched)
            incidents = incidents_from_candidates(scan_result["candidates"])
            tracks = [("caller", rms_c), ("agent", rms_a)]
            scope_note = (scan_result["note"] if trust_rep.get("verdict_eligible", True)
                          else "Advisory timing only; the channel verdict was refused.")
            # A saved test would measure the leak too, however loud it is: no
            # row of this call is pinnable. (A fault without a level is not a
            # measured leak; the verdict refusal below covers it.)
            leaked = any(f["code"] == "crosstalk" and f["level_db"] is not None
                         for f in scan_result["signal_check"]["faults"])
            noisy = _noise_counted(scan_result)
            # Each party's own speech: the other's voice on this channel is not
            # this party talking.
            speech = {role: [] if role in own.buried else _view.speech_spans(
                          own.caller.active if role == "caller" and own.noisy
                          else energy_vad(own.rms[role], _hop, vad).active, _hop)
                      for role, vad in (("caller", cfg.caller_vad),
                                        ("agent", cfg.agent_vad))}
            # Reply times read the scanner's own tracks (its adaptive gate)
            # and its trimmed run ends, so a reply time and a listed
            # long_response_gap over the same silence are one number.
            turns = _view.scan_turn_data(rms_c, rms_a, _hop, cfg, pitched)
            mapping = _channels.mapping_block(
                caller_channel, agent_channel, channel_explicit,
                scan_result["channel_mapping"]["swap_check"],
                channel_note, channel_source, known=channel_known,
                talks_most=(tuple(trust_rep["channels"][role]["active_sec"]
                                  for role in ("caller", "agent"))
                            if trust_rep.get("channel_mapping_caveat") else None))
            # Every stereo finding uses both tracks. Unlike pin eligibility,
            # advice depends only on sound counted in this scan, not noise
            # a later replay might count. Keep an existing swap reason first.
            if incidents and any(f.get("noise_counted") is True and f["code"] != "noise_left_out"
                                 for f in scan_result["signal_check"]["faults"]):
                mapping.setdefault("advice_withheld", _channels.NOISE_NOTICE)
        else:
            mode = "mono"
            input_warnings = []
            rms, hop, _sr, duration = _mono_frame_rms(
                wav_path, cfg.frame_ms, cfg.hop_ms)
            duration = round(duration, 3)
            incidents = _mono_findings(rms, hop, cfg, min_gap_sec)
            tracks = [("audio", rms)]
            scope_note = MONO_SCOPE_NOTE
            turns = None
            speech = None
            mapping = _channels.mapping_block(None, None, False)

        withheld = mapping.get("advice_withheld")
        assumption = _channels.assumption(withheld)
        for rank, inc in enumerate(incidents, 1):
            inc["rank"] = rank
            inc["id"] = f"{apx}#{rank}"
            inc["kind"] = ("SILENCE" if mode == "mono" and inc["kind_key"] == "latency-spike"
                           else _KIND_LABELS[inc["kind_key"]])
            # The failure-pattern entry for dead air is named for the silence
            # after the CALLER stopped. One mixed channel cannot say who
            # stopped, so a mono finding carries no pattern name.
            atlas = (None if mode == "mono"
                     else atlas_for_kind(inc["kind_key"]))
            if atlas:
                inc["atlas"] = atlas
            if assumption:
                inc["plain_english"] = assumption + inc["plain_english"]
        if platforms:
            from . import fixline as _fixline

            _fixline.attach(incidents, [] if withheld else list(platforms), live)
        # The presentation layer over the incidents above: merged problems,
        # the scorecard, and one clip per problem (read while the decoded
        # WAV still exists). Detection is untouched.
        problems = _view.merge_problems(
            incidents, (turns or {}).get("caller_turns"))
        scorecard = _view.build_scorecard(problems, turns, mode, min_gap_sec)
        clips, left_out = {}, 0
        if embed_audio and problems:
            import base64

            plan, left_out = _view.plan_clips(problems, duration, channels
                                              if mode == "stereo" else 1)
            for c in plan:
                wav_bytes, _nch = _view.extract_clip(
                    wav_path, c["start"], c["end"],
                    channels=(caller_channel, agent_channel))
                clips[c["number"]] = base64.b64encode(wav_bytes).decode("ascii")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    cost_summary = _apply_costs(incidents, cost_config)

    from . import incident_actions as _rule

    for inc in incidents:
        if mode == "stereo" and not trust_rep.get("verdict_eligible", True):
            _trust.mark_verdict_refused(inc, trust_rep)
        if mode == "stereo" and leaked:
            inc["verdict_eligible"] = False
            inc["crosstalk_verdict_refused"] = True
        elif mode == "stereo" and noisy and trust_rep.get("verdict_eligible", True):
            inc["verdict_eligible"] = False
            inc["noise_verdict_refused"] = True
        inc["eligible_actions"] = _rule.eligible_actions_json(_rule.normalize(
            inc, two_channel=bool(mode == "stereo" and inc.get("two_channel", True) and inc.get("scan_kind"))))

    n_crit = sum(1 for i in incidents if i["severity"] == "CRITICAL")
    n_warn = len(incidents) - n_crit
    report_path = os.path.join(OUT_DIR, f"autopsy-{apx}.html")

    result = {
        "tool": "hotato",
        "kind": "autopsy",
        "schema_version": "1",
        "id": apx,
        "source": apx if hide_source else os.path.basename(path),
        # For local use only. Persisted separately so pin can re-check the bytes.
        "source_path": os.path.abspath(path),
        "duration_sec": duration,
        "channels": channels,
        "channel_mapping": mapping,
        "mode": mode,
        "note": scope_note,
        "total_incidents": len(incidents),
        "summary": {"critical": n_crit, "warning": n_warn},
        "incidents": incidents,
        "problems": [{
            "number": p["number"], "family": p["family"],
            "severity": p["severity"], "t_sec": p["t_sec"],
            "end_sec": p["end_sec"], "size_sec": p["size_sec"],
            "count": p["count"], "kinds": p["kinds"],
            "incident_ids": p["incident_ids"],
        } for p in problems],
        "scorecard": scorecard,
        "cost": cost_summary,
        "report_path": report_path,
        "envelope_path": os.path.join(OUT_DIR, f"autopsy-{apx}.json"),
    }
    if min_gap_sec != _PLAIN_ID_GAP_SEC:
        result["min_gap_sec"] = min_gap_sec
    if mode == "stereo":
        result["signal_check"] = scan_result["signal_check"]
        result["short_overlaps"] = scan_result["short_overlaps"]
        result["short_stops"] = scan_result["short_stops"]
        result["pause_starts"] = scan_result["pause_starts"]
        if "keypad_tones" in scan_result:
            result["keypad_tones"] = scan_result["keypad_tones"]
        if words is not None:
            result["words"] = scan_result["words"]
    elif words is not None:
        result["words"] = {"source": words["source"], "used": False, "confirmed": False,
                           "moments": [], "removed": [],
                           "reason": "the recording has one mixed channel, so the caller's "
                                     "sound cannot be told from the agent's"}
    if input_warnings:
        result["input_warnings"] = input_warnings
    if platforms:
        result["fix_context"] = {
            "platforms": list(platforms),
            "live": {p: {"target": r.get("target"), "source": r.get("source")}
                     for p, r in (live or {}).items()},
            "notes": [] if withheld else list(fix_notes or []),
        }
    if trace is not None:
        from . import autopsy_trace as _at

        _at.attach_evidence(incidents, trace)
        result["trace"] = _at.trace_block(trace)
    html_str = build_report_html(
        result, tracks, trace=trace, problems=problems, scorecard=scorecard,
        clips=clips, left_out=left_out, stack=stack, speech=speech)
    return result, html_str


def envelope_dict(result: dict) -> dict:
    """The persisted autopsy envelope (``hotato-output/autopsy-<id>.json``):
    the measured result minus the cost-rendering layer. est. cost figures
    exist only on surfaces rendered under ``--cost-config``; the stored
    envelope is the measured facts -- incidents with onset /
    kind / scan_kind -- so its bytes are the same whatever flags rendered
    the run: content-addressed and deterministic, the offline store a later
    ``hotato pin <id>`` resolves without re-running the analysis."""
    env = {k: v for k, v in _words.without_text(result).items()
           if k not in ("cost", "fix_context", "source", "source_path", "report_path", "envelope_path")}
    if "trace" in env:
        env["trace"] = {"span_count": result["trace"]["span_count"]}
    env["incidents"] = [
        {k: v for k, v in inc.items()
         if k not in ("est_cost", "fix", "eligible_actions", "trace_evidence")}
        for inc in env["incidents"]
    ]
    return env


def persist_envelope(result: dict, write_json) -> None:
    path = result["envelope_path"]
    local = os.path.join(os.path.dirname(path), "local")
    os.makedirs(local, mode=0o700, exist_ok=True)
    write_json(os.path.join(local, os.path.basename(path)), {"source_path": result["source_path"]})
    write_json(path, envelope_dict(result))


def local_source(doc: dict, env_path: str) -> Optional[str]:
    """Read a legacy inline locator or the adjacent local-only pin sidecar."""
    import json

    if doc.get("source_path"):
        return doc["source_path"]
    path = os.path.join(os.path.dirname(env_path), "local", os.path.basename(env_path))
    try:
        with _open_regular(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(data, dict) and isinstance(data.get("source_path"), str):
        return data["source_path"]
    return None


# --- CLI text ----------------------------------------------------------------

# What a text report calls each incident kind (the JSON `kind` stays the
# machine label above). One meaning per word: a barge-in is the agent NOT
# stopping when the caller cut in; a talk-over is the agent starting before
# the caller had finished.
_PLAIN_KIND = {
    "barge-in": "Did not stop when interrupted (barge-in)",
    "talk-over": "Started before the caller finished (talk-over)",
}


def display_kind(inc: dict) -> str:
    from . import scan as _scan

    if inc.get("reason") == _words.STOPPED_FOR_AGREEMENT:
        return "Stopped for an agreement (barge-in)"
    if inc.get("kind_key") == "barge-in" and (inc.get("agent_reaction") or {}).get("went_silent_within_search"):
        return "Stopped after the caller cut in (barge-in)"
    if _scan.stopped_at_own_pause(inc):
        return "Stopped after the caller cut in (talk-over)"
    return _PLAIN_KIND.get(inc.get("kind_key")) or inc["kind"]


def signal_lines(result: dict) -> List[str]:
    """The recording's own lines: what was not judged or was corrected, and the
    listening notes not counted (:func:`hotato.scan.signal_lines`)."""
    from . import scan as _scan

    return _scan.signal_lines(result) + _words.lines(result)


def render_text(result: dict, verbose: bool = False) -> str:
    lines = [
        f"hotato check: {result['source']}  "
        f"({result['duration_sec']:.1f}s, {result['channels']} channel"
        f"{'s' if result['channels'] != 1 else ''}, {result['mode']})",
    ]
    if result["mode"] == "mono":
        lines.append(f"  {MONO_SCOPE_NOTE}")
        lines.append(f"  {MONO_DIARIZE_HINT}")
    mapping = result.get("channel_mapping")
    if mapping and mapping["caller_channel"] is not None:
        if _channels.mapping_needs_line(mapping, verbose):
            lines.append(_channels.mapping_line(mapping))
        swap = mapping.get("swap_check") or {}
        if swap.get("suspected"):
            lines.append(f"  WARNING: {swap['reason']}")
    notice = _channels.local_advice(result)
    assumption = _channels.assumption(notice)
    if assumption:
        lines.append(f"  {notice}")
    for w in result.get("input_warnings") or []:
        lines.append(f"  WARNING: {w}")
    lines += [f"  {line}" for line in signal_lines(result)]
    for inc in result["incidents"]:
        lines.append(
            f"  {'[' + inc['severity'] + ']':<10} {assumption}{display_kind(inc)}  "
            f"t={inc['t_sec']:.2f}s  {inc['detail']}"
        )
        # The line above already carries the condition; say it once a finding.
        plain = inc["plain_english"]
        if assumption and plain.startswith(assumption):
            plain = plain[len(assumption):]
        lines.append(f"      {plain}")
        if _words.said(inc):
            lines.append(f"      {_words.said(inc)}")
        if _words.would_clear(inc):
            lines.append(f"      {_words.would_clear(inc)}")
        if inc.get("atlas"):
            lines.append(f"      atlas: {inc['atlas']['id']}  {inc['atlas']['url']}")
        if inc.get("trace_evidence"):
            lines.append(f"      trace: {inc['trace_evidence']}")
        if notice == _channels.NOISE_NOTICE:
            lines.append(f"      {notice}")
        elif not notice:
            lines.extend(f"      {fx['text']}" for fx in inc.get("fix") or [])
        if result["mode"] == "mono":
            lines.append(
                f"      confidence {inc['confidence']:.2f} "
                f"({inc['confidence_basis']})"
            )
        cost = inc.get("est_cost")
        if cost:
            lines.append(
                f"      est. cost: {_money(cost['amount'], cost['currency'])} "
                f"(your figure for {inc['kind_key']})"
            )
    s = result["summary"]
    total = result["total_incidents"]
    if total == 0 and result["mode"] == "mono":
        lines.append("  0 incidents: silence only was measured (one mixed "
                     "channel); no silence gap over 2.0s crossed the bar, and "
                     "overlaps were not measured")
    elif total == 0 and not is_judged(result):
        lines.append("  0 incidents found, but this call was not judged: do "
                     "not read it as clean")
    elif total == 0:
        lines.append("  0 incidents: no overlap onsets and no silence gaps "
                     "over 2.0s crossed the bar")
    else:
        lines.append(
            f"  {total} incident{'s' if total != 1 else ''}: "
            f"{s['critical']} critical, {s['warning']} warning"
        )
    cost = result.get("cost")
    if cost and cost["priced_incidents"]:
        lines.append(
            f"  est. cost total: {_money(cost['total'], cost['currency'])} "
            f"({cost['priced_incidents']} priced incident"
            f"{'s' if cost['priced_incidents'] != 1 else ''}; "
            f"your figures from {cost['source']})"
        )
    for note in (result.get("fix_context") or {}).get("notes") or []:
        lines.append(f"  fix: {note}")
    lines.append(f"  report: {result['report_path']}")
    if total:
        lines.append("  " + pin_line(result))
    return "\n".join(lines)


def pin_line(result: dict, brief: bool = False) -> str:
    """The ``pin:`` line: every row when all can be pinned, else only the
    rows that can (the one rule, :mod:`hotato.incident_actions`) and why the
    others cannot."""
    from . import incident_actions as _rule

    apx = result["id"]
    incs = result["incidents"]
    ok, no = [], []
    for inc in incs:
        i = _rule.normalize(
            inc, two_channel=bool(result.get("mode") == "stereo"
                                  and inc.get("two_channel", True) and inc.get("scan_kind")))
        ref = f"{apx}#{inc['rank']}"
        if _rule.eligible_actions(i):
            ok.append(f"{ref} ({inc['kind_key']})")
        else:
            no.append(f"#{inc['rank']} {_rule.not_pinnable_line(i)}")
    if not no and any(i.get("severity") == "CRITICAL" for i in incs):
        if brief:
            return f"pin: {apx}"
        if len(incs) == 1:
            return f"pin: {apx}  (incident {apx}#1)"
        return f"pin: {apx}  (incidents {apx}#1..#{len(incs)})"
    if not ok:
        return f"pin: {apx}  (nothing to pin; {'; '.join(no)})"
    return "pin: " + "; ".join([", ".join(ok), *no])


def render_brief(result: dict) -> str:
    """``check --brief``: one line per incident with the setting to change
    under it, then the report and the pin id. The channel mapping, the plain
    sentence and the counts stay in the default output; a mono call and a
    suspected channel swap still say so."""
    lines = []
    if result["mode"] == "mono":
        lines.append("mono: silence only. For talk-over, export caller and agent on separate channels.")
    swap = (result.get("channel_mapping") or {}).get("swap_check") or {}
    if swap.get("suspected"):
        lines.append(f"WARNING: {swap['reason']}")
    notice = _channels.local_advice(result)
    assumption = _channels.assumption(notice)
    if assumption:
        lines.append(notice)
    for w in result.get("input_warnings") or []:
        lines.append(f"WARNING: {w}")
    lines += signal_lines(result)
    for inc in result["incidents"]:
        short = display_kind(inc).split(" (", 1)[0]
        lines.append(f"[{inc['severity']}] {assumption}{short}  "
                     f"t={inc['t_sec']:.2f}s  {inc['detail'].split('  ', 1)[0]}")
        if _words.would_clear(inc):
            lines.append(f"  {_words.would_clear(inc)}")
        if notice:
            if not assumption:
                lines.append(f"  {notice}")
            continue
        only_if = None
        for fx in inc.get("fix") or []:
            text = fx["text"].split("; ", 1)[0]
            if fx.get("only_if"):
                only_if = fx["only_if"]
                text = text.replace(f" if {only_if}", "", 1)
            lines.append(f"  {text}")
        if only_if:
            lines.append(f"  only if {only_if}")
    if not result["incidents"]:
        lines.append("0 incidents" if is_judged(result) else
                     "0 incidents found, but this call was not judged")
    lines.append(f"report: {result['report_path']}")
    if result["incidents"]:
        lines.append(pin_line(result, brief=True))
    return "\n".join(lines)


def quick_start_text() -> str:
    """``hotato check`` with no recording: the usage line and the one command
    to try, on the bundled rendered example call."""
    return (
        "usage: hotato check RECORDING [--cost-config FILE] "
        "[--trace voice_trace.jsonl] [--format text|json]\n"
        "\n"
        "Drop one call recording in; get the incidents out: barge-in, "
        "talk-over,\n"
        "dead air, latency spikes, each with a timestamp and the measured "
        "magnitude,\n"
        "plus a self-contained HTML report. WAV reads natively; mp3/m4a "
        "convert\n"
        "through ffmpeg. Scoring runs offline; hotato connects only to services you configure.\n"
        "\n"
        "Quick start, no recording needed: hotato check --demo"
    )


# --- the self-contained HTML report ------------------------------------------
#
# Reading order, top to bottom: the verdict (one line naming the worst
# incident and the second it happened), the two-channel timeline with that
# moment shaded, the one next command, then one short card per incident. The
# recording facts, the method and the scope notes sit in a closed <details>
# at the foot: the same text as before, folded rather than shown first.

_WAVE_W = 624       # plot width, matching report._PW
_WAVE_GUT = 64      # left gutter: room for the "caller" / "agent" labels
_WAVE_H = 64        # per-track height
_WAVE_BUCKETS = 312

_EXTRA_CSS = """
.eyebrow{color:%(muted)s;font-size:13px;margin:0 0 10px;
 display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.eyebrow .logo{width:18px;height:18px;border-radius:6px;margin:0;
 box-shadow:0 0 0 3px %(ember_halo)s}
.eyebrow b{color:%(cream)s;font-weight:650}
.verdict{display:flex;align-items:flex-start;gap:12px;margin:0 0 6px}
.verdict .h1{font-size:24px;line-height:1.3}
.vsub{color:%(muted)s;font-size:14px;margin:0 0 16px}
.vsub b{color:%(cream)s;font-weight:600}
.sev{font-weight:800;font-size:12px;letter-spacing:0.05em;color:%(on_accent)s;
 border-radius:7px;padding:3px 10px;white-space:nowrap}
.verdict .sev{margin-top:6px}
.sev-critical{background:%(red)s}
.sev-warning{background:%(caller)s}
.sev-clear{background:%(green)s}
.tlcard{padding:14px 16px 10px}
.tlhead{display:flex;align-items:center;gap:14px;flex-wrap:wrap;
 font-size:13px;color:%(muted)s;margin-bottom:4px}
.tlhead .legend{margin-left:0}
.wavewrap{margin:4px 0 0}
.wavewrap svg{display:block;width:100%%;height:auto}
.next{display:flex;align-items:center;gap:12px;flex-wrap:wrap;
 background:%(card2)s;border:1px solid %(line)s;border-left:3px solid %(ember)s;
 border-radius:10px;padding:10px 14px;margin:0 0 22px;font-size:13.5px}
.next .nk{color:%(ember)s;font-weight:700}
.next code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
 font-size:14px;color:%(cream)s;word-break:break-all}
.next .nd{color:%(muted)s;font-size:12.5px;flex-basis:100%%}
.sechead{font-size:15px;font-weight:650;margin:4px 0 10px}
.icard{padding:14px 18px;margin-bottom:12px}
.ihead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:4px}
.ikind{font-size:15px;font-weight:650}
.iid{margin-left:auto;color:%(muted)s;font-size:12px;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.iplain{color:%(cream)s;font-size:14px;margin:4px 0 2px}
.iplain::first-letter{text-transform:uppercase}
.idetail{color:%(muted)s;font-size:12.5px;margin:4px 0 2px;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.iatlas{color:%(muted)s;font-size:12.5px;margin:4px 0 2px;word-break:break-all}
.iconf{color:%(muted)s;font-size:12.5px;margin:4px 0 2px}
.icost{color:%(cream)s;font-size:12.5px;margin:6px 0 2px;font-weight:600}
.scopenote{color:%(muted)s;font-size:12.5px;margin:6px 0 12px}
details.more{margin-top:22px;border-top:1px solid %(line)s;padding-top:14px}
details.more summary{cursor:pointer;color:%(muted)s;font-size:13px}
details.more .scopenote{margin:8px 0}
.facts{border-collapse:collapse;font-size:12.5px;margin:10px 0 4px}
.facts th,.facts td{text-align:left;padding:4px 16px 4px 0;
 border-bottom:1px solid %(line)s}
.facts th{color:%(muted)s;font-weight:600}
.facts td{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (max-width:520px){.verdict .h1{font-size:20px}.iid{margin-left:0}}
"""

# Only appended when a trace is attached, so a no-trace report is unchanged.
_TRACE_CSS = """
.itrace{color:%(cream)s;font-size:13px;margin:6px 0 2px}
"""


def _bucket_peaks(rms: List[float], buckets: int) -> List[float]:
    """Downsample a per-frame RMS track to ``buckets`` peak values in 0..1
    (normalized to the track's own peak), for the waveform drawing."""
    if not rms:
        return [0.0] * buckets
    peak = max(rms) or 1.0
    out = []
    n = len(rms)
    for b in range(buckets):
        lo = b * n // buckets
        hi = max(lo + 1, (b + 1) * n // buckets)
        out.append(max(rms[lo:hi]) / peak)
    return out


def _incident_span_sec(inc: dict) -> Optional[float]:
    """How long the incident's measured event lasts from its onset, read from
    the measurements the incident already carries (overlap, gap, trailing
    silence, mono silence), or None when the kind has no duration (echo)."""
    m = inc.get("measurements") or {}
    for key in ("overlap_sec", "gap_sec", "trailing_silence_sec",
                "silence_sec"):
        v = m.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
    return None


def _headline(inc: dict) -> str:
    """The verdict line for one incident: who did what, for how long, and the
    second it started. Every number is the incident's own measurement at the
    same precision the CLI prints."""
    from .scan import no_reply_seen, stopped_at_own_pause

    m = inc.get("measurements") or {}
    t = f'{inc["t_sec"]:.2f} s'
    sk = inc.get("scan_kind")
    if sk == "overlap_while_agent_talking":
        return (f'Barge-in: the agent kept talking '
                f'{float(m.get("overlap_sec") or 0.0):.2f} s after the caller '
                f'cut in at {t}')
    if sk == "agent_start_during_caller":
        if stopped_at_own_pause(inc):
            return ("Talk-over: the caller came in at a pause of the agent and the "
                    f"agent stopped after {float(m.get('overlap_sec') or 0.0):.2f} s "
                    f"of overlap, at {t}")
        return (f'Talk-over: the agent started over the caller for '
                f'{float(m.get("overlap_sec") or 0.0):.2f} s at {t}')
    if sk == "long_response_gap":
        gap = float(m.get("gap_sec") or 0.0)
        if inc["kind_key"] == "dead-air":
            return f'Caller waited {gap:.2f} s of dead air at {t}'
        if no_reply_seen(inc):
            return f'No reply to the caller in the {gap:.2f} s after {t}'
        if (inc.get("agent_reaction") or {}).get("wait_ended_by") == "caller":
            return f'Caller waited {gap:.2f} s at {t} and spoke again before the agent'
        return f'Agent took {gap:.2f} s to respond at {t}'
    if sk == "agent_stop_no_caller":
        return (f'{float(m.get("trailing_silence_sec") or 0.0):.2f} s of '
                f'silence after the agent stopped at {t}')
    if sk == "echo_correlated_activity":
        return f"Caller channel tracks the agent's own audio at {t}"
    if "silence_sec" in m:  # mono: a measured silence span, no attribution
        return f'All activity stopped for {float(m["silence_sec"]):.2f} s at {t}'
    return f'{inc["kind"]} at {t}'


def _next_step(result: dict) -> Optional[Tuple[str, str, str]]:
    """The one next step for the worst incident, as (label, text, note).
    A two-channel BARGE-IN or TALK-OVER pins straight into a failure
    contract (the kinds ``hotato pin`` accepts); any other kind points at
    its atlas entry when it has one; otherwise there is no step to show."""
    incidents = result["incidents"]
    if not incidents:
        return None
    top = incidents[0]
    from . import incident_actions as rule

    if (result["mode"] == "stereo" and top.get("scan_kind")
            and rule.eligible_actions(rule.normalize(top))):
        return ("Next", f'hotato pin {top["id"]}',
                f'Pins incident #{top["rank"]} as a failure contract that '
                'expects the agent to yield.')
    if top.get("atlas"):
        a = top["atlas"]
        return ("Read", f'{a["id"]} {a["url"]}',
                f'The atlas entry for incident #{top["rank"]}.')
    return None


def _nice_step(dur: float) -> float:
    for step in (0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 60.0, 120.0, 300.0):
        if dur / step <= 10:
            return step
    return 600.0


def _waveform_svg(tracks, duration: float, incidents: List[dict],
                  colors: dict) -> str:
    """One SVG: the per-channel RMS envelope (drawn from the same measured
    frame values the analysis walked) with a marker line per incident,
    labeled by rank. The worst incident (#1) also gets its measured span
    shaded and its onset second printed beside the marker. Deterministic
    text: fixed-precision coordinates only."""
    n_tracks = len(tracks)
    plot_h = n_tracks * _WAVE_H
    top_pad = 22
    height = top_pad + plot_h + 26
    width = _WAVE_GUT + _WAVE_W + 30
    dur = duration or 1.0
    track_color = {"caller": colors["caller"], "agent": colors["agent"],
                   "audio": colors["caller"]}

    def X(t: float) -> float:
        return _WAVE_GUT + max(0.0, min(t, dur)) / dur * _WAVE_W

    parts = [
        f'<svg role="img" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" '
        'aria-label="Waveform with one marker per incident">',
    ]
    # Shade the worst incident's measured span first, so the audio draws over it.
    if incidents:
        top = incidents[0]
        span = _incident_span_sec(top)
        if span:
            x1 = X(top["t_sec"])
            x2 = X(top["t_sec"] + span)
            color = (colors["red"] if top["severity"] == "CRITICAL"
                     else colors["ember"])
            parts.append(
                f'<rect x="{x1:.1f}" y="{top_pad - 4}" '
                f'width="{max(1.5, x2 - x1):.1f}" height="{plot_h + 4}" '
                f'fill="{color}" fill-opacity="0.16" />'
            )
    # Time grid.
    step = _nice_step(dur)
    axis_y = top_pad + plot_h + 18
    k = 0
    while k * step <= dur + 1e-9:
        t = k * step
        x = X(t)
        parts.append(
            f'<line x1="{x:.1f}" y1="{top_pad}" x2="{x:.1f}" '
            f'y2="{top_pad + plot_h:.1f}" stroke="{colors["grid"]}" '
            'stroke-width="1" stroke-opacity="0.5" />'
        )
        anchor = "start" if k == 0 else "middle"
        parts.append(
            f'<text x="{x:.1f}" y="{axis_y}" text-anchor="{anchor}" '
            f'fill="{colors["muted"]}" font-size="12">{t:g}s</text>'
        )
        k += 1
    for ti, (name, rms) in enumerate(tracks):
        base = top_pad + ti * _WAVE_H
        mid = base + _WAVE_H / 2
        parts.append(
            f'<text x="6" y="{mid + 4:.1f}" fill="{track_color[name]}" '
            f'font-size="13" font-weight="600">{name}</text>'
        )
        parts.append(
            f'<line x1="{_WAVE_GUT}" y1="{mid:.1f}" '
            f'x2="{_WAVE_GUT + _WAVE_W}" y2="{mid:.1f}" '
            f'stroke="{colors["grid"]}" stroke-width="1" />'
        )
        peaks = _bucket_peaks(rms, _WAVE_BUCKETS)
        bw = _WAVE_W / _WAVE_BUCKETS
        for b, p in enumerate(peaks):
            h = max(1.0, p * (_WAVE_H / 2 - 5))
            x = _WAVE_GUT + b * bw
            parts.append(
                f'<rect x="{x:.1f}" y="{mid - h:.1f}" width="{bw:.1f}" '
                f'height="{2 * h:.1f}" fill="{track_color[name]}" '
                'fill-opacity="0.8" />'
            )
    # Incident markers, over the full height, labeled by rank; #1 also
    # carries its onset second.
    for inc in incidents:
        x = X(inc["t_sec"])
        color = (colors["red"] if inc["severity"] == "CRITICAL"
                 else colors["ember"])
        parts.append(
            f'<line x1="{x:.1f}" y1="{top_pad - 4}" x2="{x:.1f}" '
            f'y2="{top_pad + plot_h:.1f}" stroke="{color}" '
            'stroke-width="2" stroke-opacity="0.95" />'
        )
        label = f'#{inc["rank"]}'
        if inc["rank"] == 1:
            label += f' {inc["t_sec"]:.2f}s'
        anchor = "end" if x > _WAVE_GUT + _WAVE_W * 0.8 else "start"
        lx = x - 4 if anchor == "end" else x + 4
        parts.append(
            f'<text x="{lx:.1f}" y="{top_pad - 8}" text-anchor="{anchor}" '
            f'fill="{color}" font-size="13" font-weight="700">{label}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def build_report_html(result: dict, tracks, trace: Optional[dict] = None, *,
                      problems: Optional[list] = None,
                      scorecard: Optional[dict] = None,
                      clips: Optional[dict] = None, left_out: int = 0,
                      stack: Optional[str] = None,
                      speech: Optional[dict] = None) -> str:
    """ONE self-contained HTML file: the verdict, a four-tile scorecard, the
    two-channel timeline with one numbered pin per problem, one card per
    problem (a clip to play, why it matters, what to change from the fix
    map), what went well, and a feedback link. Every style and script is
    inline and nothing is requested from outside the file. No wall clock
    anywhere, so the same recording renders the same bytes on every run."""
    from . import __version__
    from . import autopsy_view as _view

    if problems is None:
        problems = _view.merge_problems(result["incidents"])
    if scorecard is None:
        scorecard = _view.build_scorecard(problems, None, result["mode"])
    return _view.render_page(
        result, tracks, problems, scorecard, clips or {}, left_out,
        version=__version__, stack=stack, trace=trace,
        attribution=_attribution_footer(), money=_money, speech=speech)

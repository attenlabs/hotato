"""``hotato scan``: surface CANDIDATE turn-taking moments in a whole call.

Walks the two VAD activity tracks (caller and agent) across the ENTIRE
recording and lists the moments where turn-taking physically happened:

  overlap_while_agent_talking   the caller became active while the agent was
                                active; reports the overlap length and whether
                                (and after how long) the agent went silent
                                within the search window
  agent_start_during_caller     the agent started a fresh utterance while the
                                caller was active (a premature-start candidate)
  long_response_gap             the caller finished a turn and the agent's next
                                utterance came late (or never)
  agent_stop_no_caller          the agent went from active to quiet with no
                                caller energy anywhere nearby; nothing on the
                                caller channel explains the drop (not a
                                barge-in, not a caller-driven handoff)
  echo_correlated_activity      a caller run whose envelope is a lag-shifted
                                copy of the agent's own audio (high cross-channel
                                cosine coherence); the "caller" energy is likely
                                leaked TTS, so any yield to it may be the agent
                                hearing itself, not a real interruption

Moments the walk finds but the listing rules leave out (a cut-in the agent
yielded to promptly, a backchannel it talked through) are returned apart, under
``unlisted``, each marked ``"listed": false``: not incidents, but the evidence a
did-it-yield or did-it-hold check reads.

HONESTY, stated once and repeated in the output header: candidates are timing
events. This tool cannot know whether a caller sound was "mhm" or "stop";
energy is not intent, and no candidate carries an intent claim. You decide the
expected behavior and label the moment with:

  hotato pin --stereo WAV --onset <t> --expect yield|hold --id ID --out DIR

Long recordings are read in a windowed pass (the WAV is decoded chunk by
chunk; only the per-frame RMS track is kept in memory), and the per-frame
values are identical to the reference ``frame_rms`` over the whole file.
Scoring runs offline; hotato connects only to services you configure.
"""

from __future__ import annotations

import array
import dataclasses
import os
import struct
import sys
import wave
from typing import Any, Dict, List, Optional, Tuple

from ._engine.audio import to_dbfs
from ._engine.score import ScoreConfig
from ._engine.vad import _percentile, energy_vad
from .errors import ChannelRangeError

# numpy is an optional acceleration only, mirroring the engine. It is
# resolved lazily on first use so importing the module stays cheap; an
# explicit ``_np = None`` assignment (tests) forces the stdlib path.
_NP_UNRESOLVED = object()
_np = _NP_UNRESOLVED


def _resolve_np():
    """Return the numpy module if importable, else None. Memoized in ``_np``."""
    global _np
    if _np is _NP_UNRESOLVED:
        try:  # optional acceleration only, mirroring the engine
            import numpy
        except Exception:  # pragma: no cover - numpy is genuinely optional
            _np = None
        else:
            _np = numpy
    return _np

__all__ = ["ScanConfig", "scan_recording", "scan_tracks", "activity_tracks", "render_text",
           "KINDS", "SCAN_NOTE", "note_for_kind", "DEFAULT_TOP", "DEFAULT_MIN_GAP_SEC",
           "candidate_detail", "candidate_plain_english"]

# A caller run whose envelope is a lag-shifted copy of the agent's own audio: a
# CAVEAT ("this may be the agent hearing its leaked TTS"), never a real event.
# Its salience is a 0..1 coherence, on a different scale from overlap/gap
# SECONDS, so it is demoted beneath every real candidate by the sort key.
ECHO_CORRELATED_KIND = "echo_correlated_activity"

KINDS = ("overlap_while_agent_talking", "agent_start_during_caller",
         "long_response_gap", "agent_stop_no_caller",
         ECHO_CORRELATED_KIND)

SCAN_NOTE = (
    "Candidates are timing events. You decide the expected behavior. A "
    "barge-in or talk-over candidate (overlap_while_agent_talking, "
    "agent_start_during_caller) can be pinned as a yield/hold test; label it "
    "with: hotato pin --stereo WAV --onset 42.18 --expect yield --id ID --out DIR  (use --expect "
    "hold when the agent was right to keep talking). A dead-air, slow-reply "
    "or echo candidate has no yield/hold test and is refused."
)


def visible_note(note: str, shown: list) -> str:
    """An omitted overlap is not an invitation to label a visible gap."""
    from . import incident_actions as rule

    if note == SCAN_NOTE and not any(rule.eligible_actions(rule.normalize(c)) for c in shown):
        return "Candidates are timing events. No pinnable barge-in or talk-over is shown."
    return note


def note_for_kind(kind: str) -> str:
    """The note for one candidate kind: the pin command for a barge-in or
    talk-over, the one-line reason there is none for any other kind (the one
    rule: :mod:`hotato.incident_actions`)."""
    from . import incident_actions as _rule

    inc = _rule.normalize({"kind": kind})
    if _rule.eligible_actions(inc):
        return SCAN_NOTE
    return _rule.not_pinnable_line(inc)


DEFAULT_TOP = 20
DEFAULT_MIN_GAP_SEC = 2.0


@dataclasses.dataclass
class ScanConfig:
    """Everything ``hotato scan`` decides ABOVE the scorer's own configuration.

    ``hotato check`` / ``run`` / ``--expect`` and the goldens use the engine's
    ``ScoreConfig`` / ``VADParams`` only and never read this. The scan listing is
    a separate, tunable thing: which of the onsets the walk finds are worth a
    person's time. ``ScanConfig.legacy()`` is the listing as it was before these
    precision rules (every onset, a 0.20 s turn end, no adaptive gate).

    Provenance of each value is stated beside it. A value with no published
    source of its own says "tuned on the dev set (bench/precision)": it was
    chosen on the 24 calls in ``bench/precision`` and is checked on a separate
    labelled set (``bench/precision_heldout.py``), not on those 24.
    """

    # A caller's turn ends after this much silence in the scan walk. The scorer's
    # 0.20 s ends it on every breath. Voice stacks end a turn at: LiveKit
    # min_endpointing_delay 0.5 s, Pipecat VAD stop_secs 0.8 s, Vapi
    # startSpeakingPlan wait 0.4-0.8 s. 0.70 s is inside that range; the value is
    # tuned on the dev set (bench/precision).
    turn_end_silence_sec: float = 0.70
    # Adaptive activity gate: a frame more than this many dB below the channel's
    # own speech peak (99.5th percentile level) is not speech. Keeps a faint blip
    # on a digitally silent channel from counting. Only raises the threshold.
    # None = the fixed -60 dBFS gate alone. Tuned on the dev set (bench/precision).
    speech_range_db: Optional[float] = 30.0
    # Line noise (street, fan, hiss) sits at one level: the quieter frames of the
    # channel's sound differ by no more than this. Speech swings far more.
    steady_noise_spread_db: float = 2.0
    # Louder than this it is left alone: heavily compressed speech is just as
    # flat, and hiding a caller is worse than a false alarm. When it is noise after
    # all, signal_check says the call was not judged.
    steady_noise_max_db: float = -27.0
    # Only sound this far above the noise counts as speech.
    steady_noise_margin_db: float = 6.0
    # Overlap shorter than this is not a talk-over. Brackets: Vapi voiceSeconds
    # 0.2 s, LiveKit min_interruption_duration 0.5 s (Heldner & Edlund 2010,
    # J. Phonetics 38, report most overlaps in human dialogue are very brief).
    # The value 0.25 s is tuned on the dev set (bench/precision).
    min_overlap_sec: float = 0.25
    # A caller burst up to this long that the agent talks through is a
    # backchannel ("mm-hm", "okay"): backchannels are short, mostly under a
    # second (Ward & Tsukahara 2000, J. Pragmatics 32; Gravano & Hirschberg 2011,
    # Computer Speech & Language 25).
    backchannel_max_sec: float = 1.0
    # The agent stopping for a burst this short (one word) is an over-yield to a
    # backchannel. Tuned on the dev set (bench/precision).
    overyield_max_sec: float = 0.5
    # A caller burst shorter than this is a click, not speech: the engine's own
    # shortest activity run (ScoreConfig.onset_min_run_sec).
    min_burst_sec: float = 0.05
    # Overlap-kind candidates closer than this are one event (the larger wins).
    # Tuned on the dev set (bench/precision).
    merge_sec: float = 1.0
    # Silence that runs to the end of the tape and is shorter than this is the
    # recorder still rolling, not an agent that died. Vapi's silenceTimeoutSeconds
    # defaults to 30 s, which does NOT give 15 s: 15 s is tuned on the dev set
    # (bench/precision) and is not a platform figure.
    unbounded_tail_min_sec: float = 15.0
    # Caller fragments closer than this are one burst when measuring its length.
    # Tuned on the dev set (bench/precision).
    burst_bridge_sec: float = 0.25
    # An agent that goes quiet within this long of a caller burst longer than
    # overyield_max_sec yielded promptly; slower is a SLOW YIELD and is listed
    # whatever the burst length (an agent stopping is evidence the caller tried
    # to interrupt). Tuned on the dev set (bench/precision).
    yield_ok_sec: float = 0.75
    # A piece of speech too short to be a cut-in by itself starts the cut-in
    # that follows it only when the pause between them is a comma, not a gap:
    # 0.25 s (the shortest pause a listener hears as a hesitation,
    # Goldman-Eisler 1968) plus the 0.05 s a noisy channel hides at each side.
    comma_pause_sec: float = 0.35
    # At least this many caller sounds shorter than word_min_sec in a row, from
    # typing_back_sec before, with more silence than word_min_share allows, are
    # typing, not the first word of a cut-in: it is timed from the sound after.
    word_min_sec: float = 0.20
    word_min_share: float = 0.6
    typing_min_clicks: int = 4
    typing_back_sec: float = 1.5
    # ... but an agent that goes quiet later than this after a short burst is
    # finishing its own sentence, not yielding. Tuned on the dev set
    # (bench/precision).
    slow_yield_max_sec: float = 1.5
    # ... and it counts as stopping only if it then stays quiet at least this
    # long: a TTS sentence boundary is a shorter pause. Tuned on the dev set
    # (bench/precision).
    slow_yield_min_quiet_sec: float = 0.5
    # In noise the activity threshold sits well above the noise, so the soft
    # edges of a quiet voice fall under it and one sentence breaks into pieces.
    # A stretch that crosses the threshold is followed outward while it stays
    # this far above a steady background (the two-threshold endpoint rule of
    # Rabiner & Sambur 1975, Bell Syst. Tech. J. 54) and inside
    # speech_range_db. No effect where speech_range_db already sets the
    # threshold, which is every call with a quiet background. None = off.
    edge_margin_db: Optional[float] = 3.0
    # Where one voice leaks onto the other's channel, a frame counts as that
    # channel's own voice only when it is more than this much louder than the
    # leak (two equal powers add 3 dB, so 3 dB is "at least as loud as the
    # leak"; Geigel's double-talk test, Duttweiler 1978, IEEE Trans. Commun. 26).
    # None = off.
    leak_margin_db: Optional[float] = 3.0

    @classmethod
    def legacy(cls) -> "ScanConfig":
        """The listing before the precision rules: every onset over agent speech,
        every response gap, every tail; 0.20 s turn end; no adaptive gate."""
        return cls(turn_end_silence_sec=0.20, speech_range_db=None,
                   min_overlap_sec=0.0, backchannel_max_sec=0.0,
                   overyield_max_sec=0.0, yield_ok_sec=0.0, min_burst_sec=0.0,
                   merge_sec=0.0, unbounded_tail_min_sec=0.0,
                   slow_yield_max_sec=0.0, slow_yield_min_quiet_sec=0.0,
                   edge_margin_db=None, leak_margin_db=None)


def _steady_noise_db(levels, vp, sc):
    """The level of steady line noise in sorted frame ``levels``, else None.
    Digitally silent stretches (a gated line) are left out of the estimate."""
    sound = [d for d in levels if d > vp.abs_gate_db]
    if len(sound) * 2 < len(levels) or not sound:
        return None
    noise = _percentile(sound, 0.3)
    if noise > sc.steady_noise_max_db:
        return None
    if noise - _percentile(sound, 0.1) > sc.steady_noise_spread_db:
        return None
    return noise


def _scan_vad(rms, hop, vp, sc):
    """The scan walk's VAD: the engine's ``energy_vad`` with the scan layer's
    adaptive gate. The gate is expressed as a raised ``abs_gate_db`` (never
    below the caller's own), so the engine is untouched."""
    if sc.speech_range_db is not None and rms:
        levels = sorted(to_dbfs(rms))
        peak = _percentile(levels, 0.995)
        # A quiet recording is judged like a loud one: a channel with sound over
        # the absolute gate, but whose speech range would reach below it, is
        # read as if recorded louder, so its own peak and noise decide and the
        # recording level does not. A channel with nothing over the gate stays
        # silent.
        lift = vp.abs_gate_db + sc.speech_range_db - peak
        if 0.0 < lift < sc.speech_range_db:
            by = 10.0 ** (lift / 20.0)
            rms = [r * by for r in rms]
            levels = sorted(to_dbfs(rms))
            peak = _percentile(levels, 0.995)
        gate = max(vp.abs_gate_db, peak - sc.speech_range_db)
        noise = _steady_noise_db(levels, vp, sc)
        heard = energy_vad(rms, hop, dataclasses.replace(vp, abs_gate_db=gate)).threshold_db
        if noise is not None and heard < noise + sc.steady_noise_margin_db:
            # The engine's cap for a channel that never goes quiet sits inside
            # the line noise here and would hear it as nonstop speech.
            above = noise + sc.steady_noise_margin_db
            vp = dataclasses.replace(
                vp, abs_gate_db=above, rel_db=above - _percentile(levels, vp.noise_percentile))
        elif gate > vp.abs_gate_db:
            vp = dataclasses.replace(vp, abs_gate_db=gate)
        if sc.edge_margin_db is not None:
            rms = _follow_edges(rms, levels, peak, hop, vp, sc)
    return energy_vad(rms, hop, vp)


def _follow_edges(rms, levels, peak, hop, vp, sc):
    """``rms`` with the soft edges of each stretch over the activity threshold
    lifted onto it (see ``ScanConfig.edge_margin_db``); unchanged when the
    background is not steady or the threshold is already at speech_range_db."""
    from .signal_check import steady_floor_db

    floor = steady_floor_db(levels)
    if floor is None:
        return rms
    vad = energy_vad(rms, hop, vp)
    high = vad.threshold_db
    low = max(floor + sc.edge_margin_db, peak - sc.speech_range_db)
    if low >= high:
        return rms
    db = to_dbfs(rms)
    # A hair over the threshold, so rounding cannot leave a lifted frame under it.
    lifted = 10.0 ** ((high + 1e-6) / 20.0)
    # A stretch is speech by its frames over the threshold alone: a blip too
    # short to be speech stays as short as it was.
    core = max(1, int(round(sc.min_burst_sec / hop)))
    out = list(rms)
    n, i = len(db), 0
    while i < n:
        if db[i] < low:
            i += 1
            continue
        j = i
        while j < n and db[j] >= low:
            j += 1
        if sum(1 for d in db[i:j] if d >= high) >= core:
            for k in range(i, j):
                out[k] = max(out[k], lifted)
        i = j
    return out


@dataclasses.dataclass
class VoiceTracks:
    """Both channels as every scan surface reads them.

    ``caller`` / ``agent`` are the VAD results, ``rms`` the frame levels they
    were read from, by role. ``leaks`` maps the role whose channel carries the
    other voice to the :class:`hotato.signal_check.Leak`; ``removed`` names the
    roles whose track changed when it was taken out, and ``buried`` those whose
    channel holds next to nothing but the other voice."""
    caller: Any
    agent: Any
    rms: Dict[str, List[float]]
    leaks: Dict[str, Any]
    removed: Tuple[str, ...]
    buried: Tuple[str, ...] = ()


def voice_tracks(rms_c, rms_a, hop, cfg, sc) -> VoiceTracks:
    """Read both channels' activity, with any leak of one voice onto the
    other's channel taken out.

    A leak that changes neither these tracks nor what a contract would measure
    is left out of ``leaks`` and changes nothing. A channel that holds nothing
    but the other voice is left as it is: that is the echo finding, which the
    scan lists (block 5 of :func:`scan_tracks`)."""
    from . import signal_check as _sig

    vads = {"caller": _scan_vad(rms_c, hop, cfg.caller_vad, sc),
            "agent": _scan_vad(rms_a, hop, cfg.agent_vad, sc)}
    raw = {"caller": rms_c, "agent": rms_a}
    rms = dict(raw)
    params = {"caller": cfg.caller_vad, "agent": cfg.agent_vad}
    leaks: Dict[str, Any] = {}
    removed, buried = [], []
    for rcv, src in (("caller", "agent"), ("agent", "caller")):
        if sc.leak_margin_db is None:
            break
        leak = _sig.find_leak(raw[src], vads[src].active_trimmed, raw[rcv], hop)
        if leak is None:
            continue
        clean = _sig.without_leak(raw[rcv], raw[src], leak, sc.leak_margin_db)
        vad = _scan_vad(clean, hop, params[rcv], sc)
        if sum(vad.active_trimmed) * hop < _sig.SPEECH_SEC:
            leaks[rcv] = leak
            buried.append(rcv)
            continue
        if vad.active != vads[rcv].active:
            leaks[rcv] = leak
            removed.append(rcv)
            vads[rcv], rms[rcv] = vad, clean
        elif (energy_vad(clean, hop, params[rcv]).active
              != energy_vad(raw[rcv], hop, params[rcv]).active):
            leaks[rcv] = leak
    return VoiceTracks(vads["caller"], vads["agent"], rms, leaks,
                       tuple(removed), tuple(buried))


# Samples decoded per read while walking the file (per pass, all channels).
_CHUNK_FRAMES = 262144


def _decode(raw: bytes, sampwidth: int) -> List[float]:
    """Decode interleaved PCM bytes to floats in [-1, 1], exactly like the
    engine's ``read_wav``."""
    if sampwidth == 1:
        a = array.array("B")
        a.frombytes(raw)
        return [(x - 128) / 128.0 for x in a]
    if sampwidth == 2:
        a = array.array("h")
        a.frombytes(raw)
        if sys.byteorder == "big":
            a.byteswap()
        return [x / 32768.0 for x in a]
    if sampwidth == 4:
        a = array.array("i")
        a.frombytes(raw)
        if sys.byteorder == "big":
            a.byteswap()
        return [x / 2147483648.0 for x in a]
    raise ValueError(
        f"unsupported sample width {sampwidth * 8}-bit; please convert to "
        "16-bit PCM (for example with ffmpeg -acodec pcm_s16le)"
    )


def _rms(seg: List[float]) -> float:
    """Identical math to the engine's ``frame_rms`` inner step."""
    np = _resolve_np()
    if np is not None:
        arr = np.asarray(seg, dtype=np.float64)
        return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
    if not seg:
        return 0.0
    acc = 0.0
    for x in seg:
        acc += x * x
    return (acc / len(seg)) ** 0.5


def _update_stats(stats: dict, cs: List[float], as_: List[float]) -> None:
    """Fold one decoded chunk of the two selected channels into ``stats``."""
    if "correlation" in stats:
        stats["correlation"].update(cs, as_)
    lin = stats["clip_lin"]
    for tag, ch in (("caller", cs), ("agent", as_)):
        if not ch:
            continue
        hi, lo = max(ch), min(ch)
        peak = hi if hi >= -lo else -lo
        if peak > stats.get("peak_" + tag, 0.0):
            stats["peak_" + tag] = peak
        stats["peak_" + tag] = stats.get("peak_" + tag, peak)
        if peak >= lin:
            stats["clipped_" + tag] = stats.get("clipped_" + tag, 0) + sum(
                1 for x in ch if x >= lin or x <= -lin)
        else:
            stats.setdefault("clipped_" + tag, 0)
    stats["identical"] = stats.get("identical", True) and cs == as_


def _windows(path: str, channel: int, frames: List[int], hop: float,
             sec: float = 0.04) -> List[List[float]]:
    """The samples of one channel around each of these frames."""
    from .errors import wav_read as _wav_read

    out = []
    with _wav_read(path) as wf:
        rate, width, nch = wf.getframerate(), wf.getsampwidth(), wf.getnchannels()
        n, total = int(sec * rate), wf.getnframes()
        for i in frames:
            # A frame is 20 ms long; the window is centred on it.
            at = max(0, min(int((i * hop + 0.01 - sec / 2) * rate), total - n))
            wf.setpos(at)
            raw = wf.readframes(n)
            raw = raw[:len(raw) - len(raw) % (width * nch)]
            out.append(list(_decode(raw, width)[channel::nch]))
    return out


def windowed_frame_rms(
    path: str,
    caller_channel: int = 0,
    agent_channel: int = 1,
    frame_ms: float = 20.0,
    hop_ms: float = 10.0,
    stats: Optional[dict] = None,
) -> Tuple[List[float], List[float], float, int, float]:
    """One windowed pass over a WAV: per-frame RMS for the two selected
    channels without holding the decoded audio in memory.

    ``stats`` (optional dict with ``clip_lin``) is filled in the same pass with
    per-channel ``peak_caller``/``peak_agent``, ``clipped_caller``/
    ``clipped_agent`` (sample counts at or above ``clip_lin`` in magnitude) and
    ``identical`` (the two channels carry exactly the same samples), so input
    health needs no second read.

    Returns ``(caller_rms, agent_rms, hop_sec, sample_rate, duration_sec)``.
    The frame values equal the reference ``frame_rms`` over the whole file
    (same 20 ms window, 10 ms hop, same partial tail frames).
    """
    # Refuse a FIFO/non-regular file before wave.open (which would block forever
    # on a writer-less pipe). Covers scan/analyze/loop, which open WAVs here and
    # bypass core._read_wav's guard.
    from .errors import require_regular_file as _require_regular_file
    from .errors import wav_read as _wav_read
    _require_regular_file(path)
    try:
        wf = _wav_read(path)
    except (wave.Error, EOFError, struct.error, RuntimeError) as exc:
        # stdlib ``wave`` raises a bare ``RuntimeError`` from Chunk.skip()/seek()
        # when the outer RIFF/WAVE header is well-formed but an inner sub-chunk is
        # malformed or oversized (what an interrupted/partial recording write
        # looks like). Normalize it to the same honest ValueError as any other
        # unreadable WAV so `scan`/`run`/`analyze`/`loop` return the clean exit-2
        # contract instead of dumping a traceback and exiting 1.
        raise ValueError(
            f"{path!r} is not a readable PCM WAV ({str(exc) or 'the file is empty or too short to be a WAV'}). "
            "Export a PCM WAV, e.g. ffmpeg -i input -acodec pcm_s16le output.wav"
        ) from exc
    with wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        declared_frames = wf.getnframes()
        # A zero/negative sample rate is a corrupt header: ``wave`` reads it back
        # but ``hop / sample_rate`` below would raise a bare ZeroDivisionError.
        # Reject it as a clean usage error, matching core._read_wav so `run` and
        # `scan`/`analyze` agree on this input.
        if sample_rate <= 0:
            raise ValueError(
                f"{path!r} declares an invalid sample rate ({sample_rate} Hz); "
                "the file is corrupt or was mis-exported. Re-export a PCM WAV, "
                "e.g. ffmpeg -i input -acodec pcm_s16le -ar 16000 output.wav"
            )
        if n_channels < 2:
            raise ValueError(
                "--stereo file has one channel; a single mixed mono call is "
                "not enough to attribute talk-over reliably. Export a real "
                "two-channel recording (caller on one channel, agent on the "
                "other)."
            )
        for role, idx in (("caller", caller_channel), ("agent", agent_channel)):
            if idx < 0 or idx >= n_channels:
                # ChannelRangeError (a ValueError subclass, so the exit-2
                # contract is unchanged) lets analyze/loop/sweep treat a bad
                # channel flag as a GLOBAL usage error instead of a per-file skip.
                raise ChannelRangeError(
                    f"--{role}-channel {idx} is out of range for a "
                    f"{n_channels}-channel recording "
                    f"(valid channels: 0..{n_channels - 1})."
                )

        frame_len = max(1, int(round(sample_rate * frame_ms / 1000.0)))
        hop = max(1, int(round(sample_rate * hop_ms / 1000.0)))
        hop_sec = hop / sample_rate

        buf_c: List[float] = []
        buf_a: List[float] = []
        buf_offset = 0          # absolute sample index of buf_*[0]
        next_start = 0          # absolute sample index of the next frame
        rms_c: List[float] = []
        rms_a: List[float] = []

        def _emit_full_frames():
            nonlocal next_start, buf_offset, buf_c, buf_a
            end = buf_offset + len(buf_c)
            while next_start + frame_len <= end:
                s = next_start - buf_offset
                rms_c.append(_rms(buf_c[s:s + frame_len]))
                rms_a.append(_rms(buf_a[s:s + frame_len]))
                next_start += hop
            drop = next_start - buf_offset
            if drop > 0:
                buf_c = buf_c[drop:]
                buf_a = buf_a[drop:]
                buf_offset = next_start

        while True:
            try:
                raw = wf.readframes(_CHUNK_FRAMES)
            except (wave.Error, EOFError, struct.error, RuntimeError) as exc:
                # A malformed data sub-chunk can also surface mid-read as a bare
                # RuntimeError (seek past a truncated chunk); normalize it too.
                raise ValueError(
                    f"{path!r} is not a readable PCM WAV "
                    f"({str(exc) or 'the file is empty or too short to be a WAV'}). Export a PCM WAV, e.g. "
                    "ffmpeg -i input -acodec pcm_s16le output.wav"
                ) from exc
            if not raw:
                break
            frame_bytes = sampwidth * n_channels
            whole = len(raw) - (len(raw) % frame_bytes)
            if whole == 0:
                break
            samples = _decode(raw[:whole], sampwidth)
            cs = samples[caller_channel::n_channels]
            as_ = samples[agent_channel::n_channels]
            if stats is not None:
                _update_stats(stats, cs, as_)
            buf_c.extend(cs)
            buf_a.extend(as_)
            _emit_full_frames()

        n_total = buf_offset + len(buf_c)
        if n_total == 0 and not rms_c:
            raise ValueError(
                f"{path!r} contains no audio samples (empty or header-only "
                "WAV)."
            )
        # Truncation guard, matching core._read_wav: for a well-formed file the
        # header's declared frame count equals the decoded samples per channel; a
        # short/cut-off data chunk decodes fewer. Without this, `analyze`/`scan`
        # would silently report a truncated recording as a normal short call while
        # `run` (via core._read_wav) correctly rejects the same file.
        if declared_frames and n_total < declared_frames:
            raise ValueError(
                f"{path!r} is truncated or corrupt: its header declares "
                f"{declared_frames} frames but only {n_total} are present. "
                "Re-export the full recording."
            )
        # Tail: partial frames, exactly like frame_rms (frames exist while
        # their start lies inside the signal).
        while next_start < n_total:
            s = next_start - buf_offset
            rms_c.append(_rms(buf_c[s:s + frame_len]))
            rms_a.append(_rms(buf_a[s:s + frame_len]))
            next_start += hop

        return rms_c, rms_a, hop_sec, sample_rate, n_total / sample_rate


def _runs(active: List[bool], min_frames: int) -> List[Tuple[int, int]]:
    """Maximal contiguous active runs of at least ``min_frames``, as
    ``(start, end)`` frame indices (end exclusive)."""
    runs = []
    i, n = 0, len(active)
    while i < n:
        if active[i]:
            j = i
            while j < n and active[j]:
                j += 1
            if j - i >= min_frames:
                runs.append((i, j))
            i = j
        else:
            i += 1
    return runs


def _bridged(track: List[bool], max_gap: int) -> List[bool]:
    """``track`` with every interior quiet gap of at most ``max_gap`` frames
    filled: a pause that short (a breath, a TTS comma pause) does not end
    the speaker's hold on the floor."""
    out = list(track)
    n, i = len(out), 0
    while i < n and not out[i]:
        i += 1
    while i < n:
        if out[i]:
            i += 1
            continue
        j = i
        while j < n and not out[j]:
            j += 1
        if j < n and j - i <= max_gap:
            for k in range(i, j):
                out[k] = True
        i = j
    return out


def _trim_back(track: List[bool], i: int, lo: int = 0) -> int:
    """The frame where the quiet run ending at ``i`` (exclusive) began on
    ``track``: a padded run end pulled back to its last frame of energy."""
    while i > lo and not track[i - 1]:
        i -= 1
    return i


def _agent_quiet_point(agent: List[bool], start: int, search_end: int,
                       quiet_frames: int, n: int) -> Optional[int]:
    """First frame in [start, search_end) where the agent goes quiet and
    stays quiet for ``quiet_frames`` (the engine's yield scan, minus the
    caller-proximity judgement: scan reports the timing fact only)."""
    i = start
    while i < search_end:
        if not agent[i]:
            run, j = 0, i
            while j < n and not agent[j]:
                run += 1
                if run >= quiet_frames:
                    return i
                j += 1
            i = j + 1
        else:
            i += 1
    return None


def response_waits(caller: List[bool], agent: List[bool],
                   caller_ov: List[bool], agent_ov: List[bool],
                   caller_runs: List[Tuple[int, int]],
                   agent_runs: List[Tuple[int, int]], *,
                   silence_frames: int, proximity_frames: int,
                   backchannel_max_sec: float, hop: float) -> List[dict]:
    """Every wait after a caller turn end, before any minimum-gap filter: the
    walk behind ``long_response_gap``, shared with the report's reply-time
    tile so a reply time and a listed gap are one measurement of one silence.

    Each wait is a dict of frame indices: ``turn_end`` (the caller's last
    frame of energy), ``start`` (the padded point the wait is listed from:
    the caller's run end, or the agent's when it was still talking at the
    turn end), ``start_t`` (``start`` pulled back to its last frame of
    energy), ``end`` (the agent's onset or the caller's next turn; ``None``
    when nothing follows), ``next_agent``, ``frames`` (``end - start_t``, to
    the end of the tape when ``end`` is ``None``), ``padded_frames`` (the
    same from ``start``) and ``from_agent_stop``. A wait ended by the agent's
    onset after a caller turn the agent was not talking over is a reply."""
    n = min(len(caller), len(agent))
    waits: List[dict] = []
    covered_until = -1
    for idx, (cs, ce) in enumerate(caller_runs):
        if ce >= n:
            continue  # caller still talking at end of recording
        if ce < covered_until:
            continue  # inside a wait already reported (a "hello?" in dead air)
        nxt_caller = (caller_runs[idx + 1][0]
                      if idx + 1 < len(caller_runs) else None)
        if nxt_caller is not None and nxt_caller - ce < silence_frames:
            continue  # not a turn end, the same turn resumes
        start = ce
        if agent[ce]:
            # The agent was still talking at the turn end. When its run goes on
            # past the caller's proximity window, a silence after it is block
            # 4's agent_stop_no_caller. When it stops INSIDE that window, block
            # 4 skips it (caller energy is nearby) and this block skipped it
            # too, so a call where both parties stop together and then nobody
            # speaks again (fd-02: caller ends at 2.32 s, agent at 2.34 s, then
            # 5.66 s of silence) produced no candidate at all. The silence is
            # measured from the agent's stop instead.
            a_end = next((e for s, e in agent_runs if s <= ce < e), None)
            if a_end is None or a_end >= n or a_end - ce > proximity_frames:
                continue  # the agent kept the floor; block 4 owns any later stop
            start = a_end
        next_agent = next((s for s, _ in agent_runs if s >= start), None)
        # The wait ends when the agent speaks OR when the caller takes the floor
        # again: a caller who pauses and resumes before the agent answers has not
        # been left waiting for the whole stretch to the agent's eventual reply.
        end_wait = next_agent
        if nxt_caller is not None and (end_wait is None or nxt_caller < end_wait):
            # ... but only when the caller goes on with a turn. A "hello?" or a
            # click (all the caller's sound before the agent answers together no
            # longer than backchannel_max_sec) is the caller still waiting: the
            # agent's silence goes on, and it is one wait, reported once.
            stop = next_agent if next_agent is not None else n
            talk = sum(1 for k in range(start, stop) if caller_ov[k]) * hop
            if talk > backchannel_max_sec:
                end_wait = nxt_caller
            else:
                covered_until = stop
        stop_at = end_wait if end_wait is not None else n
        start_t = _trim_back(agent_ov if start != ce else caller_ov, start, 0)
        waits.append({
            "turn_end": _trim_back(caller_ov, ce, cs),
            "start": start,
            "start_t": start_t,
            "end": end_wait,
            "next_agent": next_agent,
            "frames": stop_at - start_t,
            "padded_frames": stop_at - start,
            "from_agent_stop": start != ce,
        })
    return waits


def scan_recording(
    path: str,
    *,
    caller_channel: int = 0,
    agent_channel: int = 1,
    cfg: Optional[ScoreConfig] = None,
    scan_cfg: Optional[ScanConfig] = None,
    min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
    frames: Optional[tuple] = None,
    channel_map_confirmed: bool = False,
    channel_explicit: bool = False,
    health: Optional[dict] = None,
) -> dict:
    """Scan one two-channel recording and return every candidate moment as
    timing facts, sorted by salience (overlap length or gap length, longest
    first). No intent is claimed anywhere: see ``SCAN_NOTE``.

    ``frames`` is an already-computed :func:`windowed_frame_rms` result for
    the SAME path, channels and ``cfg`` framing (``trust.trust_report``'s
    ``frames_out``); given, the file is not decoded a second time. ``health``
    is that report, read for ``signal_check`` only.

    ``signal_check`` in the result says whether each voice was clear enough on
    its own channel for the answer to be trusted (:mod:`hotato.signal_check`);
    ``short_overlaps`` lists the caller sounds over the agent that were too
    short to count."""
    if cfg is None:
        cfg = ScoreConfig()
    if scan_cfg is None:
        scan_cfg = ScanConfig()
    if min_gap_sec <= 0:
        raise ValueError(f"--min-gap must be > 0 seconds; got {min_gap_sec}.")
    if caller_channel == agent_channel:
        raise ValueError(
            f"--caller-channel and --agent-channel must be different (both are "
            f"{caller_channel}); pass distinct channels for a 2-channel "
            "recording (the caller and the agent are on separate channels)."
        )
    # Callers supplying trust's frames apply its verdict themselves. For a
    # standalone scan, use the same single frame pass and gate as check --rank.
    blocked = False
    if frames is None:
        from . import trust

        shared = {}
        health = trust.trust_report(path, caller_channel=caller_channel,
                                    agent_channel=agent_channel, cfg=cfg,
                                    mode=trust.VERDICT_MODE_CONTRACT, frames_out=shared,
                                    channel_map_confirmed=channel_map_confirmed or channel_explicit)
        frames = shared.get("frames")
        if frames is None:
            raise ValueError("recording has one channel; supply separate caller and agent channels")
        if not health["scorability"]["separated_tracks"] and any(frames[0]):
            raise ValueError(trust.not_scorable_message(path, health))
        blocked = health["scorable"] and not health["verdict_eligible"]
    from . import signal_check as _sig

    rms_c, rms_a, hop, sample_rate, duration = frames
    tracks = voice_tracks(rms_c, rms_a, hop, cfg, scan_cfg)
    c_vad, a_vad = tracks.caller, tracks.agent
    caller, agent = c_vad.active, a_vad.active
    result = scan_tracks(
        caller, agent, hop,
        caller_trimmed=c_vad.active_trimmed, agent_trimmed=a_vad.active_trimmed,
        sample_rate=sample_rate, duration_sec=duration,
        source=os.path.basename(path), cfg=cfg, scan_cfg=scan_cfg,
        min_gap_sec=min_gap_sec, overlap_derivable=True,
        rms_c=tracks.rms["caller"], rms_a=tracks.rms["agent"],
    )
    result["signal_check"] = _sig.signal_check(
        rms_c, rms_a, hop, tracks, found=len(result["candidates"]),
        overlaps=sum(1 for c in result["candidates"] if c["kind"] in (
            "overlap_while_agent_talking", "agent_start_during_caller")),
        crosstalk_refused=bool((health or {}).get("crosstalk_verdict_refused")),
        voice_at=lambda role, at: _sig.is_voice(
            _windows(path, {"caller": caller_channel,
                            "agent": agent_channel}[role], at, hop),
            sample_rate))
    if tracks.leaks:
        # A contract is measured on the recording itself, leak and all.
        for candidate in result["candidates"] + result["unlisted"]:
            if candidate["eligible_actions"]:
                candidate["verdict_eligible"] = False
                candidate["crosstalk_verdict_refused"] = True
                candidate["eligible_actions"] = {}
    if blocked:
        for candidate in result["candidates"] + result["unlisted"]:
            if candidate["eligible_actions"]:
                trust.mark_verdict_refused(candidate, health)
                candidate["eligible_actions"] = {}
        result["note"] = "Advisory timing only; the channel verdict was refused."
    from . import channels as _channels

    result["channel_mapping"] = _channels.mapping_block(
        caller_channel, agent_channel,
        channel_explicit or (caller_channel, agent_channel) != (0, 1),
        _channels.assess_mapping(
            caller, agent, hop, caller_channel, agent_channel))
    return result


def samples_signal_check(caller, agent, sample_rate: int,
                         cfg: ScoreConfig, found: int) -> dict:
    """The ``signal_check`` block of two sample lists already in memory: what
    :func:`scan_recording` says about the same recording."""
    from . import signal_check as _sig
    from ._engine.audio import frame_rms

    rms_c, hop = frame_rms(caller, sample_rate, cfg.frame_ms, cfg.hop_ms)
    rms_a, _ = frame_rms(agent, sample_rate, cfg.frame_ms, cfg.hop_ms)
    raw, half = {"caller": caller, "agent": agent}, int(0.02 * sample_rate)

    def voice_at(role, frames):
        x = raw[role]
        mids = [max(half, int((i * hop + 0.01) * sample_rate)) for i in frames]
        return _sig.is_voice([[float(v) for v in x[m - half:m + half]]
                              for m in mids], sample_rate)

    return _sig.signal_check(
        rms_c, rms_a, hop, voice_tracks(rms_c, rms_a, hop, cfg, ScanConfig()),
        found=found, voice_at=voice_at, taken_out=False)


def scan_tracks(
    caller: List[bool],
    agent: List[bool],
    hop: float,
    *,
    sample_rate: int,
    duration_sec: float,
    source: str,
    cfg: Optional[ScoreConfig] = None,
    scan_cfg: Optional[ScanConfig] = None,
    min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
    overlap_derivable: bool = True,
    rms_c: Optional[List[float]] = None,
    rms_a: Optional[List[float]] = None,
    caller_trimmed: Optional[List[bool]] = None,
    agent_trimmed: Optional[List[bool]] = None,
) -> dict:
    """Walk two caller/agent VAD activity timelines and return every candidate
    turn-taking moment as timing facts -- the whole-call candidate walk factored
    out of :func:`scan_recording`, so a caller that ALREADY holds the two
    activity tracks (e.g. a text/chat transcript quantized to frames, with no
    audio) reuses the identical walk.

    ``overlap_derivable=False`` suppresses the three candidate kinds that require
    genuine acoustic overlap/crosstalk (``overlap_while_agent_talking``,
    ``agent_start_during_caller``, ``echo_correlated_activity``): a sequential
    transcript cannot represent two parties talking at once, so those kinds are
    not derivable from it and are honestly omitted, leaving only
    ``long_response_gap`` + ``agent_stop_no_caller``. The audio path
    (``overlap_derivable=True``, the default) is byte-identical to the
    pre-refactor ``scan_recording`` output.

    ``rms_c`` / ``rms_a`` are the per-frame RMS envelopes the echo caveat needs;
    they are read only on the audio path and may be ``None`` when overlap is not
    derivable (echo is suppressed there anyway)."""
    if cfg is None:
        cfg = ScoreConfig()
    if scan_cfg is None:
        scan_cfg = ScanConfig()
    if min_gap_sec <= 0:
        raise ValueError(f"--min-gap must be > 0 seconds; got {min_gap_sec}.")
    n = min(len(caller), len(agent))
    caller, agent = caller[:n], agent[:n]

    # The candidate WALK -- which moments exist, was the agent going when the
    # caller came in, where does a run begin -- is a presence question and reads
    # the padded tracks above. A reported overlap DURATION is a boundary
    # measurement, the same quantity `score_channels` reports as talk_over_sec,
    # so it reads the trimmed tracks: a tail pad counted here would be seconds
    # of silence reported as two people talking at once, and would disagree with
    # the scorer about the same audio. A caller with no trimmed track (a text
    # transcript quantized to frames, which never had a pad) gets the padded one
    # back, so this is an exact no-op there.
    caller_ov = (caller_trimmed or caller)[:n]
    agent_ov = (agent_trimmed or agent)[:n]

    min_run = max(1, int(round(cfg.onset_min_run_sec / hop)))
    lookback = max(1, int(round(cfg.agent_onset_lookback_sec / hop)))
    quiet_frames = max(1, int(round(cfg.yield_hangover_sec / hop)))
    # The reportable-gap floor, distinct from the yield hangover above.
    gap_frames = max(1, int(round(min_gap_sec / hop)))
    silence_frames = max(1, int(round(scan_cfg.turn_end_silence_sec / hop)))
    search_frames = int(round(cfg.max_search_sec / hop))
    proximity_frames = max(1, int(round(cfg.caller_proximity_sec / hop)))

    caller_runs = _runs(caller, min_run)
    # A run the VAD only kept alive with its hangover (a click or a noise spike
    # under the engine's own minimum sustained run, onset_min_run_sec, once the
    # tail pad is trimmed) is not caller speech: it neither starts a talk-over nor
    # makes a caller "resume" and cut a response gap short.
    caller_runs = [(cs, ce) for cs, ce in caller_runs
                   if sum(caller_ov[cs:ce]) >= min_run]
    agent_runs = _runs(agent, min_run)
    candidates = []
    unlisted: List[Dict[str, Any]] = []

    # The overlap/crosstalk candidate kinds (blocks 1, 2, and the echo block
    # below) are only DERIVABLE from genuine acoustic overlap. On a sequential
    # transcript (overlap_derivable=False) two parties cannot be active at once,
    # so those kinds are honestly suppressed: an empty run list makes blocks 1
    # and 2 no-ops, and the echo block is guarded outright.
    overlap_caller_runs = caller_runs if overlap_derivable else []
    overlap_agent_runs = agent_runs if overlap_derivable else []

    # 1. caller became active while the agent was active.
    bridge_frames = max(1, int(round(scan_cfg.burst_bridge_sec / hop)))
    # The tracks a reported overlap DURATION is measured on: the trimmed tracks
    # with each side's pauses up to burst_bridge_sec filled, so a breath or a
    # TTS comma pause inside a talk-over does not cut the talk-over short.
    caller_br = _bridged(caller_ov, bridge_frames)
    agent_br = _bridged(agent_ov, bridge_frames)
    pending = []

    sounds = _runs(caller_ov, 1)
    word_frames = max(1, int(round(scan_cfg.word_min_sec / hop)))
    typing_back = int(round(scan_cfg.typing_back_sec / hop))

    def typing(start):
        """Is the caller's sound at ``start`` one of a string of clicks that
        runs up to the first sound as long as a word? One short sound alone can
        be a word ("Stop, wait"), so it never is."""
        word = next((s for s, e in sounds
                     if e > start and e - s >= word_frames), None)
        if word is None or word <= start:
            return False
        clicks = 0
        for s, e in sounds:
            if s >= word:
                break
            if e - s >= word_frames:
                clicks = 0
            elif s >= start - typing_back:
                clicks += 1
        return (clicks >= scan_cfg.typing_min_clicks
                and sum(caller_ov[start:word]) < scan_cfg.word_min_share * (word - start))

    for cs, ce in overlap_caller_runs:
        agent_at_onset = any(
            agent[j] for j in range(max(0, cs - lookback), min(cs + 1, n))
        )
        if not agent_at_onset:
            continue
        # A caller run that resumes, after a pause of at most burst_bridge_sec,
        # a burst the caller began BEFORE the agent's current (bridged) run is
        # the caller keeping a floor it already held: the agent is the one who
        # came in, which block 2 reports. It is not a fresh barge-in.
        j = cs - 1
        while j >= 0 and not caller_ov[j]:
            j -= 1
        if j >= 0 and cs - 1 - j <= bridge_frames:
            b0, gap = j, 0
            for k in range(j, -1, -1):
                if caller_ov[k]:
                    b0, gap = k, 0
                else:
                    gap += 1
                    if gap > bridge_frames:
                        break
            a0 = cs
            while a0 > 0 and agent_br[a0 - 1]:
                a0 -= 1
            if agent_br[cs] and b0 < a0:
                continue
        search_end = min(n, cs + search_frames)
        q = _agent_quiet_point(agent, cs, search_end, quiet_frames, n)
        overlap_end = q if q is not None else search_end
        # Overlap is the CONTINUOUS stretch from the onset where both talk (a
        # short caller blip that recurs later in the window is a second
        # event, not more overlap on this one).
        k = cs
        while k < overlap_end and caller_ov[k] and agent_ov[k]:
            k += 1
        overlap = (k - cs) * hop
        # Length of the caller's burst: the run from the onset, bridging
        # fragments closer than burst_bridge_sec, measured on the trimmed track.
        last, gap = cs, 0
        for k in range(cs, n):
            if caller_ov[k]:
                last, gap = k, 0
            else:
                gap += 1
                if gap > bridge_frames:
                    break
        first, gap = cs, 0
        for k in range(cs - 1, -1, -1):
            if caller_ov[k]:
                first, gap = k, 0
            else:
                gap += 1
                if gap > bridge_frames:
                    break
        burst = (last + 1 - first) * hop
        # The overlap REPORTED is a measurement, not a listing feature: every
        # frame both hold the floor, from the onset to the agent's stop (or the
        # window end), over THIS caller burst only. The continuous stretch above
        # stays the feature the listing rules below read, so which onsets are
        # listed is unchanged.
        meas_end = min(overlap_end, last + 1)
        measured = sum(
            1 for k in range(cs, meas_end) if caller_br[k] and agent_br[k]
        ) * hop
        quiet_len = 0
        if q is not None:
            while q + quiet_len < n and not agent[q + quiet_len]:
                quiet_len += 1
        # The same burst resuming after a pause of at most burst_bridge_sec,
        # with the agent talking on, is the same cut-in going on: one event at
        # its first onset, judged on its longest unbroken overlap.
        prev = pending[-1] if pending else None
        if (prev is not None and prev["first"] == first
                and all(agent_br[prev["cs"]:cs])):
            if not typing(prev["cs"]):
                prev["overlap"] = max(prev["overlap"], overlap)
                continue
            overlap = max(prev["overlap"], overlap)
            pending.pop()
        pending.append({
            "cs": cs, "first": first, "last": last, "overlap_end": overlap_end,
            "overlap": overlap, "burst": burst, "q": q,
            "quiet": quiet_len * hop,
            "cand": {
                "t_sec": round(cs * hop, 3),
                "kind": "overlap_while_agent_talking",
                "durations": {"overlap_sec": round(measured, 3)},
                "agent_reaction": {
                    "went_silent_within_search": q is not None,
                    "after_sec": (round(max(0, _trim_back(agent_ov, q, cs) - cs) * hop, 3)
                                  if q is not None else None),
                    "search_window_sec": cfg.max_search_sec,
                },
                "_salience": measured,
            },
        })
    # Keep only the onsets a listener would call a problem:
    #  * a blip under min_burst_sec is not speech;
    #  * a short burst (up to overyield_max_sec) the agent STOPPED for within
    #    yield_ok_sec is an over-yield and stays;
    #  * a burst the agent stops for, but slower than yield_ok_sec (up to
    #    slow_yield_max_sec), is a SLOW YIELD and stays whatever its length: an
    #    agent stopping is evidence the caller tried to interrupt;
    #  * overlap under min_overlap_sec is not a talk-over;
    #  * a short burst the agent talks on through is a backchannel and is not
    #    listed. A brief burst the agent never yields to can also be a quiet
    #    interruption; no cue tried separates the two (see METHODOLOGY.md,
    #    "what scan misses"), so it stays a miss;
    #  * a longer cut-in the agent yields to within yield_ok_sec is the barge-in
    #    working.
    for p in pending:
        short = p["burst"] <= scan_cfg.backchannel_max_sec
        after = None if p["q"] is None else (p["q"] - p["cs"]) * hop
        fast = after is not None and after <= scan_cfg.yield_ok_sec
        slow = (after is not None and scan_cfg.yield_ok_sec < after
                <= scan_cfg.slow_yield_max_sec
                and p["quiet"] >= scan_cfg.slow_yield_min_quiet_sec)
        if p["burst"] < scan_cfg.min_burst_sec - 1e-9:
            keep = False                     # a blip, not speech
        elif p["burst"] <= scan_cfg.overyield_max_sec and fast and p["overlap"] >= scan_cfg.min_burst_sec - 1e-9:
            keep = True                      # agent over-yielded to a short burst
        elif slow:
            keep = True                      # slow yield, whatever the burst length
        elif p["overlap"] < scan_cfg.min_overlap_sec - 1e-9:
            keep = False
        elif short:
            keep = False                     # a backchannel
        else:
            keep = not fast                  # a real cut-in the agent yielded to is fine
        p["keep"] = keep
        # Over the agent, which talked on, and too short to call: an "mm-hm"
        # or a "stop". Reported as a note, never counted.
        p["cand"]["_short"] = (not keep and not fast and short and
                               p["overlap"] >= scan_cfg.min_overlap_sec - 1e-9)
    # One cut-in, one incident. A caller who pauses for less than a turn end
    # ("Stop, wait, I did not agree") while the agent talks on is still in the
    # same turn, so its bursts are one interruption, dated from the first.
    turns: List[List[dict]] = []
    for p in pending:
        prev = turns[-1][-1] if turns else None
        if (prev is not None and p["cs"] - 1 - prev["last"] < silence_frames
                and all(agent_br[prev["cs"]:p["cs"]])
                and scan_cfg.merge_sec > 0):
            turns[-1].append(p)
        else:
            turns.append([p])
    for turn in turns:
        while (len(turn) > 1 and any(p["keep"] for p in turn[1:])
               and (typing(turn[0]["cs"])
                    or (not turn[0]["keep"]
                        and (turn[1]["cs"] - 1 - turn[0]["last"]) * hop
                        > scan_cfg.comma_pause_sec + 1e-9))):
            p = turn.pop(0)
            p["cand"]["listed"] = False
            unlisted.append(p["cand"])
        if not any(p["keep"] for p in turn):
            # Not listed, but kept as evidence: an agent that yielded promptly
            # or held through a backchannel is what the cloud turn verdicts
            # (should_yield / should_hold) judge on.
            for p in turn:
                p["cand"]["listed"] = False
                unlisted.append(p["cand"])
            continue
        head = turn[0]
        if len(turn) > 1:
            end = min(head["overlap_end"], turn[-1]["last"] + 1)
            both = sum(1 for k in range(head["cs"], end)
                       if caller_br[k] and agent_br[k]) * hop
            head["cand"]["durations"]["overlap_sec"] = round(both, 3)
            head["cand"]["_salience"] = both
        candidates.append(head["cand"])

    # 2. the agent started a fresh utterance while the caller was active.
    for a_start, a_end in overlap_agent_runs:
        if a_start == 0:
            continue
        # An agent that comes in during a caller pause of at most
        # burst_bridge_sec, inside a turn the caller then resumes, started over
        # the caller just the same (the mirror of the caller-resume rule in
        # block 1, which leaves this moment to this block).
        in_pause = not caller[a_start] and caller_br[a_start]
        if not caller[a_start] and not in_pause:
            continue
        # A run that starts within burst_bridge_sec of the agent's previous
        # run is the same utterance going on after a pause, not a fresh start.
        j = a_start - 1
        while j >= 0 and not agent_ov[j]:
            j -= 1
        if j >= 0 and a_start - 1 - j <= bridge_frames:
            continue
        k = a_start
        if in_pause:
            while k < n and caller_br[k] and agent_br[k]:
                k += 1
        else:
            while k < n and caller_ov[k] and agent_ov[k]:
                k += 1
        overlap = (k - a_start) * hop
        if overlap < scan_cfg.min_overlap_sec - 1e-9:
            continue
        # The overlap REPORTED runs on the bridged tracks, so a breath or a
        # comma pause on either side does not cut the measurement short; the
        # continuous stretch above stays the listing feature.
        kb = a_start
        while kb < n and caller_br[kb] and agent_br[kb]:
            kb += 1
        measured_ts = (kb - a_start) * hop
        # The caller run the agent came in on: the one active at a_start, or,
        # in a pause, the one that paused.
        ref = a_start
        while ref > 0 and not caller[ref]:
            ref -= 1
        # A short caller burst the agent started over is a backchannel, not a
        # caller holding the floor.
        for cs, ce in caller_runs:
            if cs <= ref < ce:
                if not any(agent[j] for j in range(max(0, cs - lookback), cs + 1)):
                    break  # the caller opened the turn: not an interjection
                b_end, gap_f = a_start, 0
                for q_ in range(cs, n):
                    if caller_ov[q_]:
                        b_end, gap_f = q_, 0
                    else:
                        gap_f += 1
                        if gap_f > bridge_frames:
                            break
                if (b_end + 1 - cs) * hop <= scan_cfg.backchannel_max_sec:
                    overlap = -1.0
                break
        if overlap < 0:
            continue
        # How much longer the caller kept the floor after the agent came in.
        te = None
        # (in a pause, the turn goes on in the run the caller resumes with)
        ref_te = next((cs for cs, _ in caller_runs if cs >= a_start), ref) if in_pause else ref
        for cs, ce in caller_runs:
            if cs <= ref_te < ce:
                nxt = next((s for s, _ in caller_runs if s >= ce), None)
                if nxt is None or nxt - ce >= silence_frames:
                    te = ce
                break
        candidates.append({
            "t_sec": round(a_start * hop, 3),
            "kind": "agent_start_during_caller",
            "durations": {
                "overlap_sec": round(measured_ts, 3),
                "caller_kept_talking_sec": (
                    round(max(0, te - a_start) * hop, 3)
                    if te is not None else None
                ),
            },
            "agent_reaction": None,
            "_salience": overlap,
        })

    # 3. the caller finished a turn and the agent's next utterance came late.
    for w in response_waits(caller, agent, caller_ov, agent_ov, caller_runs,
                            agent_runs, silence_frames=silence_frames,
                            proximity_frames=proximity_frames,
                            backchannel_max_sec=scan_cfg.backchannel_max_sec,
                            hop=hop):
        # The listing decision reads the padded start; the reported gap is
        # measured from the last frame of energy.
        if w["padded_frames"] * hop < min_gap_sec:
            continue
        candidates.append({
            "t_sec": round(w["turn_end"] * hop, 3),
            "kind": "long_response_gap",
            "durations": {"gap_sec": round(w["frames"] * hop, 3)},
            "agent_reaction": {
                "next_agent_onset_sec": (round(w["next_agent"] * hop, 3)
                                         if w["next_agent"] is not None else None),
            },
            "_salience": w["frames"] * hop,
        })

    # 4. the agent went quiet mid-run with no caller energy anywhere nearby
    #    (no barge-in, no caller-driven handoff explains the drop). Pure
    #    timing: an active agent run ends, stays quiet for at least
    #    yield_hangover_sec (a real stop, not a brief mid-sentence breath),
    #    and the caller track shows zero activity within caller_proximity_sec
    #    of that stop on either side.
    for idx, (a_start, a_end) in enumerate(agent_runs):
        if a_end >= n:
            continue  # agent still talking at end of recording
        next_agent = (agent_runs[idx + 1][0]
                      if idx + 1 < len(agent_runs) else None)
        # Silence is when NEITHER party is speaking. This measured the gap
        # from one agent run to the next and called the whole of it trailing
        # silence, even when the caller was talking through it -- which is
        # precisely when the agent is right to be quiet, because it is
        # listening. On the scripted clips that one confusion produced every
        # remaining false positive: the agent's greeting ends, the caller
        # starts 0.7 s later, and a gap the caller spent speaking was
        # published as five seconds of dead air.
        next_caller = next((k for k in range(a_end, n) if caller[k]), None)
        ends = [x for x in (next_agent, next_caller) if x is not None]
        # Nothing follows on either track: the silence runs to the end of the
        # tape. That is not the same evidence as a silence somebody sat
        # through and then broke -- we cannot tell a call that died from a
        # call that ended and kept recording. The candidate still stands (an
        # agent that trails off and never returns is exactly the failure this
        # check exists for), but it is marked unbounded, and severity refuses
        # to call an unbounded tail critical on duration alone. Scored the
        # other way it was reliably the LOUDEST finding on a clean call: the
        # silent-listen baseline in hotato-recordings, recorded to contain no
        # event at all, came back CRITICAL on 10.12 s of post-call tape.
        bounded = bool(ends)
        silence_end = min(ends) if ends else n
        trailing = silence_end - a_end
        if trailing < gap_frames:
            # A stop is dead air when the caller waited, not when the voice
            # took a breath. This floor was yield_hangover_sec (0.20 s), the
            # bar for "the agent yielded" borrowed for a different question,
            # so every sentence boundary in TTS output was published as an
            # incident and buried the real ones. It is the scanner's own
            # reportable-gap minimum now -- the same bar long_response_gap
            # already uses, and the bar the mono path always used.
            continue
        if not bounded and trailing * hop < scan_cfg.unbounded_tail_min_sec:
            continue  # recorders keep rolling after a call ends; not dead air
        lo = max(0, a_end - proximity_frames)
        hi = min(n, a_end + proximity_frames)
        caller_nearby = any(caller[k] for k in range(lo, hi))
        if caller_nearby:
            continue  # caller energy nearby explains the drop
        a_end_t = _trim_back(agent_ov, a_end, a_start)
        trailing = silence_end - a_end_t
        candidates.append({
            "t_sec": round(a_end_t * hop, 3),
            "kind": "agent_stop_no_caller",
            "durations": {
                "trailing_silence_sec": round(trailing * hop, 3),
                "silence_bounded": bounded,
                "caller_proximity_sec": cfg.caller_proximity_sec,
            },
            "agent_reaction": None,
            "_salience": trailing * hop,
        })

    # 5. echo-correlated caller activity: the caller channel is carrying a
    #    lag-shifted copy of the agent's OWN audio (leaked TTS), not independent
    #    speech. Computed on the same RMS envelopes: a whole-call coherence finds
    #    the echo lag, then each caller run is scored locally at that lag. Runs
    #    above the coherence threshold are flagged so a "barge-in" that is really
    #    the agent hearing itself is not mistaken for a real caller event.
    if overlap_derivable and rms_c is not None and rms_a is not None:
        from .echo import DEFAULT_COHERENCE_THRESHOLD, echo_signal, window_cosine
        echo = echo_signal(rms_c[:n], rms_a[:n], hop)
        if echo["echo_suspected"]:
            lag_frames = int(round(echo["lag_sec"] / hop))
            for cs, ce in caller_runs:
                coh = window_cosine(rms_c, rms_a, cs, ce, lag_frames)
                if coh < DEFAULT_COHERENCE_THRESHOLD:
                    continue
                candidates.append({
                    "t_sec": round(cs * hop, 3),
                    "kind": ECHO_CORRELATED_KIND,
                    "durations": {
                        "activity_sec": round((ce - cs) * hop, 3),
                        "lag_sec": echo["lag_sec"],
                    },
                    "agent_reaction": {
                        "coherence": round(coh, 3),
                        "echo_suspected": True,
                    },
                    "_salience": coh,
                })

    # One incident per event: a talk-over onset and the agent restarting over the
    # same caller burst are the same moment, so overlap-kind candidates within
    # merge_sec of a stronger one are dropped.
    ov_kinds = ("overlap_while_agent_talking", "agent_start_during_caller")
    ov = sorted((c for c in candidates if c["kind"] in ov_kinds),
                key=lambda c: -c["_salience"])
    kept_ov = []
    for c in ov:
        if all(abs(c["t_sec"] - k["t_sec"]) > scan_cfg.merge_sec for k in kept_ov):
            kept_ov.append(c)
    drop = {id(c) for c in ov} - {id(c) for c in kept_ov}
    candidates = [c for c in candidates if id(c) not in drop]

    # Two-level ranking, identical to analyze.py's ``_sort_key``: every non-echo
    # talk-over/gap candidate first (by descending salience), then all echo
    # caveats -- because ``_salience`` carries SECONDS for overlap/gap kinds but a
    # 0..1 COHERENCE for echo_correlated_activity, and mixing the two scales in a
    # single numeric sort buries a genuine sub-second barge-in under a
    # high-coherence echo. ``kind == ECHO_CORRELATED_KIND`` is the primary key so
    # an echo caveat always sorts strictly beneath every real event regardless of
    # its coherence value, matching this module's own docstring promise ("so a
    # barge-in that is really the agent hearing itself is not mistaken for a real
    # caller event").
    candidates.sort(
        key=lambda c: (
            c["kind"] == ECHO_CORRELATED_KIND,
            -c["_salience"],
            c["t_sec"],
            c["kind"],
        )
    )
    # Unlisted evidence: drop what a listed incident already covers, and keep
    # one per moment.
    listed_ov = [c for c in candidates if c["kind"] in ov_kinds]
    unlisted = [u for u in unlisted
                if all(abs(u["t_sec"] - k["t_sec"]) > scan_cfg.merge_sec for k in listed_ov)]
    unlisted.sort(key=lambda c: (-c["_salience"], c["t_sec"]))
    kept_u: List[Dict[str, Any]] = []
    for u in unlisted:
        if all(abs(u["t_sec"] - k["t_sec"]) > scan_cfg.merge_sec for k in kept_u):
            kept_u.append(u)
    unlisted = sorted(kept_u, key=lambda c: c["t_sec"])
    short_overlaps = [
        {"t_sec": u["t_sec"], "overlap_sec": u["durations"]["overlap_sec"]}
        for u in unlisted if u.get("_short")]
    from . import incident_actions as _rule
    from .autopsy import echo_covered

    rows = candidates + unlisted
    covered = echo_covered(rows)
    for n, c in enumerate(rows):
        del c["_salience"]
        c.pop("_short", None)
        if n in covered:
            c["echo_covered"] = True
        c["eligible_actions"] = _rule.eligible_actions_json(
            _rule.normalize(c, two_channel=bool(overlap_derivable)))

    return {
        "tool": "hotato",
        "kind": "scan",
        "schema_version": "1",
        "source": source,
        "sample_rate": sample_rate,
        "duration_sec": round(duration_sec, 3),
        "hop_sec": hop,
        "note": (SCAN_NOTE if any(c["eligible_actions"] for c in candidates) else
                 "Candidates are timing events. No pinnable barge-in or talk-over was found."),
        "config": {
            "min_gap_sec": min_gap_sec,
            "search_window_sec": cfg.max_search_sec,
        },
        "total_candidates": len(candidates),
        "candidates": candidates,
        # Moments the scan saw but does not list (a prompt yield, a held
        # backchannel), each marked "listed": false. Not counted in
        # total_candidates; the hosted turn verdicts read them.
        "unlisted": unlisted,
        "short_overlaps": short_overlaps,
    }


def signal_lines(result: dict) -> List[str]:
    """What every text surface prints about the recording itself, one string a
    line: each ``signal_check`` fault, then the short overlaps not counted."""
    lines = [f"WARNING: {f['message']}" for f in
             (result.get("signal_check") or {}).get("faults") or []]
    note = short_overlap_note(result.get("short_overlaps") or [])
    return lines + ([f"note: {note}"] if note else [])


def short_overlap_note(rows: List[dict], shown: int = 5) -> Optional[str]:
    """One sentence for caller sounds over the agent too short to count, or
    None. Energy is not intent: neither "an interruption" nor "none"."""
    if not rows:
        return None
    first = rows[:shown]
    sizes = ", ".join(f"{r['overlap_sec']:.2f} s" for r in first)
    times = ", ".join(f"{r['t_sec']:.2f} s" for r in first)
    more = f" and {len(rows) - shown} more" if len(rows) > shown else ""
    one = len(rows) == 1
    return (f"{len(rows)} short overlap{'' if one else 's'} ({sizes}{more}) not "
            f"counted: {'' if one else 'each '}could be an \"mm-hm\" or a "
            f"\"stop\"; listen at {times}")


def activity_tracks(
    path: str,
    *,
    caller_channel: int = 0,
    agent_channel: int = 1,
    cfg: Optional[ScoreConfig] = None,
    scan_cfg: Optional[ScanConfig] = None,
    trimmed: bool = False,
    bridged: bool = False,
) -> Tuple[List[bool], List[bool], float, int, float]:
    """The exact per-frame caller/agent VAD activity tracks ``scan_recording``
    walks, for callers that also need to DRAW the tracks (a per-moment timeline)
    rather than just list candidates.

    Returns ``(caller_active, agent_active, hop_sec, sample_rate, duration_sec)``
    with the two boolean tracks trimmed to a common length. Same windowed pass,
    same ``energy_vad``, so the tracks line up frame-for-frame with the
    candidates ``scan_recording`` emits for the same file and config.

    ``trimmed=True`` returns the tracks without the VAD's tail pad instead: the
    ones ``scan_tracks`` measures an overlap DURATION on, so a talk-over band
    drawn where both are active is the scanner's ``overlap_sec``, frame for frame.

    ``bridged=True`` (with ``trimmed``) also fills pauses of at most
    ``burst_bridge_sec`` on each track, the tracks the REPORTED overlap is
    measured on, so a band drawn where both are active matches ``overlap_sec``
    across a comma pause.
    """
    if cfg is None:
        cfg = ScoreConfig()
    if scan_cfg is None:
        scan_cfg = ScanConfig()
    rms_c, rms_a, hop, sample_rate, duration = windowed_frame_rms(
        path, caller_channel, agent_channel, cfg.frame_ms, cfg.hop_ms
    )
    tracks = voice_tracks(rms_c, rms_a, hop, cfg, scan_cfg)
    caller = tracks.caller.active_trimmed if trimmed else tracks.caller.active
    agent = tracks.agent.active_trimmed if trimmed else tracks.agent.active
    if trimmed and bridged:
        bridge_frames = max(1, int(round(scan_cfg.burst_bridge_sec / hop)))
        caller = _bridged(caller, bridge_frames)
        agent = _bridged(agent, bridge_frames)
    n = min(len(caller), len(agent))
    return caller[:n], agent[:n], hop, sample_rate, duration


def candidate_detail(c: dict) -> str:
    """The one-line timing detail for a scan candidate: its durations plus the
    ``agent_reaction`` narrative, per kind. Shared by ``hotato scan`` and
    ``hotato investigate`` so one candidate never reads two different ways.
    Timing facts only -- never an intent claim (see ``SCAN_NOTE``)."""
    d = c["durations"]
    kind = c["kind"]
    if kind == "overlap_while_agent_talking":
        r = c.get("agent_reaction") or {}
        if r.get("went_silent_within_search"):
            tail = f"agent went silent after {r['after_sec']:.2f}s"
        else:
            tail = (f"agent did not go silent within "
                    f"{float(r.get('search_window_sec', 0.0)):.1f}s")
        return f"overlap={d['overlap_sec']:.2f}s  {tail}"
    if kind == "agent_start_during_caller":
        detail = f"overlap={d['overlap_sec']:.2f}s"
        if d.get("caller_kept_talking_sec") is not None:
            detail += (f"  caller kept talking "
                       f"{d['caller_kept_talking_sec']:.2f}s")
        return detail
    if kind == "long_response_gap":
        detail = f"gap={d['gap_sec']:.2f}s"
        nxt = (c.get("agent_reaction") or {}).get("next_agent_onset_sec")
        detail += (f"  next agent onset {nxt:.2f}s" if nxt is not None
                   else "  no agent onset before the end of the recording")
        return detail
    if kind == ECHO_CORRELATED_KIND:
        coh = (c.get("agent_reaction") or {}).get("coherence")
        return (f"WARNING likely agent echo: coherence={coh:.2f} at lag "
                f"{d['lag_sec']:.2f}s  (caller channel looks like leaked TTS; "
                f"a yield here may be the agent hearing itself)")
    return (f"trailing silence={d['trailing_silence_sec']:.2f}s  "
            f"no caller energy within {d['caller_proximity_sec']:.2f}s")


def candidate_plain_english(c: dict) -> str:
    """One plain-English sentence describing a candidate's caught timing, built
    only from numbers already measured. Addressee framing -- who held the floor,
    never who spoke -- and never an intent claim: the same functional boundary
    as the rest of scan (energy is not intent)."""
    d = c["durations"]
    kind = c["kind"]
    if kind == "overlap_while_agent_talking":
        r = c.get("agent_reaction") or {}
        over = d["overlap_sec"]
        if r.get("went_silent_within_search"):
            return ("the caller took the floor and the agent kept talking over "
                    f"them for {over:.2f} s before going quiet")
        win = float(r.get("search_window_sec", 0.0))
        return ("the caller took the floor and the agent kept talking over "
                f"them for {over:.2f} s without going quiet within {win:.1f} s")
    if kind == "agent_start_during_caller":
        return ("the agent started talking while the caller still had the "
                f"floor, overlapping them for {d['overlap_sec']:.2f} s")
    if kind == "long_response_gap":
        return ("the caller finished and waited "
                f"{d['gap_sec']:.2f} s of dead air before the agent responded")
    if kind == ECHO_CORRELATED_KIND:
        return ("the caller channel looks like a lag-shifted copy of the "
                "agent's own audio, so this may be leaked TTS, not a caller")
    return (f"the agent went quiet for {d['trailing_silence_sec']:.2f} s with "
            "no caller energy nearby")


def _line(i: int, c: dict) -> str:
    label = c["kind"]
    if label == "overlap_while_agent_talking":
        stopped = (c.get("agent_reaction") or {}).get("went_silent_within_search")
        label = ("Stopped after the caller cut in (barge-in)" if stopped
                 else "Did not stop when interrupted (barge-in)")
    elif label == "agent_start_during_caller":
        label = "Started before the caller finished (talk-over)"
    return (f"  [{i:>2}] t={c['t_sec']:.2f}s  {label:<28} "
            f"{candidate_detail(c)}")


def render_text(scan: dict, top: int = DEFAULT_TOP) -> str:
    total = scan["total_candidates"]
    shown = scan["candidates"] if top <= 0 else scan["candidates"][:top]
    lines = [
        f"hotato scan: {scan['source']}  ({scan['duration_sec']:.1f}s, "
        f"{total} candidate moment{'s' if total != 1 else ''})",
        visible_note(scan["note"], shown),
    ]
    cm = scan.get("channel_mapping")
    if cm:
        from . import channels as _channels

        if _channels.mapping_needs_line(cm):
            lines.append(_channels.mapping_line(cm))
        if (cm.get("swap_check") or {}).get("suspected"):
            lines.append(f"  WARNING: {cm['swap_check']['reason']}")
    lines += [f"  {line}" for line in signal_lines(scan)]
    if total == 0 and not (scan.get("signal_check") or {}).get("judged", True):
        lines.append("  no candidate moments found, but this call was not "
                     "judged: do not read it as clean")
        return "\n".join(lines)
    if total == 0:
        lines.append("  no candidate moments found (no overlap onsets, no "
                     f"response gaps over {scan['config']['min_gap_sec']:.1f}s)")
        return "\n".join(lines)
    if len(shown) < total:
        lines.append(f"showing {len(shown)} of {total} by salience (longest "
                     "overlap or gap first); --top 0 shows all")
    from . import incident_actions as _rule

    for i, c in enumerate(shown, 1):
        lines.append(_line(i, c))
        inc = _rule.normalize(c)
        if not _rule.eligible_actions(inc):
            lines.append("        " + _rule.not_pinnable_line(inc))
    return "\n".join(lines)

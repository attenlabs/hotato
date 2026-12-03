#!/usr/bin/env python3
"""Voice every bundled example clip: one command regenerates all of them.

    python examples/speech/voice_clips.py --synth   # TTS -> stems -> every clip
    python examples/speech/voice_clips.py           # committed stems -> every clip

``--synth`` speaks each line in ``lines.json`` with Kokoro-82M (``pip install
kokoro numpy scipy``; the weights come from Hugging Face on first use), fits it
to its segment of the scenario's ``reference_render`` and writes one mono 16-bit
stem per segment under ``stems/<scenario id>/``. Without ``--synth`` only the
placement step runs; it is stdlib-only and byte-deterministic (it is the same
``build_scenario`` that ``examples/render_examples.py`` and the test suite use).

Clips written (file names, sample rates, channel layout and durations unchanged):
  examples/{audio,funnel-demo/audio,full-duplex/audio,autopsy/audio}/<id>.{example,caller}.wav
  src/hotato/data/audio/<id>.example.wav          (the bundled barge-in battery)
  src/hotato/data/demo/failing/audio/fd-01-missed-interruption.example.wav (copy)
  corpus/examples/sample-contribution.example.wav

Fitting rules (synth only): leading and trailing silence is trimmed so speech
starts on the segment start; pauses inside a line are shortened to at most
PAUSE_MAX_SEC so the energy VAD reads one unbroken turn, as before; a ``fill``
line is re-spoken at a Kokoro speed that brings it close to the segment length
and the small remainder is absorbed by resampling; a ``cut`` line runs past the
segment and is cut off at the segment end with a short fade, because that
speaker is interrupted or stops there.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLES = os.path.dirname(HERE)
REPO = os.path.dirname(EXAMPLES)
STEMS = os.path.join(HERE, "stems")
LINES = os.path.join(HERE, "lines.json")

EXAMPLE_SETS = [
    (os.path.join(EXAMPLES, "scenarios"), os.path.join(EXAMPLES, "audio")),
    (os.path.join(EXAMPLES, "funnel-demo", "scenarios"), os.path.join(EXAMPLES, "funnel-demo", "audio")),
    (os.path.join(EXAMPLES, "full-duplex", "scenarios"), os.path.join(EXAMPLES, "full-duplex", "audio")),
    (os.path.join(EXAMPLES, "autopsy", "scenarios"), os.path.join(EXAMPLES, "autopsy", "audio")),
]
BUNDLED = (os.path.join(REPO, "src", "hotato", "data", "scenarios"),
           os.path.join(REPO, "src", "hotato", "data", "audio"))
SAMPLE = os.path.join(REPO, "corpus", "examples", "sample-contribution.json")
DEMO_COPY = (os.path.join(EXAMPLES, "funnel-demo", "audio", "fd-01-missed-interruption.example.wav"),
             os.path.join(REPO, "src", "hotato", "data", "demo", "failing", "audio",
                          "fd-01-missed-interruption.example.wav"))

TTS_RATE = 24000          # Kokoro's native output rate
PAUSE_MAX_SEC = 0.08      # longest pause kept inside one line
GAP_REL_DB = -40.0        # a 10 ms frame this far below the line's loudest frame is a pause
GAP_REL_DB_CONTINUOUS = -34.0
STEM_RMS_DBFS = -14.0     # every stem is levelled to this active RMS, then soft-limited:
LIMIT = 0.95              # the level of a loud phone line, so an SNR stress test adds noise
                          # to speech at about the level the earlier noise renders had
SPEED_MIN, SPEED_MAX = 0.8, 1.35  # Kokoro speed range for a line of three words or more
MAX_RESAMPLE = 1.12                # at most about two semitones of pitch shift
SPEED_MAX_SHORT = 2.2             # one- and two-word lines ("Mhm.", "Got it.") may be spoken faster


def _renderer():
    spec = importlib.util.spec_from_file_location("hotato_render_examples",
                                                  os.path.join(EXAMPLES, "render_examples.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _scenario_files():
    """id -> scenario JSON path, for every scenario that carries a reference_render."""
    out = {}
    dirs = [d for d, _ in EXAMPLE_SETS] + [BUNDLED[0]]
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, "*.json"))):
            if os.path.basename(p) == "manifest.json":
                continue
            with open(p, encoding="utf-8") as fh:
                sc = json.load(fh)
            out[sc["id"]] = p
    return out


# ---------------------------------------------------------------- synthesis
def _synth_all(lines, only=None):
    os.environ.setdefault("HF_HUB_OFFLINE", "1" if _kokoro_cached() else "0")
    import numpy as np
    from kokoro import KPipeline
    from scipy.signal import butter, resample_poly, sosfiltfilt

    pipe = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M")
    voices = lines["voices"]
    files = _scenario_files()

    def speak(text, voice, speed):
        parts = [r.audio.numpy() for r in pipe(text, voice=voice, speed=speed)]
        return np.concatenate(parts).astype(np.float64)

    def frames_db(a):
        hop = TTS_RATE // 100
        n = len(a) // hop
        fr = a[: n * hop].reshape(n, hop)
        rms = np.sqrt((fr ** 2).mean(axis=1) + 1e-12)
        return 20 * np.log10(rms / rms.max()), hop

    def tighten(a, pause_max=PAUSE_MAX_SEC, gap_db=GAP_REL_DB):
        """Trim edge silence and shorten inner pauses to ``pause_max``."""
        db, hop = frames_db(a)
        loud = db > gap_db
        idx = np.flatnonzero(loud)
        first, last = idx[0], idx[-1]
        keep = []
        max_quiet = int(round(pause_max * 100))
        i = first
        while i <= last:
            if loud[i]:
                keep.append(i)
                i += 1
                continue
            j = i
            while j <= last and not loud[j]:
                j += 1
            run = list(range(i, j))
            if len(run) > max_quiet:
                h = max_quiet // 2
                run = run[:h] + run[len(run) - (max_quiet - h):]
            keep.extend(run)
            i = j
        out = np.concatenate([a[k * hop:(k + 1) * hop] for k in keep])
        return out

    def fade(a, rate, sec_in=0.003, sec_out=0.003):
        a = a.copy()
        ni, no = max(1, int(sec_in * rate)), max(1, int(sec_out * rate))
        a[:ni] *= np.linspace(0.0, 1.0, ni)
        a[-no:] *= np.linspace(1.0, 0.0, no)
        return a

    report = []
    for sid, entry in lines["scenarios"].items():
        if only and sid not in only:
            continue
        with open(files[sid], encoding="utf-8") as fh:
            sc = json.load(fh)
        sr = int(sc["sample_rate"])
        rr = sc["reference_render"]
        # A continuous render promises one unbroken run per segment (its VAD
        # boundaries equal the segment boundaries even with no hangover), so
        # its lines keep no pause at all, measured against a stricter floor.
        tight = ({"pause_max": 0.0, "gap_db": GAP_REL_DB_CONTINUOUS}
                 if rr.get("continuous") else {})
        outdir = os.path.join(STEMS, sid)
        if os.path.isdir(outdir):
            shutil.rmtree(outdir)
        os.makedirs(outdir)
        for channel in ("agent", "caller"):
            segs = rr.get(f"{channel}_segments_sec", [])
            specs = entry.get(channel, [])
            if len(specs) != len(segs):
                raise SystemExit(f"{sid}/{channel}: {len(specs)} lines for {len(segs)} segments")
            for k, ((s, e), spec) in enumerate(zip(segs, specs)):
                target = int(round((e - s) * TTS_RATE))
                speed = float(spec.get("speed", 1.0))
                top = SPEED_MAX_SHORT if len(spec["text"].split()) <= 2 else SPEED_MAX
                a = tighten(speak(spec["text"], voices[channel], speed), **tight)
                natural = len(a) / TTS_RATE
                if spec["fit"] == "fill":
                    for _ in range(4):
                        ratio = len(a) / target
                        if abs(ratio - 1.0) <= 0.03:
                            break
                        new = min(top, max(SPEED_MIN, speed * ratio))
                        if abs(new - speed) < 1e-3:
                            break
                        speed = new
                        a = tighten(speak(spec["text"], voices[channel], speed), **tight)
                    stretch = len(a) / target
                    if stretch > MAX_RESAMPLE:
                        # Still too long at the fastest speed (a one-word
                        # backchannel in a 0.25 s window): resample by at most
                        # MAX_RESAMPLE, then let the trailing decay fade out.
                        stretch = MAX_RESAMPLE
                    n_fit = max(target, int(round(len(a) / stretch)))
                    x = np.linspace(0, len(a) - 1, n_fit)
                    a = np.interp(x, np.arange(len(a)), a)
                    if n_fit > target:
                        a = fade(a[:target], TTS_RATE, sec_out=0.04)
                else:
                    stretch = 1.0
                    if len(a) < target:
                        raise SystemExit(f"{sid}/{channel}{k}: cut line is only {len(a)/TTS_RATE:.2f}s "
                                         f"for a {target/TTS_RATE:.2f}s segment; lengthen the text")
                    a = a[:target]
                    a = fade(a, TTS_RATE, sec_out=0.005)
                a = fade(a, TTS_RATE)
                y = resample_poly(a, 2, 3) if sr == 16000 else resample_poly(a, 1, 3)
                if entry.get("band") == "telephone":
                    sos = butter(4, [300, 3400], btype="bandpass", fs=sr, output="sos")
                    y = sosfiltfilt(sos, y)
                n_target = int((e - s) * sr)
                y = y[:n_target]
                db = 20 * np.log10(np.sqrt(np.mean(y[np.abs(y) > 1e-4] ** 2)) + 1e-12)
                y = y * 10 ** ((STEM_RMS_DBFS - db) / 20)
                y = LIMIT * np.tanh(y / LIMIT)
                pcm = np.round(np.clip(y, -1, 1) * 32767).astype("<i2")
                path = os.path.join(outdir, f"{channel}{k}.wav")
                with wave.open(path, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes(pcm.tobytes())
                report.append((sid, f"{channel}{k}", spec["fit"], round(e - s, 2),
                               round(natural, 2), round(speed, 3), round(stretch, 3)))
                print(f"  {sid:34s} {channel}{k} {spec['fit']:4s} seg={e - s:5.2f}s "
                      f"natural={natural:5.2f}s speed={speed:.3f} resample={stretch:.3f}", flush=True)
    return report


def _kokoro_cached():
    home = os.environ.get("HF_HOME", os.path.join(os.path.expanduser("~"), ".cache", "huggingface"))
    return os.path.isdir(os.path.join(home, "hub", "models--hexgrad--Kokoro-82M"))


# ---------------------------------------------------------------- placement
def _place_all(lines):
    rx = _renderer()
    written = 0
    for scen_dir, audio_dir in EXAMPLE_SETS:
        written += 2 * len(rx.render_set(scen_dir, audio_dir, write_manifest=True))
    scen_dir, audio_dir = BUNDLED
    for p in sorted(glob.glob(os.path.join(scen_dir, "*.json"))):
        if os.path.basename(p) == "manifest.json":
            continue
        with open(p, encoding="utf-8") as fh:
            sc = json.load(fh)
        sr, caller, agent = rx.build_scenario(sc)
        rx.write_wav(os.path.join(audio_dir, sc["id"] + ".example.wav"), sr, [caller, agent])
        written += 1
    with open(SAMPLE, encoding="utf-8") as fh:
        sc = json.load(fh)
    sr, caller, agent = rx.build_scenario(sc, stems_id=lines["aliases"][sc["id"]])
    rx.write_wav(os.path.join(os.path.dirname(SAMPLE), sc["audio"]), sr, [caller, agent])
    written += 1
    shutil.copyfile(*DEMO_COPY)
    written += 1
    _pin_demo_copy()
    print(f"placed {written} clips")


def _pin_demo_copy():
    """Keep the demo copy's declared source digest equal to its source file."""
    p = os.path.join(REPO, "src", "hotato", "data", "demo", "failing", "scenarios",
                     "fd-01-missed-interruption.json")
    with open(DEMO_COPY[0], "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    with open(p, encoding="utf-8") as fh:
        text = fh.read()
    sc = json.loads(text)
    old = sc.get("provenance", {}).get("source_sha256")
    if old and old != digest:
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text.replace(old, digest))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--synth", action="store_true",
                    help="re-speak lines.json with Kokoro into stems/ before placing")
    ap.add_argument("--only", nargs="*", help="with --synth: only these scenario ids")
    args = ap.parse_args(argv)
    with open(LINES, encoding="utf-8") as fh:
        lines = json.load(fh)
    if args.synth:
        _synth_all(lines, only=set(args.only) if args.only else None)
    _place_all(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())

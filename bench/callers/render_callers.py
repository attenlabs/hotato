#!/usr/bin/env python3
"""Render the published caller set: one 16 kHz mono WAV per scripted caller turn.

The caller set is the fixed audio every bench run plays into every stack. It is
rendered once per caller-set version with an open TTS (Kokoro-82M, Apache-2.0)
and committed, so a run never depends on a TTS service: the bytes are the
contract and their sha256 values sit in ``v<N>/manifest.json``.

    python bench/callers/render_callers.py --out bench/callers/v1

Needs ``kokoro-onnx``, ``soundfile`` and ``ffmpeg``; the Kokoro files are
fetched once into the bench model cache (``bench/rig/models.py``, sha256-pinned).
The turn texts come from the battery (``hotato.leaderboard.battery``), and
``bench/run_bench.py`` refuses a caller set whose texts differ from it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "rig"))

from hotato.leaderboard import battery as _battery  # noqa: E402

CALLER_VOICE = "am_michael"
SAMPLE_RATE = 16000
TARGET_RMS_DBFS = -20.0


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


MAX_INNER_PAUSE_SEC = 0.2


def cap_pauses(samples, sr: int):
    """Shorten every pause inside a turn to MAX_INNER_PAUSE_SEC.

    A scripted turn is one caller turn: hotato's scorer merges caller activity
    closer than 0.35 s, so a longer comma pause would split it in two. Pauses
    the battery wants (the long-pause scenario) are separate turns already."""
    import numpy as np

    hop = int(0.01 * sr)
    n = len(samples) // hop
    if n == 0:
        return samples
    frames = samples[: n * hop].reshape(n, hop)
    quiet = np.sqrt(np.mean(frames ** 2, axis=1)) < 0.004
    keep = np.ones(n, dtype=bool)
    limit = int(MAX_INNER_PAUSE_SEC / 0.01)
    i = 0
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            if j - i > limit:
                keep[i + limit // 2: j - limit // 2] = False
            i = j
        else:
            i += 1
    return np.concatenate([frames[keep].reshape(-1), samples[n * hop:]])


def render(kokoro, text: str, out_path: str) -> float:
    import numpy as np
    import soundfile as sf

    samples, sr = kokoro.create(text, voice=CALLER_VOICE, speed=1.0, lang="en-us")
    samples = np.asarray(samples, dtype=np.float32)
    # trim leading/trailing near-silence so a turn's audio starts with speech
    active = np.flatnonzero(np.abs(samples) > 0.01)
    if active.size:
        samples = samples[max(0, active[0] - int(0.02 * sr)): active[-1] + int(0.05 * sr)]
    samples = cap_pauses(samples, sr)
    rms = float(np.sqrt(np.mean(samples ** 2))) or 1e-9
    samples = np.clip(samples * (10 ** (TARGET_RMS_DBFS / 20.0) / rms), -0.98, 0.98)
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.wav")
        sf.write(src, samples, sr, subtype="FLOAT")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", src, "-ac", "1",
                        "-ar", str(SAMPLE_RATE), "-sample_fmt", "s16", "-bitexact",
                        "-map_metadata", "-1", out_path], check=True)
    with wave.open(out_path, "rb") as w:
        return round(w.getnframes() / w.getframerate(), 3)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Render the bench caller set.")
    ap.add_argument("--out", required=True, help="caller-set directory, e.g. bench/callers/v1")
    args = ap.parse_args(argv)
    from importlib.metadata import version

    import kokoro_onnx
    import models

    model_path, voices_path = models.kokoro_files()
    kokoro = kokoro_onnx.Kokoro(model_path, voices_path)
    doc = _battery.battery()
    os.makedirs(args.out, exist_ok=True)
    turns = []
    for sc in doc["scenarios"]:
        for i, step in enumerate(sc["scenario"]["caller"]["script"]):
            rel = f"{sc['id']}/turn{i}.wav"
            path = os.path.join(args.out, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            dur = render(kokoro, step["say"], path)
            turns.append({"scenario": sc["id"], "turn": i, "text": step["say"],
                          "file": rel, "duration_sec": dur, "sha256": sha256_file(path)})
    manifest = {
        "schema": "hotato.bench.callers.v1",
        "version": os.path.basename(os.path.normpath(args.out)),
        "battery_id": doc["id"],
        "battery_version": doc["version"],
        "sample_rate": SAMPLE_RATE,
        "format": "wav pcm_s16le mono",
        "level_rms_dbfs": TARGET_RMS_DBFS,
        "tts": {"engine": "kokoro-onnx", "engine_version": version("kokoro-onnx"),
                "model_sha256": sha256_file(model_path), "voice": CALLER_VOICE,
                "license": "Apache-2.0"},
        "turns": turns,
    }
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
    print(f"wrote {len(turns)} caller turns to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

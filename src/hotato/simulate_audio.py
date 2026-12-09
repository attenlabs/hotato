"""``hotato.simulate_audio``: render a simulated caller to audio.

``hotato simulate SCENARIO --out DIR --audio`` turns each scripted run (the
:func:`hotato.simulate.render` result) into ``caller.wav`` plus a
``caller_audio.json`` provenance record in the run's folder:

1. VOICE. Each caller turn is spoken by the chosen engine
   (:mod:`hotato.simulate_voices`: ``tone`` from a bare install, ``piper`` or
   ``kokoro`` for real words, accents and languages) at the caller's speaking
   rate. A turn starts at its scripted time, or just after the caller's previous
   turn if the voice ran long, so the caller never overlaps itself; the actual
   start and end of every turn are recorded.
2. KEYPAD. ``persona.dtmf`` and ``persona.ivr`` presses render as ITU-T Q.23
   dual tones at their declared times.
3. BACKGROUND. ``persona.noise`` (or a known ``environment.noise`` label, see
   :data:`NOISE_LABELS`) mixes a noise bed at an SNR measured over the caller's
   active speech. ``kind: file`` loops real recordings from ``--noise-dir``
   (MUSAN, CC BY 4.0, fetched by ``corpus/noise/fetch_musan.py``; never
   vendored); the chosen file and its licence notice are recorded.
4. LINE. ``persona.channel`` (or ``environment.codec`` g711_ulaw / g711_alaw)
   applies gain, band limit, resampling, the G.711 codec, packet loss and
   clipping, in that order.

The default path is stdlib only and byte-deterministic: a fixed
``(scenario, seed)`` with the ``tone`` engine writes the same PCM every run
(``pcm_sha256`` in the record). Piper and Kokoro outputs are recorded by digest
but their engines do not promise bit-identical output. The optional
``--augment-backend audiomentations`` (MIT, ``pip install 'hotato[augment]'``)
renders the background stage with audiomentations instead.

Everything written here is SYNTHETIC caller audio: the record says
``origin: simulated`` and ``synthetic: true``. It is a stimulus for testing an
agent, never evidence about one.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
from typing import Any, Dict, List, Optional, Tuple

from . import scenario as _scn
from . import simulate as _sim
from . import simulate_channel as _ch
from . import simulate_voices as _voices
from .sim import persona as _persona

__all__ = [
    "AUDIO_KIND",
    "NOISE_LABELS",
    "CODEC_LABELS",
    "MUSAN_NOTICE",
    "CallerAudioRenderer",
    "render_caller_audio",
]

AUDIO_KIND = "hotato.caller-audio"
AUDIO_VERSION = 1
WAV_NAME = "caller.wav"
RECORD_NAME = "caller_audio.json"

# environment.noise label -> (noise kind, snr_db). ``clean`` renders no noise;
# a label not listed here is recorded as not rendered (never guessed).
NOISE_LABELS: Dict[str, Optional[Tuple[str, float]]] = {
    "clean": None,
    "quiet": None,
    "white": ("white", 20.0),
    "pink": ("pink", 15.0),
    "line_noise": ("white", 25.0),
    "hum": ("hum", 20.0),
    "office": ("pink", 15.0),
    "cafe": ("babble", 10.0),
    "restaurant": ("babble", 8.0),
    "babble": ("babble", 10.0),
    "street": ("brown", 5.0),
    "car": ("brown", 8.0),
    "wind": ("brown", 5.0),
}

# environment.codec label -> persona.channel equivalent.
CODEC_LABELS: Dict[str, Dict[str, Any]] = {
    "g711_ulaw": {"codec": "mulaw", "sample_rate": 8000, "band": "narrowband"},
    "g711_alaw": {"codec": "alaw", "sample_rate": 8000, "band": "narrowband"},
    "pcmu": {"codec": "mulaw", "sample_rate": 8000, "band": "narrowband"},
    "pcma": {"codec": "alaw", "sample_rate": 8000, "band": "narrowband"},
    "pstn": {"codec": "mulaw", "sample_rate": 8000, "band": "narrowband"},
    "wideband": {"sample_rate": 16000, "band": "wideband"},
}

MUSAN_NOTICE = (
    "Background noise from MUSAN: A Music, Speech, and Noise Corpus (Snyder, "
    "Chen and Povey, 2015, arXiv:1510.08484), https://www.openslr.org/17/, "
    "licensed CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). "
    "Changes: resampled, looped from a seeded offset, scaled to a target SNR "
    "and mixed under synthetic caller speech."
)

_INTER_TURN_SEC = 0.15
_TAIL_SEC = 0.5


def _seed32(*parts: Any) -> int:
    key = "|".join(str(p) for p in parts)
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16)


def _place(track: List[float], samples: List[float], start: int) -> None:
    end = start + len(samples)
    if end > len(track):
        track.extend([0.0] * (end - len(track)))
    for i, v in enumerate(samples):
        track[start + i] += v


def _noise_plan(persona: Dict[str, Any], env: Dict[str, Any]) -> Dict[str, Any]:
    if persona.get("noise"):
        n = persona["noise"]
        return {"source": "persona.noise", "kind": n["kind"],
                "snr_db": float(n.get("snr_db", 15.0)),
                "category": n.get("category"), "rendered": True}
    label = env.get("noise")
    if label is None:
        return {"source": None, "rendered": False}
    if label in NOISE_LABELS:
        spec = NOISE_LABELS[label]
        if spec is None:
            return {"source": f"environment.noise={label}", "rendered": False,
                    "reason": "clean"}
        return {"source": f"environment.noise={label}", "kind": spec[0],
                "snr_db": spec[1], "rendered": True}
    return {"source": f"environment.noise={label}", "rendered": False,
            "reason": f"no audio mapping for the label {label!r}; declare "
                      "persona.noise to render it"}


def _channel_plan(persona: Dict[str, Any], env: Dict[str, Any]) -> Dict[str, Any]:
    if persona.get("channel"):
        plan = dict(persona["channel"])
        plan["source"] = "persona.channel"
    elif env.get("codec") in CODEC_LABELS:
        plan = dict(CODEC_LABELS[env["codec"]])
        plan["source"] = f"environment.codec={env['codec']}"
    else:
        plan = {"source": None}
        if env.get("codec"):
            plan["note"] = (f"environment.codec {env['codec']!r} is not emulated; "
                            "the caller is rendered without a codec")
    if plan.get("codec") in ("mulaw", "alaw"):
        plan.setdefault("sample_rate", 8000)
        plan.setdefault("band", "narrowband")
    return plan


class CallerAudioRenderer:
    """Renders runs to audio, reusing one voice object per ``(engine, voice)``
    across runs (a Piper voice is staged once). Use as a context manager."""

    def __init__(self, *, engine: str = "tone", sample_rate: int = 16000,
                 noise_dir: Optional[str] = None,
                 piper_voices: Optional[str] = None, piper_command: str = "piper",
                 augment_backend: str = "builtin",
                 kokoro_module: Any = None, audiomentations_module: Any = None,
                 emotion: Optional[str] = None) -> None:
        self.emotion = emotion  # a delivery override from --persona (see hotato.sim.persona)
        if engine not in _voices.ENGINES:
            raise ValueError(f"--tts must be one of {list(_voices.ENGINES)}, got {engine!r}")
        if augment_backend not in ("builtin", "audiomentations"):
            raise ValueError("--augment-backend must be builtin or audiomentations")
        if sample_rate not in (8000, 16000, 24000, 48000):
            raise ValueError("--audio-rate must be 8000, 16000, 24000 or 48000")
        if noise_dir is not None and not os.path.isdir(noise_dir):
            raise ValueError(f"--noise-dir {noise_dir!r} is not a directory")
        self.engine = engine
        self.rate = int(sample_rate)
        self.noise_dir = noise_dir
        self.piper_voices = piper_voices
        self.piper_command = piper_command
        self.augment_backend = augment_backend
        self._kokoro_module = kokoro_module
        self._aug = audiomentations_module
        if augment_backend == "audiomentations" and self._aug is None:
            try:
                import audiomentations  # noqa: PLC0415  (optional extra, lazy)
                import numpy  # noqa: F401,PLC0415
            except ImportError as exc:
                raise ValueError(
                    "--augment-backend audiomentations needs the optional extra: "
                    "pip install 'hotato[augment]' (audiomentations, MIT)") from exc
            self._aug = audiomentations
        self._cache: Dict[Tuple[str, str], Any] = {}

    def __enter__(self) -> "CallerAudioRenderer":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        for v in self._cache.values():
            v.close()
        self._cache.clear()

    def _voice(self, engine: str, voice_id: str):
        key = (engine, voice_id)
        if key not in self._cache:
            self._cache[key] = _voices.make_voice(
                engine, voice_id, sample_rate=self.rate,
                piper_voices=self.piper_voices, piper_command=self.piper_command,
                kokoro_module=self._kokoro_module)
        return self._cache[key]

    # -- stages ----------------------------------------------------------------

    def _noise(self, plan: Dict[str, Any], track: List[float], seed: int
               ) -> Tuple[List[float], Dict[str, Any]]:
        if not plan.get("rendered"):
            return track, plan
        rec = dict(plan)
        kind, snr = plan["kind"], plan["snr_db"]
        nseed = _seed32("noise", seed)
        folder = None
        if kind == "file":
            if not self.noise_dir:
                raise ValueError(
                    "persona.noise kind 'file' needs --noise-dir DIR (fetch MUSAN "
                    "with `python3 corpus/noise/fetch_musan.py --out DIR`)")
            folder = os.path.join(self.noise_dir, plan["category"])
            if not os.path.isdir(folder):
                raise ValueError(f"noise category folder {folder!r} does not exist")
        if self.augment_backend == "audiomentations":
            out = self._noise_audiomentations(kind, snr, folder, track, nseed)
            rec["backend"] = f"audiomentations {getattr(self._aug, '__version__', '?')}"
            rec["deterministic"] = "seeded; not promised across library versions"
            if folder:
                rec["folder"] = os.path.relpath(folder, self.noise_dir)
                if "musan" in rec["folder"].lower():
                    rec["attribution"] = MUSAN_NOTICE
            return out, rec
        if kind == "file":
            noise, path = _ch.file_noise(folder, len(track), self.rate, nseed)
            rel = os.path.relpath(path, self.noise_dir).replace(os.sep, "/")
            rec["file"] = rel
            with open(path, "rb") as fh:  # open-ok: chosen by list_noise_files, a regular .wav already read
                rec["file_sha256"] = hashlib.sha256(fh.read()).hexdigest()
            if "musan" in rel.lower():
                rec["attribution"] = MUSAN_NOTICE
        else:
            noise = _ch.noise_bed(kind, len(track), self.rate, nseed)
        rec["backend"] = "builtin"
        return _ch.mix_at_snr(track, noise, snr, self.rate), rec

    def _noise_audiomentations(self, kind: str, snr: float, folder: Optional[str],
                               track: List[float], seed: int) -> List[float]:
        import numpy as np  # noqa: PLC0415  (optional extra)
        A = self._aug
        if kind == "file":
            t = A.AddBackgroundNoise(sounds_path=folder, min_snr_db=snr,
                                     max_snr_db=snr, p=1.0)
        elif kind in ("white", "pink", "brown"):
            t = A.AddColorNoise(min_snr_db=snr, max_snr_db=snr,
                                **({"min_f_decay": 0.0, "max_f_decay": 0.0} if kind == "white"
                                   else {"min_f_decay": -3.01 if kind == "pink" else -6.02,
                                         "max_f_decay": -3.01 if kind == "pink" else -6.02}),
                                p=1.0)
        else:
            raise ValueError(
                f"noise kind {kind!r} has no audiomentations equivalent; use the "
                "builtin backend")
        state_py, state_np = random.getstate(), np.random.get_state()
        try:
            random.seed(seed)
            np.random.seed(seed)
            out = t(samples=np.asarray(track, dtype=np.float32), sample_rate=self.rate)
        finally:
            random.setstate(state_py)
            np.random.set_state(state_np)
        return [float(v) for v in out]

    def _channel(self, plan: Dict[str, Any], track: List[float], seed: int
                 ) -> Tuple[List[float], int, Dict[str, Any], List[str]]:
        rate = self.rate
        effects: List[str] = []
        rec = dict(plan)
        if plan.get("gain_db") is not None:
            track = _ch.gain(track, plan["gain_db"])
            effects.append(f"gain {plan['gain_db']:+g} dB")
        band = plan.get("band", "full")
        if band != "full":
            track = _ch.band_limit(track, rate, band)
            effects.append(f"band {band}")
        out_rate = int(plan.get("sample_rate", rate))
        if out_rate != rate:
            track = _ch.resample_linear(track, rate, out_rate)
            effects.append(f"resample {rate}->{out_rate} Hz")
        codec = plan.get("codec", "pcm16")
        if codec in ("mulaw", "alaw"):
            track = _ch.g711_roundtrip(track, codec)
            effects.append(f"G.711 {codec}")
        loss = float(plan.get("packet_loss", 0.0) or 0.0)
        if loss > 0:
            track, dropped = _ch.packet_loss(track, out_rate, loss, _seed32("loss", seed))
            rec["frames_dropped"] = dropped
            effects.append(f"packet loss {loss:g} ({dropped} x 20 ms frames)")
        if plan.get("clip_dbfs") is not None:
            track = _ch.clip(track, plan["clip_dbfs"])
            effects.append(f"clip at {plan['clip_dbfs']:g} dBFS")
        return track, out_rate, rec, effects

    # -- one run -------------------------------------------------------------------

    def render(self, rendered: Dict[str, Any], scenario: Dict[str, Any]
               ) -> Tuple[List[float], int, Dict[str, Any]]:
        """``(samples, sample_rate, record)`` for one :func:`hotato.simulate.render`
        result and the concrete scenario it came from."""
        doc = _scn.validate_scenario_doc(scenario)
        if (rendered.get("origin") or {}).get("kind") != "simulated":
            raise ValueError("refusing to voice a render whose origin is not simulated")
        persona = doc.get("persona") or {}
        env = doc.get("environment") or {}
        seed = int(rendered["seed"])
        speaking_rate = float((doc["caller"].get("behavior") or {}).get(
            "speaking_rate", _scn.DEFAULT_SPEAKING_RATE))
        engine, voice_id, why = _voices.choose_voice(self.engine, persona, env.get("locale"))
        voice = self._voice(engine, voice_id)
        voice = _persona.wrap_voice(voice, {**persona, "emotion": self.emotion}
                                    if self.emotion else persona)

        track: List[float] = []
        turns: List[Dict[str, Any]] = []
        speech_end = 0.0
        last_meta: Dict[str, Any] = {}
        segs = sorted(rendered["transcript"]["segments"],
                      key=lambda s: (s["start"], s["end"], s["text"]))
        for seg in segs:
            kind = seg.get("kind")
            if kind == "dtmf":
                press = next((p for p in rendered.get("dtmf") or []
                              if p["digits"] == seg["text"] and p["start"] == seg["start"]),
                             {"tone_ms": _sim.DTMF_TONE_MS, "gap_ms": _sim.DTMF_GAP_MS})
                tone = _ch.dtmf_tone(seg["text"], self.rate, tone_ms=press["tone_ms"],
                                     gap_ms=press["gap_ms"])
                start = float(seg["start"])
                _place(track, tone, int(round(start * self.rate)))
                turns.append({"kind": "dtmf", "text": seg["text"], "start": round(start, 3),
                              "end": round(start + len(tone) / self.rate, 3)})
                continue
            res = voice.synthesize(seg["text"], speaking_rate)
            samples = res["samples"]
            if res["sample_rate_hz"] != self.rate:
                samples = _ch.resample_linear(samples, res["sample_rate_hz"], self.rate)
            start = float(seg["start"])
            if kind == "scripted":
                start = max(start, speech_end + (_INTER_TURN_SEC if turns else 0.0))
            _place(track, samples, int(round(start * self.rate)))
            end = start + len(samples) / self.rate
            if kind == "scripted":
                speech_end = end
            turns.append({"kind": kind, "text": seg["text"],
                          "scripted_start": seg["start"], "start": round(start, 3),
                          "end": round(end, 3),
                          "audio_sha256": hashlib.sha256(_ch.to_pcm16(samples)).hexdigest()})
            last_meta = res
        track.extend([0.0] * int(_TAIL_SEC * self.rate))

        track, noise_rec = self._noise(_noise_plan(persona, env), track, seed)
        track, out_rate, channel_rec, effects = self._channel(
            _channel_plan(persona, env), track, seed)

        record = {
            "kind": AUDIO_KIND,
            "version": AUDIO_VERSION,
            "origin": "simulated",
            "synthetic": True,
            "scenario_id": rendered["scenario_id"],
            "seed": seed,
            "transcript_content_hash": rendered["content_hash"],
            "persona": ({k: persona[k] for k in ("name", "version", "accent") if k in persona}
                        or None),
            "emotion": self.emotion,
            "voice": {"engine": engine, "id": voice_id, "chosen_by": why,
                      "provider": last_meta.get("provider"),
                      "model": last_meta.get("model"),
                      "settings": last_meta.get("settings"),
                      "deterministic": bool(last_meta.get("deterministic", True))},
            "speaking_rate": speaking_rate,
            "turns": turns,
            "noise": noise_rec,
            "channel": channel_rec,
            "effects": effects,
            "sample_rate": out_rate,
            "duration_sec": round(len(track) / out_rate, 3),
            "note": ("synthetic caller audio rendered from a scenario; a test "
                     "stimulus, never evidence about an agent"),
        }
        if rendered.get("rendered_interruption_offsets_ms") is not None:
            record["barge_in_offsets_ms"] = rendered["rendered_interruption_offsets_ms"]
        return track, out_rate, record

    def render_to_dir(self, rendered: Dict[str, Any], scenario: Dict[str, Any],
                      out_dir: str) -> Dict[str, Any]:
        """Write ``caller.wav`` and ``caller_audio.json`` into ``out_dir``;
        return the record (with ``wav`` and ``pcm_sha256``)."""
        samples, rate, record = self.render(rendered, scenario)
        os.makedirs(out_dir, exist_ok=True)
        wav = os.path.join(out_dir, WAV_NAME)
        pcm = _ch.write_wav_mono(wav, samples, rate)
        record["wav"] = WAV_NAME
        record["pcm_sha256"] = hashlib.sha256(pcm).hexdigest()
        path = os.path.join(out_dir, RECORD_NAME)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
        return record


def render_caller_audio(scenario: Dict[str, Any], seed: int, out_dir: str,
                        **renderer_kwargs: Any) -> Dict[str, Any]:
    """Render ``scenario`` at ``seed`` (scripted) and voice it into ``out_dir``."""
    rendered = _sim.render(scenario, seed)
    with CallerAudioRenderer(**renderer_kwargs) as r:
        return r.render_to_dir(rendered, scenario, out_dir)

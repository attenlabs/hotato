"""``hotato.simulate_voices``: the voices a simulated caller speaks with.

Three engines, one interface (``synthesize(text, rate) -> dict``):

* ``tone`` (default, stdlib, no model): a deterministic SPEECH-SHAPED signal --
  a harmonic buzz at the voice's pitch, amplitude-modulated at syllable rate,
  one burst group per word. It carries no words. It exists so turn-taking
  timing (onsets, overlaps, barge-in, dead air), noise and channel effects can
  be exercised from a bare install and replayed byte-for-byte; use a real TTS
  engine when the agent must understand the caller.
* ``piper`` (MIT; the local Piper CLI through :mod:`hotato.piper_tts`): a voice
  folder holding ``<voice>.onnx`` + ``<voice>.onnx.json`` per voice (download
  Piper voices yourself; nothing is fetched here). Speaking rate maps to
  Piper's ``--length_scale``.
* ``kokoro`` (Kokoro-82M, Apache-2.0; the optional ``kokoro`` Python package,
  ``pip install 'hotato[kokoro]'``): imported lazily, only when chosen. Speaking
  rate maps to its ``speed``. Kokoro fetches its weights from Hugging Face on
  first use -- that download is Kokoro's, and is outside hotato.

Accent and locale pick a voice when the persona names none
(:func:`choose_voice`, tables :data:`ACCENT_VOICES` and :data:`LOCALE_VOICES`).
A missing engine is a clean usage error naming what to install, never a silent
fallback to another engine.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from . import synth as _synth

__all__ = [
    "ENGINES",
    "ACCENT_VOICES",
    "LOCALE_VOICES",
    "KOKORO_LANG_CODES",
    "VoiceUnavailable",
    "ToneVoice",
    "PiperVoice",
    "KokoroVoice",
    "choose_voice",
    "make_voice",
    "speech_shaped",
]

ENGINES = ("tone", "piper", "kokoro")


class VoiceUnavailable(ValueError):
    """The chosen engine or voice is not installed/configured (exit 2)."""


# accent label -> {engine: voice id}. Piper names are voices from the Piper
# voice list (rhasspy/piper-voices); Kokoro ids are Kokoro-82M voices.
ACCENT_VOICES: Dict[str, Dict[str, str]] = {
    "general-american": {"piper": "en_US-lessac-medium", "kokoro": "af_heart", "tone": "f-180"},
    "american": {"piper": "en_US-lessac-medium", "kokoro": "af_heart", "tone": "f-180"},
    "american-male": {"piper": "en_US-ryan-medium", "kokoro": "am_adam", "tone": "m-115"},
    "british": {"piper": "en_GB-alan-medium", "kokoro": "bf_emma", "tone": "f-200"},
    "received-pronunciation": {"piper": "en_GB-alan-medium", "kokoro": "bm_george", "tone": "m-120"},
    "northern-english": {"piper": "en_GB-northern_english_male-medium", "kokoro": "bm_george", "tone": "m-110"},
    "scottish": {"piper": "en_GB-alba-medium", "kokoro": "bm_lewis", "tone": "f-190"},
    "spanish-accented-english": {"piper": "es_ES-davefx-medium", "kokoro": "ef_dora", "tone": "f-210"},
    "french-accented-english": {"piper": "fr_FR-siwis-medium", "kokoro": "ff_siwis", "tone": "f-205"},
}

# locale -> {engine: voice id}; used when the accent is absent or unknown.
LOCALE_VOICES: Dict[str, Dict[str, str]] = {
    "en-US": {"piper": "en_US-lessac-medium", "kokoro": "af_heart"},
    "en-GB": {"piper": "en_GB-alan-medium", "kokoro": "bf_emma"},
    "es-ES": {"piper": "es_ES-davefx-medium", "kokoro": "ef_dora"},
    "es-MX": {"piper": "es_MX-ald-medium", "kokoro": "ef_dora"},
    "fr-FR": {"piper": "fr_FR-siwis-medium", "kokoro": "ff_siwis"},
    "de-DE": {"piper": "de_DE-thorsten-medium"},
    "it-IT": {"piper": "it_IT-riccardo-x_low", "kokoro": "if_sara"},
    "pt-BR": {"piper": "pt_BR-faber-medium", "kokoro": "pf_dora"},
    "hi-IN": {"kokoro": "hf_alpha"},
    "ja-JP": {"kokoro": "jf_alpha"},
    "zh-CN": {"piper": "zh_CN-huayan-medium", "kokoro": "zf_xiaobei"},
}

# Kokoro's KPipeline lang_code is the first letter of the voice id.
KOKORO_LANG_CODES = {"a": "en-US", "b": "en-GB", "e": "es", "f": "fr-FR",
                     "h": "hi", "i": "it", "j": "ja", "p": "pt-BR", "z": "zh"}

_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


def choose_voice(engine: str, persona: Optional[Dict[str, Any]],
                 locale: Optional[str]) -> Tuple[str, str, str]:
    """``(engine, voice_id, why)``: the persona's explicit ``voice`` wins, then
    its accent, then the locale, then the engine default. ``engine`` is the
    run's engine; a persona ``voice.engine`` overrides it."""
    persona = persona or {}
    voice = persona.get("voice") or {}
    engine = voice.get("engine", engine)
    if engine not in ENGINES:
        raise VoiceUnavailable(f"unknown voice engine {engine!r}; one of {list(ENGINES)}")
    if voice.get("id"):
        return engine, voice["id"], "persona.voice.id"
    accent = persona.get("accent")
    if accent in ACCENT_VOICES and engine in ACCENT_VOICES[accent]:
        return engine, ACCENT_VOICES[accent][engine], f"accent {accent}"
    if engine == "tone":
        # A stable pitch per accent label (or a neutral default).
        if accent:
            h = int(hashlib.sha256(accent.encode("utf-8")).hexdigest()[:4], 16)
            return engine, f"x-{100 + h % 120}", f"accent {accent} (hashed pitch)"
        return engine, "f-180", "default"
    if locale in LOCALE_VOICES and engine in LOCALE_VOICES[locale]:
        return engine, LOCALE_VOICES[locale][engine], f"locale {locale}"
    default = LOCALE_VOICES["en-US"][engine]
    return engine, default, "engine default (no accent/locale match)"


# --- tone: speech-shaped, deterministic -----------------------------------------

def speech_shaped(n: int, rate: int, *, f0: float = 150.0, seed: int = 0,
                  syllable_hz: float = 4.0) -> List[float]:
    """``n`` samples of continuous speech-shaped sound: harmonics 1-6 of a
    slowly wandering ``f0`` with a 1/k spectrum, amplitude-modulated at about
    ``syllable_hz`` with seeded per-syllable depth. No words."""
    rng = _synth._lcg(int(seed) & 0xFFFFFFFF)
    out = []
    phase = 0.0
    syl = max(1, int(rate / syllable_hz))
    depth = 1.0
    for i in range(n):
        if i % syl == 0:
            depth = 0.35 + 0.65 * (next(rng) + 1.0) / 2.0
        f = f0 * (1.0 + 0.05 * math.sin(2 * math.pi * 0.7 * i / rate))
        phase += 2 * math.pi * f / rate
        env = depth * (0.5 - 0.5 * math.cos(2 * math.pi * (i % syl) / syl))
        v = sum(math.sin(k * phase) / k for k in range(1, 7))
        out.append(0.12 * env * v)
    return out


def _syllables(word: str) -> int:
    return max(1, len(re.findall(r"[aeiouy]+", word.lower())))


class ToneVoice:
    """The stdlib ``tone`` engine. Voice ids are ``f-<Hz>``/``m-<Hz>``/``x-<Hz>``
    (the pitch); anything else hashes to a pitch in 100-220 Hz."""

    engine = "tone"

    def __init__(self, voice_id: str = "f-180", sample_rate: int = 16000) -> None:
        self.voice_id = voice_id
        self.sample_rate_hz = int(sample_rate)
        m = re.match(r"^[fmx]-(\d{2,3})$", voice_id or "")
        if m:
            self.f0 = float(m.group(1))
        else:
            h = int(hashlib.sha256((voice_id or "").encode("utf-8")).hexdigest()[:4], 16)
            self.f0 = float(100 + h % 120)

    def synthesize(self, text: str, rate: float = 1.0) -> Dict[str, Any]:
        sr = self.sample_rate_hz
        words = re.findall(r"[\w']+", text) or [text]
        out: List[float] = []
        seed = int(hashlib.sha256(f"{self.voice_id}|{text}".encode("utf-8")).hexdigest()[:8], 16)
        for wi, word in enumerate(words):
            syl = _syllables(word)
            dur = max(0.12, 0.18 * syl) / max(0.2, float(rate))
            n = int(sr * dur)
            out.extend(speech_shaped(n, sr, f0=self.f0, seed=seed + wi,
                                     syllable_hz=syl / dur))
            out.extend([0.0] * int(sr * 0.05 / max(0.2, float(rate))))
        return {"samples": out, "sample_rate_hz": sr, "provider": "hotato-tone-voice",
                "voice": self.voice_id, "model": None,
                "settings": {"f0_hz": self.f0, "rate": float(rate),
                             "note": "speech-shaped placeholder: timing and level, no words"},
                "deterministic": True}

    def close(self) -> None:
        pass


class PiperVoice:
    """A Piper voice from ``voices_dir/<voice_id>.onnx`` (+ ``.onnx.json``)."""

    engine = "piper"

    def __init__(self, voice_id: str, voices_dir: str, command: str = "piper") -> None:
        if not voices_dir:
            raise VoiceUnavailable(
                "the piper engine needs --piper-voices DIR holding "
                f"{voice_id}.onnx and {voice_id}.onnx.json (Piper voices, MIT "
                "engine; download them yourself)")
        if not _VOICE_ID_RE.match(voice_id):
            raise VoiceUnavailable(f"not a Piper voice name: {voice_id!r}")
        model = os.path.join(voices_dir, voice_id + ".onnx")
        config = model + ".json"
        if not (os.path.isfile(model) and os.path.isfile(config)):
            raise VoiceUnavailable(
                f"Piper voice {voice_id!r} not found: expected {model} and {config}")
        from .piper_tts import PiperCallerTTS
        try:
            self._tts = PiperCallerTTS(model, config, command=command, voice=voice_id)
        except ValueError as exc:  # e.g. the piper binary is not on PATH
            raise VoiceUnavailable(str(exc)) from exc
        self.voice_id = voice_id
        self.sample_rate_hz = self._tts.sample_rate_hz

    def synthesize(self, text: str, rate: float = 1.0) -> Dict[str, Any]:
        from . import simulate_channel as _ch
        res = self._tts.synthesize(text, length_scale=1.0 / max(0.2, float(rate)))
        return {"samples": _ch.from_pcm16(res["pcm_s16le"]),
                "sample_rate_hz": res["sample_rate_hz"], "provider": res["provider"],
                "voice": res["voice"], "model": res["model"],
                "settings": dict(res["settings"]), "deterministic": False}

    def close(self) -> None:
        self._tts.close()


class KokoroVoice:
    """Kokoro-82M through the optional ``kokoro`` package (24 kHz)."""

    engine = "kokoro"
    SAMPLE_RATE = 24000

    def __init__(self, voice_id: str, *, module: Any = None) -> None:
        if not _VOICE_ID_RE.match(voice_id or ""):
            raise VoiceUnavailable(f"not a Kokoro voice id: {voice_id!r}")
        lang = voice_id[0]
        if lang not in KOKORO_LANG_CODES:
            raise VoiceUnavailable(
                f"Kokoro voice {voice_id!r}: the first letter must be one of "
                f"{sorted(KOKORO_LANG_CODES)} (the language code)")
        real_module = module is None
        if module is None:
            try:
                import kokoro as module  # noqa: PLC0415  (optional extra, lazy)
            except ImportError as exc:
                raise VoiceUnavailable(
                    "the kokoro engine needs the optional extra: pip install "
                    "'hotato[kokoro]' (Kokoro-82M, Apache-2.0)") from exc
        if real_module:
            from .setup_doctor import KOKORO_REPO, require_weights
            try:
                require_weights(KOKORO_REPO, "hotato models pull kokoro")
            except ValueError as exc:
                raise VoiceUnavailable(str(exc)) from exc
        self._pipeline = module.KPipeline(lang_code=lang)
        self.voice_id = voice_id
        self.sample_rate_hz = self.SAMPLE_RATE

    def synthesize(self, text: str, rate: float = 1.0) -> Dict[str, Any]:
        samples: List[float] = []
        for result in self._pipeline(text, voice=self.voice_id, speed=float(rate)):
            audio = result[2] if isinstance(result, tuple) else getattr(result, "audio", None)
            if audio is None:
                continue
            if hasattr(audio, "detach"):
                audio = audio.detach().cpu().numpy()
            samples.extend(float(v) for v in (audio.tolist() if hasattr(audio, "tolist") else audio))
        if not samples:
            raise VoiceUnavailable(f"Kokoro produced no audio for voice {self.voice_id!r}")
        return {"samples": samples, "sample_rate_hz": self.SAMPLE_RATE,
                "provider": "kokoro-82m", "voice": self.voice_id, "model": "hexgrad/Kokoro-82M",
                "settings": {"speed": float(rate)}, "deterministic": False}

    def close(self) -> None:
        pass


def make_voice(engine: str, voice_id: str, *, sample_rate: int = 16000,
               piper_voices: Optional[str] = None, piper_command: str = "piper",
               kokoro_module: Any = None):
    """Build the engine object for ``(engine, voice_id)``."""
    if engine == "tone":
        return ToneVoice(voice_id, sample_rate)
    if engine == "piper":
        return PiperVoice(voice_id, piper_voices or "", piper_command)
    if engine == "kokoro":
        return KokoroVoice(voice_id, module=kokoro_module)
    raise VoiceUnavailable(f"unknown voice engine {engine!r}; one of {list(ENGINES)}")

"""The persona builder: who the simulated caller is, in four plain choices.

``build_persona`` composes one ``persona`` block of a ``hotato.scenario.v1``
from:

* accent        a label with a Kokoro/Piper voice (``simulate_voices.ACCENT_VOICES``)
* background    a named setting (cafe, street, office, car, call-centre, ...) mapped
                to the built-in noise beds at an SNR, or ``file`` clips from a noise
                folder you downloaded yourself (nothing is bundled or fetched)
* interruption  none / occasional / frequent: how often the caller cuts in
* emotion       a speaking-rate multiplier and a pitch shift applied to the voice

Emotion here is a delivery change (faster or slower, higher or lower), not an
emotional performance: the label says what was applied and the audio record
carries the numbers. All of it is synthetic stimulus, labelled origin=simulated.

Standard library only; the voice engines it drives are the existing ones.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

#: emotion -> (speaking-rate multiplier, pitch shift in semitones)
EMOTIONS: Dict[str, Tuple[float, float]] = {
    "neutral": (1.0, 0.0),
    "calm": (0.95, -1.0),
    "frustrated": (1.15, 2.0),
    "angry": (1.25, 3.0),
    "anxious": (1.2, 2.5),
    "sad": (0.85, -2.0),
    "confused": (0.9, 1.0),
    "impatient": (1.3, 1.0),
    "elderly": (0.8, -1.0),
}

#: setting -> (noise kind, snr_db). Approximations built from the stdlib noise beds.
BACKGROUNDS: Dict[str, Tuple[str, float]] = {
    "quiet": ("pink", 40.0),
    "office": ("hum", 25.0),
    "cafe": ("babble", 12.0),
    "call-centre": ("babble", 15.0),
    "street": ("brown", 10.0),
    "car": ("brown", 14.0),
    "crowd": ("babble", 6.0),
    "wind": ("pink", 8.0),
}

#: interruption style -> caller.behavior.interruptions it adds when the scenario has none
INTERRUPTIONS: Dict[str, List[Dict[str, Any]]] = {
    "none": [],
    "occasional": [{"trigger": "agent_mid_sentence", "offset_ms": 1200}],
    "frequent": [
        {"trigger": "agent_greeting", "offset_ms": 400},
        {"trigger": "agent_mid_sentence", "offset_ms": 900},
        {"trigger": "agent_resumes", "offset_ms": 2200},
    ],
}

LINES = ("clean", "phone", "landline", "poor")
_LINE_CHANNELS: Dict[str, Optional[Dict[str, Any]]] = {
    "clean": None,
    "phone": {"codec": "mulaw", "sample_rate": 8000},
    "landline": {"codec": "alaw", "sample_rate": 8000, "band": "narrowband"},
    "poor": {"codec": "mulaw", "sample_rate": 8000, "packet_loss": 0.05, "clip_dbfs": -6},
}


def languages() -> List[str]:
    from hotato import simulate_voices as _v

    return sorted(k for k, v in _v.LOCALE_VOICES.items() if "kokoro" in v)


def accents() -> List[str]:
    from hotato import simulate_voices as _v

    return sorted(_v.ACCENT_VOICES)


def build_persona(name: str, *, accent: Optional[str] = None,
                  background: Optional[str] = None, snr_db: Optional[float] = None,
                  noise_category: Optional[str] = None,
                  line: Optional[str] = None, interruption: Optional[str] = None,
                  emotion: Optional[str] = None, rate: Optional[float] = None,
                  dtmf: Optional[List[str]] = None, ivr_path: Optional[List[str]] = None,
                  ivr_at_s: Optional[float] = None,
                  engine: Optional[str] = None, voice_id: Optional[str] = None,
                  language: Optional[str] = None,
                  version: int = 1) -> Dict[str, Any]:
    """One persona block. Raises ``ValueError`` (exit 2) on an unknown choice."""
    if not name or not str(name).strip():
        raise ValueError("a persona needs a name")
    p: Dict[str, Any] = {"name": str(name).strip(), "version": int(version)}
    if accent:
        known = accents()
        if accent not in known:
            raise ValueError(f"unknown accent {accent!r}; one of {', '.join(known)}")
        p["accent"] = accent
    if language:
        from hotato import simulate_voices as _v

        table = {k: v for k, v in _v.LOCALE_VOICES.items() if "kokoro" in v}
        if language not in table:
            raise ValueError(f"unknown language {language!r}; one of {', '.join(sorted(table))}")
        if voice_id or (engine and engine != "kokoro"):
            raise ValueError("--language picks a Kokoro voice; do not combine it with --voice or another --engine")
        engine, voice_id = "kokoro", table[language]["kokoro"]
    if engine or voice_id:
        voice: Dict[str, Any] = {}
        if engine:
            voice["engine"] = engine
        if voice_id:
            voice["id"] = voice_id
        p["voice"] = voice
    if background:
        if background == "file":
            if not noise_category:
                raise ValueError("--background file needs --noise-category (a folder under --noise-dir)")
            p["noise"] = {"kind": "file", "category": noise_category}
        elif background in BACKGROUNDS:
            kind, snr = BACKGROUNDS[background]
            p["noise"] = {"kind": kind, "snr_db": snr}
        else:
            raise ValueError(f"unknown background {background!r}; one of "
                             f"{', '.join(sorted(BACKGROUNDS))}, file")
        if snr_db is not None:
            p["noise"]["snr_db"] = float(snr_db)
        elif "snr_db" not in p["noise"]:
            p["noise"]["snr_db"] = 15.0
    if line:
        if line not in LINES:
            raise ValueError(f"unknown line {line!r}; one of {', '.join(LINES)}")
        if _LINE_CHANNELS[line]:
            p["channel"] = dict(_LINE_CHANNELS[line])
    if interruption:
        if interruption not in INTERRUPTIONS:
            raise ValueError(f"unknown interruption style {interruption!r}; "
                             f"one of {', '.join(INTERRUPTIONS)}")
        p["interruption"] = interruption
    if emotion:
        if emotion not in EMOTIONS:
            raise ValueError(f"unknown emotion {emotion!r}; one of {', '.join(EMOTIONS)}")
        p["emotion"] = emotion
    if dtmf:
        presses = []
        for item in dtmf:
            digits, sep, at = str(item).partition("@")
            if not sep:
                raise ValueError(f"--dtmf {item!r}: write DIGITS@SECONDS, e.g. 1234#@4.5")
            try:
                presses.append({"digits": digits, "at_s": float(at)})
            except ValueError:
                raise ValueError(f"--dtmf {item!r}: seconds must be a number") from None
        p["dtmf"] = presses
    if ivr_path:
        p["ivr"] = {"menu_path": [str(x) for x in ivr_path]}
        if ivr_at_s is not None:
            p["ivr"]["at_s"] = float(ivr_at_s)
    if rate is not None:
        if float(rate) <= 0:
            raise ValueError("--rate must be above 0")
        p["speaking_rate"] = float(rate)
    return p


def apply_persona(doc: Dict[str, Any], persona: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a scenario with ``persona`` set. An interruption style adds its
    barge-ins only when the scenario declares none; a scenario's own interruptions
    always win (the persona never rewrites what the scenario says)."""
    out = dict(doc)
    out["persona"] = dict(persona)
    style = persona.get("interruption")
    caller = dict(out.get("caller") or {})
    behavior = dict(caller.get("behavior") or {})
    if style in INTERRUPTIONS and INTERRUPTIONS[style] and not behavior.get("interruptions"):
        behavior["interruptions"] = [dict(i) for i in INTERRUPTIONS[style]]
        caller["behavior"] = behavior
        out["caller"] = caller
    return out


def emotion_settings(persona: Dict[str, Any]) -> Tuple[float, float]:
    """``(rate multiplier, semitones)`` for a persona (neutral when none)."""
    return EMOTIONS.get(persona.get("emotion") or "neutral", (1.0, 0.0))


class EmotionVoice:
    """Wraps a voice: speaks at ``rate * multiplier`` and shifts the pitch by
    ``semitones`` (synthesise slower by the shift factor, then resample so the
    length returns and the pitch moves). A delivery change on any engine."""

    def __init__(self, voice, rate_mult: float, semitones: float) -> None:
        self._voice = voice
        self.rate_mult = float(rate_mult)
        self.semitones = float(semitones)
        self.sample_rate_hz = voice.sample_rate_hz

    def close(self) -> None:
        c = getattr(self._voice, "close", None)
        if c:
            c()

    def synthesize(self, text: str, rate: float = 1.0) -> Dict[str, Any]:
        from hotato import simulate_channel as _ch

        factor = 2.0 ** (self.semitones / 12.0)
        res = self._voice.synthesize(text, float(rate) * self.rate_mult / factor)
        sr = int(res["sample_rate_hz"])
        samples = res["samples"]
        if abs(factor - 1.0) > 1e-9:
            samples = _ch.resample_linear(samples, int(round(sr * factor)), sr)
        out = dict(res)
        out["samples"] = samples
        out["settings"] = dict(res.get("settings") or {},
                               emotion_rate_mult=self.rate_mult,
                               emotion_semitones=self.semitones)
        return out


def wrap_voice(voice, persona: Dict[str, Any]):
    """The voice with the persona's emotion applied (the voice itself for neutral)."""
    mult, semi = emotion_settings(persona)
    if mult == 1.0 and semi == 0.0:
        return voice
    return EmotionVoice(voice, mult, semi)


def load_persona_file(path: str) -> Dict[str, Any]:
    """A persona from a JSON file: the bare block or ``{"persona": {...}}``."""
    import json

    from hotato import errors as _errors

    with _errors.open_regular(path, "r", encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except ValueError as e:
            raise ValueError(f"{path}: not JSON ({e})") from e
    if isinstance(data, dict) and isinstance(data.get("persona"), dict):
        data = data["persona"]
    if not isinstance(data, dict) or "name" not in data:
        raise ValueError(f"{path}: not a persona (needs at least a name)")
    return data

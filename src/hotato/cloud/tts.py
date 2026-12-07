"""The text-to-speech seam: the one place a page turns text into a voice
recording (a simulated caller, a read-back of a reply).

Off until a provider is set: :func:`enabled` is False and :func:`synthesize`
raises :class:`TtsUnavailable`. A provider is any object with a ``name`` and
``synthesize(text, voice) -> bytes`` returning a WAV file; it is set with
:func:`set_provider` (the local engine a later field picks, or a test's own).
:class:`SilentProvider` returns silence as long as the text would take to
say, so pages and tests can run the whole path without a voice model.
"""

from __future__ import annotations

import io
import wave
from typing import Any

RATE = 16000
WORDS_PER_SECOND = 2.5


class TtsUnavailable(RuntimeError):
    """No text-to-speech provider is set."""


class SilentProvider:
    """Mono 16 kHz silence, as long as the text would take to say."""

    name = "silent"

    def synthesize(self, text: str, voice: str = "") -> bytes:
        seconds = max(0.5, len(text.split()) / WORDS_PER_SECOND)
        return wav_bytes(b"\x00\x00" * int(seconds * RATE))


def wav_bytes(pcm16: bytes, rate: int = RATE) -> bytes:
    """Mono 16-bit PCM as a WAV file."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16)
    return buf.getvalue()


_provider: Any = None


def set_provider(provider: Any) -> None:
    """Use ``provider`` for every call (None turns the seam off)."""
    global _provider
    _provider = provider


def enabled() -> bool:
    return _provider is not None


def synthesize(text: str, voice: str = "") -> bytes:
    """``text`` said in ``voice`` (a provider's own voice name; empty = its
    default), as WAV bytes."""
    if _provider is None:
        raise TtsUnavailable("text to speech is off (no provider is set)")
    out = _provider.synthesize(text, voice)
    if not (isinstance(out, (bytes, bytearray)) and out[:4] == b"RIFF"):
        raise TtsUnavailable(f"the {getattr(_provider, 'name', '?')} provider returned no WAV")
    return bytes(out)

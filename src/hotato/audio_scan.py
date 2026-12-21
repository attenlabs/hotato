"""Find recorded audio inside a file that is meant to be shared.

The handoff writer runs :func:`scan_file` on its own output and deletes the
file when anything is found. The same scan backs the tests, and
:func:`labelled_as_audio` is the inverse check for a file that is allowed to
carry audio on purpose.
"""

from __future__ import annotations

import re
from typing import List

__all__ = ["scan_bytes", "scan_file", "labelled_as_audio", "AUDIO_META"]

#: the tag an audio-bearing report carries so other tools can tell
AUDIO_META = b'<meta name="hotato-contains-audio" content="true">'

_AUDIO_EXT = r"(?:wav|wave|mp3|m4a|flac|ogg|oga|opus|aac|aiff?|webm|mp4)"

# A handoff needs no inline resources, media elements or compressed data.
# Reject gzip itself rather than expanding arbitrary payloads.
_PATTERNS = (
    ('data URI', re.compile(rb'data\s*:[^<>"\\,]*(?:,|;base64)', re.I)),
    ('audio resource', re.compile(rb'data\s*:\s*audio|blob:|<\s*(?:audio|source)\b', re.I)),
    ('audio or gzip bytes', re.compile(rb'RIFF....WAVE|OggS|fLaC|ID3|\xff[\xe0-\xff]|\x1f\x8b', re.S)),
    ('link to an audio file', re.compile(
        rb"(?:href|src|url)\s*[=(]\s*[\"']?[^\"'\s>)]*\." + _AUDIO_EXT.encode()
        + rb"(?![A-Za-z0-9])", re.I)),
)

# Fold line wrapping (including JSON escapes) and concatenated strings.
_BREAK = re.compile(rb"(?:\s|\\[rnt]|[\"']\s*[+,]?\s*[\"'])+")
_ENCODED = re.compile(rb'(?i:UklGR)|T2dnU|ZkxhQ|SUQz|H4sI|//[O-Pu-v67]|[A-Za-z0-9+/_-]{256,}')


def scan_bytes(data: bytes) -> List[str]:
    """Names of every audio sign found in ``data`` (empty = none)."""
    hits = [name for name, pattern in _PATTERNS if pattern.search(data)]
    compact = _BREAK.sub(b'', data)
    if _ENCODED.search(compact) or re.search(rb'data:[^<>"\\,]{0,128};base64,', compact, re.I):
        hits.append('base64 data or encoded media header')
    return hits


def scan_file(path: str) -> List[str]:
    with open(path, "rb") as fh:  # open-ok: file hotato just wrote
        return scan_bytes(fh.read())


def labelled_as_audio(path: str) -> bool:
    """True when the file name says ``contains-audio`` and the file carries
    the audio meta tag: the two labels a file with audio must have."""
    import os

    if "contains-audio" not in os.path.basename(path):
        return False
    with open(path, "rb") as fh:  # open-ok: file hotato just wrote
        return AUDIO_META in fh.read()

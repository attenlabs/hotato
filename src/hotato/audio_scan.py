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

_LITERALS = (
    ("data:audio", b"data:audio"),
    ("data:application/octet-stream;base64",
     b"data:application/octet-stream;base64"),
    ("<audio", b"<audio"),
    ("base64 RIFF/WAVE header (UklGR)", b"UklGR"),
    ("blob: url", b"blob:"),
)

_PATTERNS = (
    ("<source media element",
     re.compile(rb"<source\b[^>]*(?:type\s*=\s*[\"']?(?:audio|video)/|src\s*=)",
                re.I)),
    ("base64 run of 2000+ characters",
     re.compile(rb"[A-Za-z0-9+/]{2000,}={0,2}")),
    ("link to an audio file",
     re.compile(rb"(?:href|src|url)\s*[=(]\s*[\"']?[^\"'\s>)]*\." + _AUDIO_EXT.encode()
                + rb"(?![A-Za-z0-9])", re.I)),
    ("RIFF/WAVE bytes", re.compile(rb"RIFF[\x00-\xff]{4}WAVE")),
)


def scan_bytes(data: bytes) -> List[str]:
    """Names of every audio sign found in ``data`` (empty = none)."""
    hits = []
    low = data.lower()
    for name, needle in _LITERALS:
        if needle.lower() in low or (needle == b"UklGR" and needle in data):
            hits.append(name)
    for name, pattern in _PATTERNS:
        if pattern.search(data):
            hits.append(name)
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

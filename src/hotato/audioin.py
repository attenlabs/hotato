"""Open a recording for reading, whatever codec it is in.

``open_audio(path)`` returns an object shaped like ``wave.Wave_read``
(``getnchannels``, ``getsampwidth``, ``getframerate``, ``getnframes``,
``readframes``, ``close``, context manager), so every reader that already goes
through ``errors.wav_read`` gains the formats below without a change:

* PCM WAV at 8, 16 and 32 bit: the standard library ``wave`` module, as before.
* WAV that ``wave`` refuses (mu-law, A-law, 24-bit, 32-bit and 64-bit float,
  WAVE_FORMAT_EXTENSIBLE): decoded here in pure Python, one bounded chunk at a
  time, and presented as 16-bit PCM. ``audioop`` is gone in Python 3.13, so none
  of this uses it.
* FLAC, Ogg, Opus, MP3, M4A/AAC, WebM and friends: decoded once by ``ffmpeg``
  when it is on PATH into a temporary 16-bit WAV (deleted on close). Without
  ffmpeg one clear line names what to install.

Tolerance against the 16-bit WAV of the same audio: mu-law and A-law decode to
the exact G.711 16-bit values (8-bit companding, so about 1 to 3 percent
quantisation error against the source); 24-bit and 32-bit int/float are reduced
to 16 bit by truncation, an error of at most one 16-bit step (1/32768).
"""

from __future__ import annotations

import array
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import wave
from typing import Optional

_FMT_PCM = 1
_FMT_FLOAT = 3
_FMT_ALAW = 6
_FMT_MULAW = 7
_FMT_EXTENSIBLE = 0xFFFE

FFMPEG_EXTS = (
    ".mp3", ".m4a", ".mp4", ".aac", ".flac", ".ogg", ".oga", ".opus",
    ".webm", ".mka", ".wma", ".amr", ".caf", ".aif", ".aiff",
)

FFMPEG_MISSING = (
    "{path!r} is {kind} audio and reading it needs ffmpeg on PATH: install "
    "ffmpeg (apt install ffmpeg / brew install ffmpeg) and re-run, or export a "
    "PCM WAV yourself: ffmpeg -i {name} -acodec pcm_s16le call.wav"
)


def _g711_tables():
    """Low-byte and high-byte translate tables for the standard G.711 decode of
    mu-law and A-law to signed 16-bit."""
    out = {}
    for name in ("ulaw", "alaw"):
        lo = bytearray(256)
        hi = bytearray(256)
        for code in range(256):
            if name == "ulaw":
                c = ~code & 0xFF
                t = ((c & 0x0F) << 3) + 0x84
                t <<= (c & 0x70) >> 4
                v = (0x84 - t) if (c & 0x80) else (t - 0x84)
            else:
                c = code ^ 0x55
                seg = (c & 0x70) >> 4
                t = (c & 0x0F) << 4
                if seg == 0:
                    t += 8
                elif seg == 1:
                    t += 0x108
                else:
                    t = (t + 0x108) << (seg - 1)
                v = t if (c & 0x80) else -t
            u = v & 0xFFFF
            lo[code] = u & 0xFF
            hi[code] = u >> 8
        out[name] = (bytes(lo), bytes(hi))
    return out


_G711 = _g711_tables()


class _RiffInfo:
    __slots__ = ("tag", "subtag", "channels", "rate", "bits", "align",
                 "data_start", "data_len")


def _parse_riff(fh, file_size: int) -> Optional[_RiffInfo]:
    """Find the fmt and data chunks of a RIFF/WAVE file, or None when it is not
    one (the caller then lets ``wave`` report its own reason)."""
    fh.seek(0)
    head = fh.read(12)
    if len(head) < 12 or head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
        return None
    info = _RiffInfo()
    info.tag = None
    info.subtag = None
    info.data_start = None
    info.data_len = 0
    pos = 12
    while pos + 8 <= file_size:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
        body = pos + 8
        if cid == b"fmt ":
            raw = fh.read(min(size, 40))
            if len(raw) < 16:
                return None
            tag, ch, rate, _br, align, bits = struct.unpack("<HHIIHH", raw[:16])
            info.tag, info.channels, info.rate = tag, ch, rate
            info.align, info.bits = align, bits
            if tag == _FMT_EXTENSIBLE and len(raw) >= 26:
                info.subtag = struct.unpack("<H", raw[24:26])[0]
        elif cid == b"data":
            info.data_start = body
            room = max(0, file_size - body)
            # a streamed or interrupted write leaves 0 or 0xFFFFFFFF here
            info.data_len = room if size in (0, 0xFFFFFFFF) else size
            break
        pos = body + size + (size & 1)
    if info.tag is None or info.data_start is None:
        return None
    return info


def _native_pcm(info: _RiffInfo) -> bool:
    return info.tag == _FMT_PCM and info.bits in (8, 16, 32)


class _ConvertedWav:
    """16-bit PCM view of a RIFF/WAVE file ``wave`` cannot open."""

    def __init__(self, path: str, info: _RiffInfo):
        self._path = path
        self._fh = open(path, "rb")  # open-ok: caller ran require_regular_file
        eff = info.subtag if info.tag == _FMT_EXTENSIBLE else info.tag
        bits = info.bits
        if eff == _FMT_MULAW and bits == 8:
            self._kind = "ulaw"
        elif eff == _FMT_ALAW and bits == 8:
            self._kind = "alaw"
        elif eff == _FMT_FLOAT and bits in (32, 64):
            self._kind = "f32" if bits == 32 else "f64"
        elif eff == _FMT_PCM and bits in (8, 16, 24, 32):
            self._kind = f"i{bits}"
        else:
            self._fh.close()
            raise ValueError(
                f"{path!r} uses WAV format tag {eff} at {bits} bits, which hotato "
                "cannot decode. Export a 16-bit PCM WAV: ffmpeg -i input "
                "-acodec pcm_s16le output.wav"
            )
        if info.channels < 1 or info.rate <= 0:
            self._fh.close()
            raise wave.Error("invalid channel count or sample rate in fmt chunk")
        self._ch = info.channels
        self._rate = info.rate
        self._width = max(1, bits // 8)
        self._frame_bytes = self._width * self._ch
        self._n = info.data_len // self._frame_bytes
        self._start = info.data_start
        self._fh.seek(self._start)
        self._left = self._n

    def getnchannels(self):
        return self._ch

    def getsampwidth(self):
        return 2

    def getframerate(self):
        return self._rate

    def getnframes(self):
        return self._n

    def setpos(self, pos: int):
        pos = max(0, min(int(pos), self._n))
        self._fh.seek(self._start + pos * self._frame_bytes)
        self._left = self._n - pos

    def tell(self) -> int:
        return self._n - self._left

    def rewind(self):
        self.setpos(0)

    def close(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def readframes(self, n: int) -> bytes:
        n = min(int(n), self._left)
        if n <= 0:
            return b""
        raw = self._fh.read(n * self._frame_bytes)
        got = len(raw) // self._frame_bytes
        raw = raw[: got * self._frame_bytes]
        self._left -= got
        if got < n:
            self._left = 0  # truncated file: declared frames stay > decoded
        return self._to_s16(raw)

    def _to_s16(self, raw: bytes) -> bytes:
        k = self._kind
        if k in ("ulaw", "alaw"):
            lo_t, hi_t = _G711[k]
            out = bytearray(2 * len(raw))
            out[0::2] = raw.translate(lo_t)
            out[1::2] = raw.translate(hi_t)
            return bytes(out)
        if k == "i8":
            return b"".join(struct.pack("<h", (b - 128) << 8) for b in raw)
        if k == "i16":
            return raw
        if k == "i24":
            out = bytearray(2 * (len(raw) // 3))
            out[0::2] = raw[1::3]
            out[1::2] = raw[2::3]
            return bytes(out)
        if k == "i32":
            out = bytearray(len(raw) // 2)
            out[0::2] = raw[2::4]
            out[1::2] = raw[3::4]
            return bytes(out)
        a = array.array("f" if k == "f32" else "d")
        a.frombytes(raw)
        if sys.byteorder == "big":
            a.byteswap()
        s = array.array("h", [
            32767 if x >= 1.0 else -32768 if x <= -1.0 else int(x * 32768.0)
            for x in a
        ])
        if sys.byteorder == "big":
            s.byteswap()
        return s.tobytes()


class _TempWav:
    """A ``wave`` reader over an ffmpeg-made temporary file, deleted on close."""

    def __init__(self, tmpdir: str, wf):
        self._tmpdir = tmpdir
        self._wf = wf

    def __getattr__(self, name):
        return getattr(self._wf, name)

    def close(self):
        try:
            self._wf.close()
        finally:
            if self._tmpdir:
                shutil.rmtree(self._tmpdir, ignore_errors=True)
                self._tmpdir = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):  # pragma: no cover - safety net only
        try:
            self.close()
        except Exception:
            pass


def sniff_kind(head: bytes, ext: str = "") -> Optional[str]:
    """Name of a compressed container ffmpeg should decode, from the first bytes
    (the extension only when the bytes say nothing), or None for WAV and others."""
    if head[:4] == b"fLaC":
        return "FLAC"
    if head[:4] == b"OggS":
        return "Ogg/Opus"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "MP3/AAC"
    if head[4:8] == b"ftyp":
        return "M4A/MP4"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "WebM/Matroska"
    if head[:4] == b"FORM":
        return "AIFF"
    if head[:6] == b"#!AMR\n":
        return "AMR"
    if head[:4] in (b"RIFF", b"RF64"):
        return None
    if ext in FFMPEG_EXTS:
        return ext[1:].upper()
    return None


def ffmpeg_to_wav(path: str, kind: str, workdir: str, out_name: str = "decoded.wav") -> str:
    """Decode ``path`` to a 16-bit PCM WAV in ``workdir`` with ffmpeg. Raises
    ValueError with one actionable line when ffmpeg is missing or fails."""
    if shutil.which("ffmpeg") is None:
        raise ValueError(FFMPEG_MISSING.format(
            path=path, kind=kind, name=os.path.basename(path)))
    out = os.path.join(workdir, out_name)
    try:
        size_mb = os.path.getsize(path) / (1024 * 1024)
    except OSError:
        size_mb = 0.0
    timeout = min(900.0, max(60.0, size_mb * 10.0))
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-i", path, "-vn", "-acodec", "pcm_s16le", out],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(
            f"ffmpeg did not finish decoding {path!r} within {int(timeout)}s. "
            "Export a PCM WAV and pass that instead."
        ) from None
    if proc.returncode != 0 or not os.path.isfile(out):
        detail = (proc.stderr or "").strip().splitlines()
        raise ValueError(
            f"ffmpeg could not decode {path!r}"
            + (f" ({detail[-1]})" if detail else "")
            + ". Export a PCM WAV and pass that instead."
        )
    return out


def open_audio(path: str):
    """Open ``path`` for reading as 16-bit-or-native PCM frames. The caller has
    already refused non-regular files (``errors.require_regular_file``)."""
    with open(path, "rb") as fh:  # open-ok: caller ran require_regular_file
        head = fh.read(16)
        size = os.fstat(fh.fileno()).st_size
        kind = sniff_kind(head, os.path.splitext(path)[1].lower())
        info = None if kind else _parse_riff(fh, size)
    if kind:
        tmp = tempfile.mkdtemp(prefix="hotato-decode-")
        try:
            wav = ffmpeg_to_wav(path, kind, tmp)
            return _TempWav(tmp, wave.open(wav, "rb"))  # open-ok: our own temp file
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    if info is not None and not _native_pcm(info):
        return _ConvertedWav(path, info)
    return wave.open(path, "rb")  # open-ok: caller ran require_regular_file


def interleave_mono_pair(first_path: str, second_path: str, out_path: str) -> dict:
    """Write a 16-bit stereo WAV with ``first_path`` on channel 0 and
    ``second_path`` on channel 1, streamed in bounded chunks (the shorter side
    is padded with silence). Each input must be a one-channel recording and
    both must share a sample rate; otherwise ``ValueError``. Returns
    ``{"sample_rate", "frames"}``."""
    chunk = 65536
    with open_audio(first_path) as a, open_audio(second_path) as b:
        for tag, r in (("first", a), ("second", b)):
            if r.getnchannels() != 1:
                raise ValueError(
                    f"the {tag} recording has {r.getnchannels()} channels; "
                    "a separate-party recording must be one channel")
            if r.getsampwidth() != 2:
                raise ValueError(f"the {tag} recording is not 16-bit PCM")
        if a.getframerate() != b.getframerate():
            raise ValueError(
                f"the two recordings have different sample rates "
                f"({a.getframerate()} Hz and {b.getframerate()} Hz)")
        rate = a.getframerate()
        total = max(a.getnframes(), b.getnframes())
        with wave.open(out_path, "wb") as out:  # open-ok: our own output file
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(rate)
            done = 0
            while done < total:
                n = min(chunk, total - done)
                ra = a.readframes(n)
                rb = b.readframes(n)
                m = max(len(ra), len(rb)) // 2
                if m == 0:
                    break
                buf = bytearray(4 * m)
                pa = bytearray(ra) + bytes(2 * m - len(ra))
                pb = bytearray(rb) + bytes(2 * m - len(rb))
                for off in (0, 1):
                    buf[off::4] = pa[off::2]
                    buf[2 + off::4] = pb[off::2]
                out.writeframes(bytes(buf))
                done += n
    return {"sample_rate": rate, "frames": total}

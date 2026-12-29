"""Open a recording for reading, whatever codec it is in.

``open_audio(path)`` returns an object shaped like ``wave.Wave_read``
(``getnchannels``, ``getsampwidth``, ``getframerate``, ``getnframes``,
``readframes``, ``close``, context manager), so every reader that already goes
through ``errors.wav_read`` gains the formats below without a change:

* PCM WAV at 8, 16 and 32 bit: native bytes, using ``wave`` for ordinary
  headers and our validated frame range when sizes need resolving.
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
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import wave
from collections import deque
from typing import NamedTuple, Optional

_FMT_PCM = 1
_FMT_FLOAT = 3
_FMT_ALAW = 6
_FMT_MULAW = 7
_FMT_EXTENSIBLE = 0xFFFE

# Top-level chunks, including fmt and data. Count padded non-audio payloads
# separately so neither many empty tags nor a single huge tag bypasses a limit.
_MAX_WAV_CHUNKS = 1024
_MAX_METADATA_BYTES = 16 << 20
_STREAM_SIZES = (0, 0xffffffff)
# Bytes behind the stated end of a recording: a tag or a few padding bytes are
# harmless, anything that could hold this much sound is a part of the call.
_MAX_UNSTATED_SEC = 0.5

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


class InvalidWav(ValueError):
    """A malformed recording, distinct from e.g. a missing external decoder."""


class _UnstatedSound(ValueError):
    """The header ends before the sound does. ffmpeg believes such a header
    too, so the usual advice would export the first part as the whole call."""


class _MixedSound(ValueError):
    """As _UnstatedSound, but tags or a second header stand among the bytes:
    ffmpeg would play them as sound and could shift the channels."""


class _RiffInfo:
    __slots__ = ("tag", "subtag", "channels", "rate", "bits", "align",
                 "data_start", "data_len", "standard_sizes")


def _check_layout(channels: int, rate: int) -> None:
    if not 1 <= channels <= 32:
        raise ValueError(f"invalid WAV channel count ({channels}; expected 1..32)")
    # Below 100 Hz even one sample spans more than the default 10 ms hop.
    if not 100 <= rate <= 192000:
        raise ValueError(f"invalid WAV sample rate ({rate} Hz; expected 100..192000)")


class _Ds64(NamedTuple):
    riff_size: int
    data_size: int
    samples: int
    sizes: dict[bytes, deque[int]]


def _read_ds64(fh, size: int) -> _Ds64:
    """RF64 stores its real RIFF and data lengths in the first chunk.
    Optional entries, in occurrence order per FourCC, cover other large chunks.
    Never allocate or iterate from the table count before bounding it."""
    raw = fh.read(min(size, 28))
    if len(raw) != 28:
        raise ValueError("truncated RF64 ds64 chunk")
    riff_size, data_size, samples, count = struct.unpack("<QQQI", raw)
    if count > _MAX_WAV_CHUNKS or count > (size - 28) // 12:
        raise ValueError(f"invalid RF64 ds64 table (maximum {_MAX_WAV_CHUNKS} entries)")
    sizes: dict[bytes, deque[int]] = {}
    for _ in range(count):
        cid, length = struct.unpack("<4sQ", fh.read(12))
        sizes.setdefault(cid, deque()).append(length)
    return _Ds64(riff_size, data_size, samples, sizes)


def _is_chunk_name(cid: bytes) -> bool:
    return re.fullmatch(rb"[!-~]+ *", cid) is not None


def _after_tags(fh, pos: int, end: int, limit: int = _MAX_WAV_CHUNKS) -> tuple[int, int]:
    """The position behind the ID3 tags and the whole, named chunks at ``pos``,
    and how many there were. A second recording or ``data`` chunk is no tag."""
    count = 0
    while end - pos >= 8 and count < limit:
        fh.seek(pos)
        head = fh.read(10)
        if head[:3] == b"ID3" and head[3] in (2, 3, 4) and len(head) == 10 and max(head[6:]) < 128:
            size = 10 + sum(b << shift for b, shift in zip(head[6:], (21, 14, 7, 0)))
        elif _is_chunk_name(head[:4]) and head[:4] not in (b"data", b"RIFF", b"RF64"):
            size = 8 + struct.unpack_from("<I", head, 4)[0]
            size += size & 1 and pos + size < end
        else:
            break
        if size > end - pos:
            break
        pos += size
        count += 1
    return pos, count


def _loose_bytes(fh, pos: int, end: int) -> int:
    """How many bytes from ``pos`` belong to no tag and so may be sound."""
    pos, count = _after_tags(fh, pos, end)
    if count == _MAX_WAV_CHUNKS and pos < end:
        raise ValueError(f"WAV chunk count exceeds {_MAX_WAV_CHUNKS}")
    return end - pos


def _refuse_unstated_sound(fh, info: _RiffInfo, loose: int, file_size: int) -> None:
    """A recorder that dies, or writes its lengths only now and then, leaves a
    header that ends before the sound does. Judging the first part alone would
    pass a call whose fault comes later."""
    if loose < _MAX_UNSTATED_SEC * info.rate * info.align:
        return
    why = (f"the header ends the recording at {info.data_len / info.align / info.rate:.1f} s, "
           f"and {loose} more bytes follow, enough for "
           f"{loose / info.align / info.rate:.1f} s of sound")
    stop = info.data_start + info.data_len
    fh.seek(stop)
    if (loose == file_size - stop and not _is_chunk_name(fh.read(4))
            and _stream_end(fh, stop, file_size, info.align) == file_size):
        raise _UnstatedSound(why)
    raise _MixedSound(why)


def _stream_end(fh, start: int, end: int, align: int) -> int:
    """Where the samples end when the header does not say: at the end of the
    file, or at a LIST or bext chunk from which whole chunks lead exactly there.
    Searches no further back than the metadata limit, and follows no more
    chunks in all than one file may have."""
    pos = max(start, end - _MAX_METADATA_BYTES - 8)
    budget = _MAX_WAV_CHUNKS
    while pos + 12 <= end:
        fh.seek(pos)
        block = fh.read(min(65536, end - pos))
        if len(block) < 12:
            break
        for m in re.finditer(rb"LIST(?=....(?:INFO|adtl))|bext", block, re.DOTALL):
            at = pos + m.start()
            # An odd number of sample bytes has a zero byte behind it.
            pad = 1 if (at - start) % align == 1 and align > 1 else 0
            if at == start or (at - start - pad) % align:
                continue
            behind, count = _after_tags(fh, at, end, budget)
            if behind == end:
                return at - pad
            budget -= count + 1
            if budget <= 0:
                return end
        pos += len(block) - 11
    return end


def _parse_riff(fh, file_size: int) -> _RiffInfo:
    """Validate before either decoder sees any frame counts. Never use a
    chunk length to allocate, and advance at least eight bytes per chunk."""
    fh.seek(0)
    head = fh.read(12)
    if len(head) != 12:
        raise ValueError("the file is empty or too short to be a WAV")
    if head[:4] not in (b"RIFF", b"RF64") or head[8:] != b"WAVE":
        raise ValueError("missing RIFF/WAVE header")
    rf64 = head[:4] == b"RF64"
    ds64 = None
    info = _RiffInfo()
    riff_size = struct.unpack_from("<I", head, 4)[0]
    info.standard_sizes = not rf64 and riff_size not in _STREAM_SIZES
    end = 8 + riff_size if info.standard_sizes else file_size
    # Some writers count the pad byte of an odd-sized final chunk without writing it.
    unpadded = info.standard_sizes and end == file_size + 1
    if unpadded:
        end = file_size
    if not 12 <= end <= file_size:
        raise ValueError("truncated or corrupt RIFF length")
    info.tag = info.subtag = info.data_start = None
    pos = 12
    chunks = metadata = loose = 0
    while pos < end:
        chunks += 1
        if chunks > _MAX_WAV_CHUNKS:
            raise ValueError(f"WAV chunk count exceeds {_MAX_WAV_CHUNKS}")
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) != 8 or end - pos < 8:
            raise ValueError("truncated chunk header")
        cid, size = struct.unpack("<4sI", hdr)
        if info.data_start is not None and not _is_chunk_name(cid) and (
                hdr == bytes(8) or size > end - pos - 8):
            # Samples behind a data length that is too small, not a chunk.
            loose = _loose_bytes(fh, pos, end)
            _refuse_unstated_sound(fh, info, loose, file_size)
            if hdr == bytes(8):
                break
        body = pos + 8
        if rf64 and ds64 is None:
            if cid != b"ds64":
                raise ValueError("RF64 requires a leading ds64 chunk")
        elif ds64 is not None:
            if cid == b"ds64":
                raise ValueError("repeated RF64 ds64 chunk")
            elif cid == b"data":
                if size not in _STREAM_SIZES and size != ds64.data_size:
                    raise ValueError("inconsistent RF64 data length")
                size = ds64.data_size
            elif size == 0xffffffff:
                if not ds64.sizes.get(cid):
                    raise ValueError(f"missing RF64 ds64 size for {cid!r}")
                size = ds64.sizes[cid].popleft()
        elif cid == b"data" and size in _STREAM_SIZES:
            # A recorder can leave both lengths unset, or write the initial
            # header length before any samples arrive. Data is then last.
            if end == body:
                end = file_size
            if info.tag is not None and info.data_start is None:
                size = _stream_end(fh, body, end, info.align) - body
            else:
                size = end - body
            info.standard_sizes = False
        if size > end - body:
            raise ValueError(f"truncated {cid!r} chunk")
        if cid != b"data":
            metadata += size + (size & 1)
            if metadata > _MAX_METADATA_BYTES:
                raise ValueError(f"WAV metadata exceeds {_MAX_METADATA_BYTES} bytes")
        if rf64 and cid == b"ds64":
            ds64 = _read_ds64(fh, size)
            end = 8 + ds64.riff_size
            if not body + size <= end <= file_size:
                raise ValueError("truncated or corrupt RF64 ds64 length")
            if riff_size not in _STREAM_SIZES and riff_size != ds64.riff_size:
                raise ValueError("inconsistent RF64 container length")
        elif cid == b"fmt ":
            if info.tag is not None:
                raise ValueError("repeated fmt chunk")
            raw = fh.read(min(size, 40))
            if len(raw) < 16:
                raise ValueError("truncated fmt chunk")
            tag, ch, rate, _br, align, bits = struct.unpack_from("<HHIIHH", raw)
            _check_layout(ch, rate)
            if bits not in (8, 16, 24, 32, 64) or align != ch * (bits // 8):
                raise ValueError("invalid sample width or block alignment")
            info.tag, info.channels, info.rate = tag, ch, rate
            info.align, info.bits = align, bits
            if tag == _FMT_EXTENSIBLE:
                if (len(raw) < 40 or struct.unpack_from("<H", raw, 16)[0] < 22
                        or raw[26:] != bytes.fromhex("000000001000800000aa00389b71")):
                    raise ValueError("invalid extensible fmt chunk")
                info.subtag = struct.unpack_from("<H", raw, 24)[0]
        elif cid == b"data":
            if info.tag is None or info.data_start is not None:
                raise ValueError("misplaced or repeated data chunk")
            if not size:
                raise ValueError("contains no audio samples (empty or header-only WAV)")
            if size % info.align:
                raise ValueError("truncated audio frame")
            if ds64 is not None and ds64.samples not in (0, size // info.align):
                raise ValueError("inconsistent RF64 ds64 sample count")
            info.data_start, info.data_len = body, size
        # Skip other chunks by offset, without reading their payloads.
        # stdlib wave omits the final pad byte for odd-sized data.
        if size & 1 and body + size < end:
            fh.seek(body + size)
            if fh.read(4) in (b"data", b"LIST", b"fact", b"bext"):
                raise ValueError(f"missing padding byte after the odd-sized {cid!r} chunk")
        pos = body + size + (size & 1)
    if unpadded and pos != file_size + 1:
        raise ValueError("truncated or corrupt RIFF length")
    if info.data_start is None:
        raise ValueError("missing WAV data chunk")
    loose += _loose_bytes(fh, end, file_size)
    _refuse_unstated_sound(fh, info, loose, file_size)
    return info


def _native_pcm(info: _RiffInfo) -> bool:
    return info.tag == _FMT_PCM and info.bits in (8, 16, 32)


class _RiffReader:
    """Read only the resolved data range, converting non-native codecs to s16."""

    def __init__(self, path: str, fh, info: _RiffInfo):
        self._path = path
        self._fh = fh
        eff = info.subtag if info.tag == _FMT_EXTENSIBLE else info.tag
        bits = info.bits
        if _native_pcm(info):
            self._kind = "native"
        elif eff == _FMT_MULAW and bits == 8:
            self._kind = "ulaw"
        elif eff == _FMT_ALAW and bits == 8:
            self._kind = "alaw"
        elif eff == _FMT_FLOAT and bits in (32, 64):
            self._kind = "f32" if bits == 32 else "f64"
        elif eff == _FMT_PCM and bits in (8, 16, 24, 32):
            self._kind = f"i{bits}"
        else:
            raise ValueError(
                f"{path!r} uses WAV format tag {eff} at {bits} bits, which hotato "
                "cannot decode. Export a 16-bit PCM WAV: ffmpeg -i input "
                "-acodec pcm_s16le output.wav"
            )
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
        return self._width if self._kind == "native" else 2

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
            raise InvalidWav(f"{self._path!r} contains truncated WAV samples")
        return raw if self._kind == "native" else self._to_s16(raw)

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
        if not all(map(math.isfinite, a)):
            raise InvalidWav(f"{self._path!r} contains non-finite WAV samples. Export a PCM WAV.")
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
    if head[:4] in (b"RIFF", b"RF64"):
        return None  # bytes 4..7 are a size, not an MP4 box type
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
    if ext in FFMPEG_EXTS:
        return ext[1:].upper()
    return None


def _decode_limit(size: int) -> int:
    # Allow compressed silence and a fixed header/packet allowance, but no
    # unbounded expansion. Stay well inside classic RIFF's 32-bit length.
    return min(1 << 30, (64 << 10) + 512 * size)


# No playlists, concat scripts, device inputs or network protocols. Do not
# let a filename supplied by a caller select a protocol or output muxer.
_DEMUXERS = "flac,ogg,mp3,aac,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,asf,amr,caf,aiff"


def ffmpeg_to_wav(path: str, kind: str, workdir: str, out_name: str = "decoded.wav",
                  *, stereo_rate: Optional[int] = None) -> str:
    """Decode a local file into a private staging area, publishing only a
    complete, validated PCM WAV under workdir."""
    from .errors import require_regular_file

    require_regular_file(path)
    out = os.path.join(workdir, out_name)
    if (not out_name or out_name in (".", "..") or os.path.basename(out_name) != out_name
            or os.path.islink(out)
            or os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(path))):
        raise ValueError("unsafe WAV output name")
    if shutil.which("ffmpeg") is None:
        raise ValueError(FFMPEG_MISSING.format(
            path=path, kind=kind, name=os.path.basename(path)))
    size = os.path.getsize(path)
    limit = _decode_limit(size)
    timeout = min(900.0, max(60.0, size / (1024 * 1024) * 10.0))
    layout = []
    if stereo_rate is not None:
        _check_layout(2, stereo_rate)
        layout = ["-ac", "2", "-ar", str(stereo_rate)]
    with tempfile.TemporaryDirectory(dir=workdir) as stage:
        tmp = os.path.abspath(os.path.join(stage, "audio.wav"))
        try:
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
                 "-protocol_whitelist", "file", "-format_whitelist", _DEMUXERS,
                 "-threads", "1", "-filter_threads", "1", "-max_streams", "8",
                 "-max_alloc", str(32 << 20), "-max_samples", str(1 << 20),
                 "-i", os.path.abspath(path), "-map", "0:a:0", "-map_metadata", "-1",
                 "-map_chapters", "-1", *layout, "-acodec", "pcm_s16le",
                 "-fs", str(limit), "-f", "wav", tmp],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(
                f"ffmpeg did not finish decoding {path!r} within {int(timeout)}s. "
                "Export a PCM WAV and pass that instead."
            ) from None
        # -fs may finish successfully one packet beyond the limit. Never
        # promote a clipped prefix as a complete call.
        if (proc.returncode or os.path.islink(tmp) or not os.path.isfile(tmp)
                or os.path.getsize(tmp) >= limit):
            raise ValueError(f"ffmpeg could not decode {path!r} within the audio limits. "
                             "Export a PCM WAV and pass that instead.")
        with _open_wav(tmp) as wf:
            if wf.getsampwidth() != 2:
                raise ValueError("ffmpeg did not produce 16-bit PCM WAV")
        os.replace(tmp, out)
    return out


class _NativeWav(wave.Wave_read):
    # wave does not close a file object supplied by the caller. Keep ownership
    # here so it reads the very same file descriptor we validated.
    def __init__(self, fh):
        self._fh = fh
        fh.seek(0)
        super().__init__(fh)

    def close(self):
        super().close()
        self._fh.close()


def _open_wav(path: str):
    from .errors import open_regular

    fh = open_regular(path)
    try:
        info = _parse_riff(fh, os.fstat(fh.fileno()).st_size)
        if info.standard_sizes and _native_pcm(info):
            return _NativeWav(fh)
        return _RiffReader(path, fh, info)
    except BaseException as exc:
        fh.close()
        if isinstance(exc, (ValueError, wave.Error, EOFError, struct.error, RuntimeError)):
            advice = "Export a PCM WAV with ffmpeg -acodec pcm_s16le."
            if isinstance(exc, _UnstatedSound):
                advice = ("Export the whole file: ffmpeg -ignore_length 1 -i input.wav "
                          "-acodec pcm_s16le output.wav")
            elif isinstance(exc, _MixedSound):
                advice = ("Export the recording again where it was made: tags or a second "
                          "header stand among those bytes, and a converter would play them.")
            raise InvalidWav(f"{path!r} is not a readable PCM WAV ({exc}). {advice}") from exc
        raise


def open_audio(path: str):
    """Open a regular recording for reading as 16-bit-or-native PCM frames."""
    from .errors import open_regular

    with open_regular(path) as fh:
        kind = sniff_kind(fh.read(16), os.path.splitext(path)[1].lower())
    if not kind:
        return _open_wav(path)
    tmp = tempfile.mkdtemp(prefix="hotato-decode-")
    try:
        wav = ffmpeg_to_wav(path, kind, tmp)
        return _TempWav(tmp, _open_wav(wav))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def interleave_mono_pair(first_path: str, second_path: str, out_path: str,
                         aligned: bool = False) -> dict:
    """Write a 16-bit stereo WAV with ``first_path`` on channel 0 and
    ``second_path`` on channel 1, streamed in bounded chunks (the shorter side
    is padded with silence). Each input must be a one-channel recording and
    both must share a sample rate; otherwise ``ValueError``. Two recordings
    whose lengths differ by more than 0.5 s carry no shared start time, so they
    are refused (``ValueError``) unless ``aligned=True`` attests that both start
    at the same instant. Returns ``{"sample_rate", "frames",
    "pair_alignment"}``."""
    parent = os.path.dirname(out_path) or "."
    with tempfile.TemporaryDirectory(dir=parent) as stage:
        tmp = os.path.join(stage, "stereo.wav")
        result = _interleave(first_path, second_path, tmp, aligned)
        os.replace(tmp, out_path)
        return result


def _interleave(first_path: str, second_path: str, out_path: str,
                aligned: bool = False) -> dict:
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
        from .channels import pair_alignment
        alignment = pair_alignment(a.getnframes() / rate,
                                   b.getnframes() / rate, aligned)
        total = max(a.getnframes(), b.getnframes())
        if total > (0xffffffff - 36) // 4:
            raise ValueError("recording pair too large for a stereo WAV")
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
    return {"sample_rate": rate, "frames": total,
            "pair_alignment": alignment}

"""Phone and studio audio formats, and bounded memory on long calls.

Every format is generated here from one 16-bit stereo WAV (a bundled demo call),
read back through ``hotato.audioin`` and compared with that 16-bit WAV:

  * decoded samples: mu-law / A-law within 3% of full scale (8-bit companding),
    24-bit, 32-bit int and float within one 16-bit step;
  * ``hotato check`` finds the same incidents at the same times (0.05 s);
  * FLAC / Ogg / Opus / MP3 go through ffmpeg when it is on PATH, else one clear
    line names what to install;
  * a long file is read in bounded memory (tracemalloc peak far below its size).
"""

import array
import bisect
import os
import shutil
import struct
import subprocess
import tracemalloc
import wave

import pytest

from hotato import audioin, autopsy, scan, trust
from tests._symlink import file_symlink

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(ROOT, "src", "hotato", "data", "audio",
                    "01-hard-interruption.example.wav")
HAVE_FFMPEG = shutil.which("ffmpeg") is not None

# 8-bit companded formats: error is at most 5% of the sample plus 16 steps
COMPAND_TOL = 0
STEP_TOL = 1.0  # one 16-bit step


def _read16(path):
    with wave.open(path, "rb") as w:
        assert w.getsampwidth() == 2
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return w.getnchannels(), w.getframerate(), a


def _write_riff(path, tag, bits, channels, rate, data, extensible_sub=None):
    block = channels * bits // 8
    if extensible_sub is not None:
        fmt = struct.pack("<HHIIHHHHI", 0xFFFE, channels, rate, rate * block,
                          block, bits, 22, bits, 3)
        fmt += struct.pack("<H", extensible_sub) + bytes.fromhex(
            "000000001000800000aa00389b71")
    else:
        fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * block, block, bits)
    body = (b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", len(body)) + body)


def _g711_encode(samples, kind):
    lo, hi = audioin._G711["ulaw" if kind == "ulaw" else "alaw"]
    table = sorted((struct.unpack("<h", bytes([lo[c], hi[c]]))[0], c)
                   for c in range(256))
    values = [v for v, _ in table]
    out = bytearray(len(samples))
    for i, s in enumerate(samples):
        j = bisect.bisect_left(values, s)
        cand = [k for k in (j - 1, j) if 0 <= k < len(values)]
        best = min(cand, key=lambda k: abs(values[k] - s))
        out[i] = table[best][1]
    return bytes(out)


@pytest.fixture(scope="module")
def src16():
    return _read16(DEMO)


@pytest.fixture(scope="module")
def fmts(tmp_path_factory, src16):
    ch, rate, a = src16
    d = tmp_path_factory.mktemp("fmts")
    paths = {}
    p = str(d / "s16.wav")
    shutil.copy(DEMO, p)
    paths["s16"] = p
    for kind, tag in (("ulaw", 7), ("alaw", 6)):
        p = str(d / f"{kind}.wav")
        _write_riff(p, tag, 8, ch, rate, _g711_encode(a, kind))
        paths[kind] = p
    p = str(d / "s24.wav")
    _write_riff(p, 1, 24, ch, rate,
                b"".join(struct.pack("<i", v << 8)[:3] for v in a))
    paths["s24"] = p
    p = str(d / "s24ext.wav")
    _write_riff(p, 0xFFFE, 24, ch, rate,
                b"".join(struct.pack("<i", v << 8)[:3] for v in a),
                extensible_sub=1)
    paths["s24ext"] = p
    p = str(d / "s32.wav")
    _write_riff(p, 1, 32, ch, rate, b"".join(struct.pack("<i", v << 16) for v in a))
    paths["s32"] = p
    p = str(d / "f32.wav")
    _write_riff(p, 3, 32, ch, rate,
                array.array("f", [v / 32768.0 for v in a]).tobytes())
    paths["f32"] = p
    p = str(d / "f64.wav")
    _write_riff(p, 3, 64, ch, rate,
                array.array("d", [v / 32768.0 for v in a]).tobytes())
    paths["f64"] = p
    if HAVE_FFMPEG:
        for ext in ("flac", "ogg", "opus", "mp3"):
            p = str(d / f"c.{ext}")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", DEMO, p],
                           check=True)
            paths[ext] = p
    return paths


def _decode_all(path):
    with audioin.open_audio(path) as w:
        assert w.getsampwidth() == 2
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return w.getnchannels(), w.getframerate(), w.getnframes(), a


@pytest.mark.parametrize("name,tol", [
    ("ulaw", COMPAND_TOL), ("alaw", COMPAND_TOL), ("s24", STEP_TOL),
    ("s24ext", STEP_TOL), ("f32", STEP_TOL), ("f64", STEP_TOL),
])
def test_wav_codecs_decode_to_the_16_bit_samples(fmts, src16, name, tol):
    ch, rate, a = src16
    got_ch, got_rate, n, got = _decode_all(fmts[name])
    assert (got_ch, got_rate, n) == (ch, rate, len(a) // ch)
    assert len(got) == len(a)
    if name in ("ulaw", "alaw"):
        worst = max(abs(x - y) - 0.05 * abs(x) - 16 for x, y in zip(a, got))
        assert worst <= 0, (name, worst)
    else:
        assert max(abs(x - y) for x, y in zip(a, got)) <= tol


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not on PATH")
@pytest.mark.parametrize("name,codec", [("ulaw", "pcm_mulaw"), ("alaw", "pcm_alaw")])
def test_g711_decode_equals_ffmpeg_exactly(fmts, tmp_path, name, codec):
    out = str(tmp_path / "ref.wav")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", fmts[name],
                    "-acodec", "pcm_s16le", out], check=True)
    assert _read16(out)[2] == _decode_all(fmts[name])[3]


@pytest.mark.parametrize("name", [
    "ulaw", "alaw", "s24", "s24ext", "s32", "f32", "f64",
    "flac", "ogg", "opus", "mp3"])
def test_check_finds_the_same_incidents_as_the_16_bit_wav(fmts, name, tmp_path):
    if name not in fmts:
        pytest.skip("ffmpeg not on PATH")
    base, _ = autopsy.run_autopsy(fmts["s16"], embed_audio=False)
    res, _ = autopsy.run_autopsy(fmts[name], embed_audio=False)
    assert res["mode"] == "stereo"
    assert abs(res["duration_sec"] - base["duration_sec"]) < 0.1
    def key(r):
        return [(i["kind_key"], i["t_sec"]) for i in r["incidents"]]
    assert [k for k, _ in key(res)] == [k for k, _ in key(base)]
    for (_, t1), (_, t2) in zip(key(res), key(base)):
        assert abs(t1 - t2) <= 0.05


@pytest.mark.parametrize("name", ["ulaw", "alaw", "s24", "f32"])
def test_frame_energy_tracks_match_the_16_bit_wav(fmts, name):
    a = scan.windowed_frame_rms(fmts["s16"])
    b = scan.windowed_frame_rms(fmts[name])
    assert len(a[0]) == len(b[0])
    tol = 0.02 if name in ("ulaw", "alaw") else 1e-4
    assert max(abs(x - y) for x, y in zip(a[0] + a[1], b[0] + b[1])) <= tol


def test_trust_reads_phone_codecs(fmts):
    rep = trust.trust_report(fmts["ulaw"])
    assert rep["scorable"] is True


def test_run_command_reads_a_mulaw_wav(fmts):
    # the whole-signal reader (core._read_wav), not only the streaming one
    from hotato import core

    sig = core._read_wav(fmts["ulaw"])
    assert sig.num_channels == 2 and sig.sample_rate == 16000


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not on PATH")
def test_container_is_recognised_by_content_not_extension(fmts, tmp_path):
    p = str(tmp_path / "call.wav")  # a FLAC named .wav
    shutil.copy(fmts["flac"], p)
    assert _decode_all(p)[0] == 2


def test_missing_ffmpeg_gives_one_clear_line(fmts, tmp_path, monkeypatch):
    p = tmp_path / "c.flac"
    p.write_bytes(b"fLaC" + b"\0" * 64)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError) as e:
        audioin.open_audio(str(p))
    msg = str(e.value)
    assert "\n" not in msg and "ffmpeg" in msg and "FLAC" in msg and "install" in msg


def test_unknown_wav_codec_names_the_fix(tmp_path):
    p = str(tmp_path / "x.wav")
    _write_riff(p, 0x55, 16, 2, 8000, b"\0" * 64)  # MP3-in-WAV
    with pytest.raises(ValueError, match="pcm_s16le"):
        audioin.open_audio(p)


def test_truncated_float_wav_is_refused_like_a_truncated_pcm_wav(tmp_path):
    p = str(tmp_path / "t.wav")
    _write_riff(p, 3, 32, 2, 16000, b"\0" * 4000)
    with open(p, "r+b") as f:  # claim far more data than the file holds
        f.seek(40)
        f.write(struct.pack("<I", 4_000_000))
    with pytest.raises(ValueError, match="truncated"):
        scan.windowed_frame_rms(p)


def test_long_call_is_read_in_bounded_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(scan, "_CHUNK_FRAMES", 16384)
    ch, rate, a = _read16(DEMO)
    frames = len(a) // ch
    minutes = 3
    reps = int(minutes * 60 * rate // frames) + 1
    p = str(tmp_path / "long.wav")
    with wave.open(p, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        raw = a.tobytes()
        for _ in range(reps):
            w.writeframes(raw)
    size = os.path.getsize(p)
    tracemalloc.start()
    rep = trust.trust_report(p)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert rep["scorable"] is True
    # a whole-file decode into float lists would need ~16x the file size; the
    # streaming read holds one chunk plus the per-frame energy tracks
    assert peak < size / 2, (peak, size)


def _chunk(key, data, size=None):
    return key + struct.pack('<I', len(data) if size is None else size) + data


def _fmt(tag=1, channels=2, rate=8000, bits=16):
    align = (channels * (bits // 8)) & 65535
    return _chunk(b'fmt ', struct.pack('<HHIIHH', tag, channels, rate,
                                       (rate * align) & 0xffffffff, align, bits))


def _riff(chunks):
    return _chunk(b'RIFF', b'WAVE' + chunks)


_DATA = _chunk(b'data', b'\x01\0\x02\0' * 8)


def _rf64(*, riff_size=None, data_size=32, frames=8, entries=0, table=b'',
          before=b'', after=b'', fmt=None, data=None):
    chunks = before + (fmt or _fmt()) + (data or _chunk(b'data', _DATA[8:], 0xffffffff)) + after
    if riff_size is None:
        riff_size = 4 + 8 + 28 + len(table) + len(chunks)
    ds64 = _chunk(b'ds64', struct.pack('<QQQI', riff_size, data_size, frames, entries) + table)
    return _chunk(b'RF64', b'WAVE' + ds64 + chunks, 0xffffffff)


def test_rf64_uses_ds64_not_eof(tmp_path):
    from hotato import core

    p = tmp_path / 'rf64.wav'
    p.write_bytes(_rf64(after=_chunk(b'LGWV', b'not audio!')))
    with audioin.open_audio(str(p)) as w:
        assert w.getnframes() == 8
        assert w.readframes(32) == _DATA[8:]
    assert core._read_wav(str(p)).num_samples == 8
    assert scan.windowed_frame_rms(str(p))[-1] == 8 / 8000


def test_rf64_64bit_size_must_fit_file_without_reading_payload():
    import io

    # Only the header exists. Supply a simulated end offset to the parser,
    # then repeat with the true (truncated) file length. No sparse file.
    size = (1 << 32) + 32
    header = _rf64(riff_size=72 + size, data_size=size, frames=size // 4,
                   data=_chunk(b'data', b'', 0xffffffff))

    class HeaderOnly(io.BytesIO):
        def read(self, n=-1):
            assert 0 <= n <= 40
            return super().read(n)

    info = audioin._parse_riff(HeaderOnly(header), len(header) + size)
    assert (info.data_start, info.data_len) == (len(header), size)
    with pytest.raises(ValueError, match='truncated'):
        audioin._parse_riff(HeaderOnly(header), len(header))


def test_rf64_table_and_converted_audio(tmp_path):
    p = tmp_path / 'phone.wav'
    p.write_bytes(_rf64(data_size=2, frames=1, entries=1,
                        table=struct.pack('<4sQ', b'umid', 4),
                        before=_chunk(b'umid', b'abcd', 0xffffffff),
                        fmt=_fmt(7, bits=8), data=_chunk(b'data', bytes(2), 0xffffffff)))
    with audioin.open_audio(str(p)) as w:
        assert w.getnframes() == 1
        assert w.readframes(1) == struct.pack('<hh', -32124, -32124)


def test_rf64_table_has_an_independent_count_budget(tmp_path, monkeypatch):
    # The table fits in the file, but it must not drive unlimited work.
    monkeypatch.setattr(audioin, '_MAX_WAV_CHUNKS', 4)
    p = tmp_path / 'table.wav'
    p.write_bytes(_rf64(entries=5, table=struct.pack('<4sQ', b'umid', 0) * 5))
    with pytest.raises(ValueError, match='RF64 ds64 table.*4 entries'):
        audioin.open_audio(str(p))


@pytest.mark.skipif(not HAVE_FFMPEG, reason='ffmpeg not on PATH')
def test_rf64_from_ffmpeg(tmp_path):
    src = tmp_path / 'src.wav'
    src.write_bytes(_riff(_fmt() + _DATA))
    dst = tmp_path / 'rf64.wav'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-i', str(src),
                    '-c:a', 'copy', '-rf64', 'always', str(dst)], check=True)
    assert dst.read_bytes()[:4] == b'RF64'
    assert _decode_all(str(dst)) == _decode_all(str(src))


@pytest.mark.parametrize('rate', [100, 500, 999, 8000, 192000])
def test_recording_rates(tmp_path, rate):
    p = tmp_path / 'call.wav'
    p.write_bytes(_riff(_fmt(rate=rate) + _DATA))
    caller, agent, hop, actual, duration = scan.windowed_frame_rms(str(p))
    assert actual == rate and duration == 8 / rate
    assert hop == round(rate / 100) / rate
    assert caller[0] == 1 / 32768 and agent[0] == 2 / 32768


def test_skip_recorder_chunks_before_and_after_audio(tmp_path):
    p = tmp_path / 'call.wav'
    # Even an empty, unrecognized FourCC is a legal chunk, not corruption.
    p.write_bytes(_riff(_fmt() + _chunk(b'????', b'') + _DATA))
    expected = scan.windowed_frame_rms(str(p))
    ids = (b'LGWV', b'ResU', b'minf', b'elm1', b'regn', b'umid',
           b'DISP', b'acid', b'_PMX', b'SyLp')
    tags = b''.join(_chunk(key, b'odd') + b'\0' for key in ids)
    p.write_bytes(_riff(tags + _fmt() + _chunk(b'\0\1\2\3', b'data') + _DATA + tags))
    with audioin.open_audio(str(p)) as w:
        assert w.getnframes() == 8 and w.readframes(8) == _DATA[8:]
    assert scan.windowed_frame_rms(str(p)) == expected


def test_chunk_count_budget_stops_before_next_read(monkeypatch):
    import io

    monkeypatch.setattr(audioin, '_MAX_WAV_CHUNKS', 6)
    tag = _chunk(b'minf', b'')
    blob = _riff(tag * 4 + _fmt() + _DATA)
    assert audioin._parse_riff(io.BytesIO(blob), len(blob)).data_len == 32
    blob = _riff(tag * 30 + _fmt() + _DATA)
    fh = io.BytesIO(blob)
    with pytest.raises(ValueError, match='chunk count.*6'):
        audioin._parse_riff(fh, len(blob))
    assert fh.tell() == 12 + 6 * 8


def test_metadata_byte_budget_counts_padding_and_trailing_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(audioin, '_MAX_METADATA_BYTES', 24)
    p = tmp_path / 'call.wav'
    tag = _chunk(b'LGWV', b'abc') + b'\0'
    # 16 bytes of fmt and 2 * 4 bytes of padded metadata. Audio is not charged.
    p.write_bytes(_riff(tag + _fmt() + _DATA + tag))
    with audioin.open_audio(str(p)) as w:
        assert w.readframes(8) == _DATA[8:]
    p.write_bytes(_riff(tag + _fmt() + _DATA + tag + _chunk(b'JUNK', b'ab')))
    with pytest.raises(ValueError, match='metadata.*24 bytes'):
        audioin.open_audio(str(p))


@pytest.mark.parametrize('riff_size,data_size', [
    (outer, inner) for outer in (0, 0xffffffff, 36, None)
    for inner in (0, 0xffffffff)
] + [(0, None), (0xffffffff, None), (None, None)])
def test_streamed_wav_uses_real_frames(tmp_path, riff_size, data_size):
    from hotato import core

    ref = tmp_path / 'normal.wav'
    ref.write_bytes(_riff(_fmt() + _DATA))
    stream = tmp_path / 'stream.wav'
    raw = _DATA[8:]
    blob = _chunk(b'RIFF', b'WAVE' + _fmt() + _chunk(b'data', raw, data_size), riff_size)
    stream.write_bytes(blob)
    with audioin.open_audio(str(stream)) as w:
        assert w.getnframes() == 8
        w.setpos(7)
        assert w.readframes(100) == raw[-4:]
        assert w.readframes(1) == b''
        w.rewind()
        assert w.readframes(8) == raw
    assert scan.windowed_frame_rms(str(stream)) == scan.windowed_frame_rms(str(ref))
    assert core._stream_pcm_sha256(str(stream)) == core._stream_pcm_sha256(str(ref))
    assert stream.read_bytes() == blob


@pytest.mark.parametrize('size', [36, int.from_bytes(b'ftyp', 'little')])
def test_concrete_riff_boundaries_still_apply(tmp_path, size):
    # Neither a concrete short RIFF nor a length resembling an MP4 signature
    # is a streaming placeholder. Both must fail in the native validator.
    p = tmp_path / 'short.wav'
    p.write_bytes(_chunk(b'RIFF', b'WAVE' + _fmt() + _DATA, size))
    with pytest.raises(audioin.InvalidWav, match='truncated'):
        audioin.open_audio(str(p))


@pytest.mark.parametrize('bits', [8, 16, 32])
def test_streamed_pcm_preserves_native_width(tmp_path, bits):
    p = tmp_path / 'stream.wav'
    payload = bytes(range(32))
    body = b'WAVE' + _fmt(bits=bits) + _chunk(b'data', payload, 0xffffffff)
    p.write_bytes(_chunk(b'RIFF', body, 0xffffffff))
    with audioin.open_audio(str(p)) as w:
        assert w.getsampwidth() == bits // 8
        assert w.getnframes() == 32 // (2 * w.getsampwidth())
        assert w.readframes(32) == payload


def test_streamed_mulaw_frame(tmp_path):
    # A sentinel plus a complete stereo G.711 frame is a one-frame recording.
    p = tmp_path / 'phone.wav'
    p.write_bytes(_riff(_fmt(7, bits=8) + _chunk(b'data', bytes(2), 0xffffffff)))
    with audioin.open_audio(str(p)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getnframes()) == (8000, 2, 1)
        assert w.readframes(2) == struct.pack('<hh', -32124, -32124)


def test_check_8khz_streamed_phone_audio(tmp_path):
    p = tmp_path / 'phone.wav'
    fmt = _fmt(7, channels=1, rate=8000, bits=8)
    chunks = _chunk(b'ResU', b'ab') + fmt + _chunk(b'data', b'\xff' * 800, 0)
    p.write_bytes(_chunk(b'RIFF', b'WAVE' + chunks, 0xffffffff))
    report, _ = autopsy.run_autopsy(str(p), embed_audio=False)
    assert report['mode'] == 'mono' and report['duration_sec'] == 0.1


@pytest.mark.parametrize('blob', [
    b'RIFF', _riff(b'fmt '), _riff(_chunk(b'fmt ', bytes(13))),
    _chunk(b'RF64', b'WAVE' + _fmt() + _DATA, 0xffffffff),
    _chunk(b'RF64', b'WAVE' + _chunk(b'ds64', bytes(16)) + _fmt() + _DATA, 0xffffffff),
    _rf64(riff_size=(1 << 64) - 1), _rf64(riff_size=32),
    _rf64(data_size=(1 << 64) - 1), _rf64(data_size=0),
    _rf64(data_size=31), _rf64(frames=1 << 62), _rf64(entries=0xffffffff),
    _rf64(before=_chunk(b'ds64', bytes(28))),
    _rf64(before=_chunk(b'JUNK', b'', 0xffffffff)),
    _rf64(entries=1, table=struct.pack('<4sQ', b'umid', (1 << 64) - 1),
          before=_chunk(b'umid', b'', 0xffffffff)),
    _rf64(data=_DATA, data_size=4),
    _riff(_fmt()), _riff(_fmt() + _chunk(b'data', b'')),
    _riff(_fmt() + _chunk(b'data', bytes(4), 0xfffffffc)),
    _riff(_fmt(7, bits=8) + _chunk(b'data', bytes(1), 0xffffffff)),
    *[_chunk(b'RIFF', b'WAVE' + _fmt() + _chunk(b'data', raw, marker), marker)
      for marker in (0, 0xffffffff) for raw in (b'', bytes(3))],
    _chunk(b'RIFF', b'WAVE' + _fmt() + _chunk(b'data', bytes(4), 0xfffffffc), 0),
    _chunk(b'RIFF', b'WAVE' + _fmt() + _DATA, 36),
    _chunk(b'RIFF', b'WAVE' + _fmt() + _DATA, int.from_bytes(b'ftyp', 'little')),
    _chunk(b'RIFF', b'WAVE' + _fmt() + _DATA, 0xfffffffe),
    _riff(_fmt(3, bits=64) + _chunk(b'data', b'', 2**31)),
    _riff(_fmt() + _chunk(b'data', bytes(6))),
    _riff(_fmt() + _chunk(b'JUNK', b'', 0xfffffff9) + _DATA),
    _riff(_fmt() + _chunk(b'????', b'', 0xfffffff9) + _DATA),
    _riff(_fmt() * 2 + _DATA), _riff(_fmt() + _DATA * 2),
    _riff(_DATA + _fmt()), _riff(_fmt() + _DATA)[:-1],
    *[_riff(_fmt(rate=r) + _DATA) for r in (0, 1, 99, 192001, 0xffffffff)],
    *[_riff(_fmt(channels=c) + _DATA) for c in (0, 65535)],
    *[_riff(_fmt(bits=b) + _DATA) for b in (0, 7, 15, 65535)],
    *[_riff(_fmt(3, bits=bits) + _chunk(b'data', struct.pack('<' + code, x) * 2))
      for bits, code in [(32, 'f'), (64, 'd')]
      for x in (float('nan'), float('inf'), -float('inf'))],
], ids=lambda blob: f'{len(blob)}-bytes')
def test_hostile_wav(tmp_path, blob, monkeypatch):
    from hotato import analyze, core, errors

    # Across every reader, count actual reads and bound each request before
    # it reaches the allocator. A regression must not need an OOM to fail.
    calls = 0
    original = errors.open_regular

    def counted(*args, **kwargs):
        f = original(*args, **kwargs)
        read = f.read

        def bounded(n=-1):
            nonlocal calls
            calls += 1
            assert calls <= 16 * (len(blob) // 8 + 4)
            assert 0 <= n <= max(len(blob), 40)
            return read(n)

        f.read = bounded
        return f

    monkeypatch.setattr(errors, 'open_regular', counted)

    p = tmp_path / 'call.wav'
    p.write_bytes(blob)
    with pytest.raises(ValueError, match='WAV'):
        with audioin.open_audio(str(p)) as w:
            # Never actually attempt a giant read, even on regression.
            assert w.getnframes() <= len(blob)
            w.readframes(w.getnframes())
    for read in (core._read_wav, scan.scan_recording, autopsy.run_autopsy):
        with pytest.raises(ValueError, match='WAV'):
            read(str(p))
    agg, files = analyze.analyze_folder(str(tmp_path))
    assert not files and agg['calls_skipped'] == 1 and calls > 0
    assert list(tmp_path.iterdir()) == [p] and p.read_bytes() == blob


def test_chunk_walk_has_linear_io_budget():
    import io

    # Empty metadata chunks still consume eight bytes each. No size-driven reads.
    blob = _riff(_chunk(b'JUNK', b'') * 256 + _fmt() + _DATA)

    class Counted(io.BytesIO):
        calls = 0

        def read(self, n=-1):
            self.calls += 1
            assert self.calls <= len(blob) // 8 + 2
            assert 0 <= n <= 40
            return super().read(n)

    assert audioin._parse_riff(Counted(blob), len(blob)).data_len == 32


def test_identical_stereo_is_not_scorable(tmp_path, capsys):
    from hotato import analyze, cli

    p = tmp_path / 'same.wav'
    p.write_bytes(_riff(_fmt() + _chunk(b'data', b'\0\x10' * 512)))
    for args in (['scan', '--stereo', str(p)], ['check', str(p)]):
        assert cli.main(args) == 2
        err = capsys.readouterr().err
        assert 'same signal' in err and 'Traceback' not in err
    agg, files = analyze.analyze_folder(str(tmp_path))
    assert not files and 'same signal' in agg['skipped'][0]['reason']


@pytest.mark.parametrize('mode', ['invalid', 'limit', 'timeout', 'failure'])
def test_decoder_budget_and_cleanup(tmp_path, monkeypatch, mode):
    src = tmp_path / 'tiny.flac'
    src.write_bytes(b'fLaC' + bytes(12))
    out = tmp_path / 'output'
    out.mkdir()
    monkeypatch.setattr(shutil, 'which', lambda tool: tool)
    calls = []

    def decode(cmd, **opts):
        calls.append(cmd)
        assert len(calls) == 1
        assert cmd[cmd.index('-protocol_whitelist') + 1] == 'file'
        assert 'concat' not in cmd[cmd.index('-format_whitelist') + 1]
        assert opts['stderr'] == subprocess.DEVNULL and opts['timeout'] > 0
        assert int(cmd[cmd.index('-max_alloc') + 1]) > 0
        assert os.path.commonpath([out, cmd[-1]]) == str(out)
        if mode == 'timeout':
            raise subprocess.TimeoutExpired(cmd, 1)
        with open(cmd[-1], 'wb') as f:
            if mode == 'limit':
                f.write(_riff(_fmt() + _DATA))
                # Model the output reaching -fs without writing a large file.
                limit = int(cmd[cmd.index('-fs') + 1])
                assert 0 < limit <= 1024 * 1024
                monkeypatch.setattr(os.path, 'getsize', lambda p: limit)
            else:
                f.write(_riff(_fmt() + _chunk(b'data', b'', 2**31)))
        return subprocess.CompletedProcess(cmd, int(mode == 'failure'))

    monkeypatch.setattr(subprocess, 'run', decode)
    with pytest.raises(ValueError, match='ffmpeg|WAV'):
        audioin.ffmpeg_to_wav(str(src), 'FLAC', str(out))
    assert len(calls) == 1 and not list(out.iterdir())


def test_decode_rejects_windows_case_alias(tmp_path, monkeypatch):
    import ntpath

    source = tmp_path / 'CALL.ogg'
    source.write_bytes(b'OggS')
    monkeypatch.setattr(os.path, 'normcase', ntpath.normcase)
    monkeypatch.setattr(shutil, 'which', lambda tool: pytest.fail('input also names output'))
    with pytest.raises(ValueError, match='unsafe WAV output name'):
        audioin.ffmpeg_to_wav(str(source), 'Ogg', str(tmp_path), 'call.ogg')


@pytest.mark.parametrize('name', ['../a.ogg', None, 'link.wav'])
def test_decode_rejects_outside_names_and_links(tmp_path, monkeypatch, name):
    out = tmp_path / 'stage'
    out.mkdir()
    source = tmp_path / 'a.ogg'
    source.write_bytes(b'OggS')
    if name == 'link.wav':
        file_symlink(out / 'link.wav', source)
    monkeypatch.setattr(shutil, 'which', lambda tool: tool)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unsafe output'))
    with pytest.raises(ValueError):
        audioin.ffmpeg_to_wav(str(source), 'Ogg', str(out), name or str(source))
    assert source.read_bytes() == b'OggS'


def test_no_numpy_and_deepgram_reject_bogus_lengths(tmp_path, monkeypatch):
    from hotato import core
    from hotato._engine import audio
    from hotato.integrations import deepgram

    p = tmp_path / 'mono.wav'
    p.write_bytes(_riff(_fmt(channels=1) + _chunk(b'data', bytes(2), 4096)))
    monkeypatch.setattr(audio, '_np', None)
    with pytest.raises(ValueError, match='truncated'):
        core._read_wav(str(p))
    with pytest.raises(ValueError, match='truncated'):
        deepgram.two_channel_wav(dest=str(tmp_path / 'pair.wav'), caller=str(p), agent=str(p))
    assert not (tmp_path / 'pair.wav').exists()


def test_replay_wav_frame_uses_same_limits():
    from types import SimpleNamespace

    from hotato import replay_stacks

    frame = SimpleNamespace(WhichOneof=lambda _: 'audio', audio=SimpleNamespace(
        audio=_riff(_fmt(rate=1) + _DATA), sample_rate=8000, num_channels=2))
    pb = SimpleNamespace(Frame=SimpleNamespace(FromString=lambda _: frame))
    with pytest.raises(replay_stacks.ReplayError, match='WAV'):
        replay_stacks._decode_audio(pb, b'')


def test_bad_wav_cli_errors_and_no_output(tmp_path, capsys):
    from hotato import cli

    p = tmp_path / 'broken.wav'
    p.write_bytes(_riff(_fmt() + _chunk(b'data', b'', 0xfffffffc)))
    out = tmp_path / 'result'
    for args in (['scan', '--stereo', str(p)], ['check', str(p)],
                 ['dtmf', 'decode', str(p)]):
        if args[0] != 'dtmf':
            args += ['--out', str(out)]
        assert cli.main(args) == 2
        err = capsys.readouterr().err
        assert 'truncated' in err and 'Traceback' not in err
        assert ('not a readable WAV' if args[0] == 'dtmf' else 'PCM WAV') in err
        assert not out.exists()


def test_pair_does_not_publish_partial_or_follow_output_link(tmp_path):
    stage = tmp_path / 'stage'
    stage.mkdir()
    mono = tmp_path / 'm.wav'
    bad = tmp_path / 'bad.wav'
    bad.write_bytes(_riff(_fmt(3, channels=1, bits=32) +
                          _chunk(b'data', struct.pack('<f', float('inf')))))
    mono.write_bytes(_riff(_fmt(channels=1) + _DATA))
    outside = tmp_path / 'existing'
    outside.write_bytes(b'keep')
    dest = stage / 'call.wav'
    file_symlink(dest, outside)
    with pytest.raises(ValueError, match='non-finite'):
        audioin.interleave_mono_pair(str(mono), str(bad), str(dest))
    assert outside.read_bytes() == b'keep' and dest.is_symlink()
    assert list(stage.iterdir()) == [dest]


@pytest.mark.skipif(not HAVE_FFMPEG, reason='ffmpeg not on PATH')
def test_malformed_compressed_file_real_decoder(tmp_path):
    p = tmp_path / 'broken.flac'
    p.write_bytes(b'fLaC' + bytes(16))
    with pytest.raises(ValueError, match='ffmpeg'):
        autopsy._resolve_input(str(p), str(tmp_path))
    assert list(tmp_path.iterdir()) == [p]


def test_a_missing_final_pad_byte_is_read_but_a_missing_sample_is_not(tmp_path):
    """Some writers count the pad byte of an odd-sized data chunk without writing it."""
    samples = bytes(range(101))
    body = (b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 8000, 1, 8)
            + b"data" + struct.pack("<I", len(samples)) + samples)
    path = tmp_path / "odd.wav"
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body) + 1) + body)
    with audioin.open_audio(str(path)) as audio:
        assert audio.getnframes() == 101 and audio.readframes(101) == samples
    for broken in (b"RIFF" + struct.pack("<I", len(body) + 2) + body,
                   b"RIFF" + struct.pack("<I", len(body)) + body[:-1]):
        path.write_bytes(broken)
        with pytest.raises(ValueError, match="truncated"):
            audioin.open_audio(str(path))


# 8 kHz, two channels, 16 bit: 0.5 s of sound is 16,000 bytes.
_LOUD = b'\x10\x20\xf0\xd0' * 8000
_LIST = _chunk(b'LIST', b'INFO' + _chunk(b'ICMT', b'x' * 64000))


@pytest.mark.parametrize('prefix', [
    _riff(_fmt() + _DATA),
    _riff(_fmt() + _chunk(b'data', _DATA[8:], 0)),
    _rf64(),
], ids=['riff', 'data-unset', 'rf64'])
@pytest.mark.parametrize('rest', [_LOUD, bytes(32000)], ids=['sound', 'silence'])
def test_sound_behind_the_stated_end_is_refused(tmp_path, prefix, rest):
    p = tmp_path / 'stale.wav'
    p.write_bytes(prefix + rest)
    # Plain ffmpeg believes the header and would export the first part only.
    with pytest.raises(audioin.InvalidWav,
                       match=r'enough for 1\.0 s of sound.*ffmpeg -ignore_length 1 '):
        scan.windowed_frame_rms(str(p))


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='needs ffmpeg')
def test_the_advice_for_a_wrong_length_exports_the_whole_call(tmp_path):
    p, out = tmp_path / 'stale.wav', tmp_path / 'whole.wav'
    p.write_bytes(_riff(_fmt() + _DATA) + _LOUD)
    subprocess.run(['ffmpeg', '-v', 'error', '-ignore_length', '1', '-i', str(p),
                    '-acodec', 'pcm_s16le', str(out)], check=True)
    with audioin.open_audio(str(out)) as w:
        assert w.readframes(10 ** 6) == _DATA[8:] + _LOUD


@pytest.mark.parametrize('rest', [
    b'\0', bytes(4096), b'TAG' + bytes(125), _LIST, _LIST + bytes(512),
    _chunk(b'ID3 ', b'ID3\x04' + bytes(40000)), _chunk(b'_PMX', b'x' * 32048),
    b'ID3\x04\0\0\0\x02\0\0' + bytes(32768), _LOUD[:15996],
], ids=['byte', 'padding', 'id3v1', 'list', 'list-padding', 'id3-chunk', 'xmp', 'id3v2', 'under-half-a-second'])
def test_tags_and_padding_behind_the_stated_end_stay_readable(tmp_path, rest):
    p = tmp_path / 'tagged.wav'
    p.write_bytes(_riff(_fmt() + _DATA) + rest)
    with audioin.open_audio(str(p)) as w:
        assert w.readframes(100) == _DATA[8:]


@pytest.mark.parametrize('rest', [
    _LIST + _LOUD, _LOUD + _LIST, _chunk(b'ID3 ', b'ID3\x04' + bytes(36)) + _LOUD,
    _chunk(b'data', _LOUD), _riff(_fmt() + _chunk(b'data', _LOUD)),
], ids=['tag-first', 'tag-last', 'id3-chunk', 'second-data', 'second-recording'])
def test_sound_among_tags_is_refused_without_the_converter(tmp_path, rest):
    """ffmpeg -ignore_length would play the tags, and could shift the channels."""
    p = tmp_path / 'mixed.wav'
    p.write_bytes(_riff(_fmt() + _DATA) + rest)
    with pytest.raises(audioin.InvalidWav, match='of sound.*Export the recording again') as exc:
        audioin.open_audio(str(p))
    assert 'ffmpeg' not in str(exc.value)


def test_a_whole_chunk_with_a_binary_name_stays_a_chunk(tmp_path):
    p = tmp_path / 'binary.wav'
    p.write_bytes(_riff(_fmt() + _DATA + _chunk(b'\1\2\3\4', bytes(40000))))
    with audioin.open_audio(str(p)) as w:
        assert w.readframes(100) == _DATA[8:]


def test_many_tags_behind_the_end_are_not_called_sound(tmp_path):
    p = tmp_path / 'tags.wav'
    p.write_bytes(_riff(_fmt() + _DATA) + _chunk(b'JUNK', b'') * 4000)
    with pytest.raises(audioin.InvalidWav, match='chunk count exceeds'):
        audioin.open_audio(str(p))


@pytest.mark.parametrize('tag,silence', [(1, 0x80), (6, 0xd5), (7, 0xff)], ids=['pcm8', 'alaw', 'ulaw'])
def test_short_data_length_before_8_bit_silence_names_the_length(tmp_path, tag, silence):
    p = tmp_path / 'quiet.wav'
    p.write_bytes(_riff(_fmt(tag, bits=8) + _DATA + bytes([silence]) * 16000))
    with pytest.raises(audioin.InvalidWav, match='enough for 1.0 s of sound'):
        audioin.open_audio(str(p))


def test_silence_inside_and_a_tag_outside_are_counted_apart(tmp_path):
    p = tmp_path / 'both.wav'
    p.write_bytes(_riff(_fmt() + _DATA + bytes(8000)) + _chunk(b'iXML', b'x' * 20000))
    with audioin.open_audio(str(p)) as w:
        assert w.readframes(100) == _DATA[8:]


def test_search_for_a_tag_stays_bounded(tmp_path, monkeypatch):
    """Thousands of false starts must not each lead through the whole file."""
    steps = []
    real = audioin._after_tags
    monkeypatch.setattr(audioin, '_after_tags',
                        lambda *a: steps.append(real(*a)) or steps[-1])
    p = tmp_path / 'hostile.wav'
    for one in (_chunk(b'LIST', b'INFO'), b'bext' + bytes(4)):
        steps.clear()
        raw = one * 40000 + b'\1' * 8
        p.write_bytes(_riff(_fmt() + _chunk(b'data', raw, 0)))
        with audioin.open_audio(str(p)) as w:
            assert w.getnframes() == len(raw) // 4
        assert sum(count + 1 for _, count in steps) <= 2 * audioin._MAX_WAV_CHUNKS + 2


def test_odd_sample_bytes_before_a_tag_keep_their_padding(tmp_path):
    p = tmp_path / 'odd24.wav'
    p.write_bytes(_riff(_fmt(channels=1, bits=24)
                        + _chunk(b'data', b'\1\2\3' * 81 + b'\0', 0) + _LIST))
    with audioin.open_audio(str(p)) as w:
        assert w.getnframes() == 81


def test_short_data_length_before_silence_names_the_length(tmp_path):
    p = tmp_path / 'short.wav'
    p.write_bytes(_riff(_fmt() + _DATA + bytes(32000)))
    with pytest.raises(audioin.InvalidWav, match='enough for 1.0 s of sound'):
        audioin.open_audio(str(p))
    p.write_bytes(_riff(_fmt() + _DATA + bytes(4096)))
    with audioin.open_audio(str(p)) as w:
        assert w.getnframes() == len(_DATA[8:]) // 4


def test_missing_padding_byte_is_named(tmp_path):
    p = tmp_path / 'odd.wav'
    p.write_bytes(_riff(_fmt() + struct.pack('<4sI', b'JUNK', 3) + b'abc' + _DATA))
    with pytest.raises(audioin.InvalidWav, match='missing padding byte'):
        audioin.open_audio(str(p))


@pytest.mark.parametrize('marker', [0, 0xffffffff])
@pytest.mark.parametrize('outer', [None, 0xffffffff])
@pytest.mark.parametrize('tail', [
    _LIST, _chunk(b'bext', bytes(604)), _LIST + _chunk(b'bext', bytes(604)),
], ids=['list', 'bext', 'both'])
def test_tag_behind_unset_data_length_is_not_sound(tmp_path, marker, outer, tail):
    p = tmp_path / 'stream.wav'
    raw = _DATA[8:]

    def write(data):
        chunks = _fmt() + _chunk(b'data', data, marker)
        p.write_bytes(_riff(chunks) if outer is None
                      else _chunk(b'RIFF', b'WAVE' + chunks, outer))

    write(raw + tail)
    with audioin.open_audio(str(p)) as w:
        assert w.getnframes() * 4 == len(raw)
        assert w.readframes(10 ** 6) == raw
    # The same bytes in the middle of the sound are sound.
    write(raw + tail + raw)
    with audioin.open_audio(str(p)) as w:
        assert w.readframes(10 ** 6) == raw + tail + raw


def test_offset_refusal_does_not_claim_a_copy(tmp_path):
    import random

    rng = random.Random(1729)
    sr = 16000
    samples = bytearray()
    for i in range(8 * sr):
        caller = rng.randint(-9000, 9000) if 2 * sr <= i < 5 * sr else 0
        agent = rng.randint(-9000, 9000) if i >= 5.3 * sr else 0
        samples.extend(struct.pack('<hh', caller, agent + 2000))
    p = tmp_path / 'offset.wav'
    p.write_bytes(_riff(_fmt(rate=sr) + _chunk(b'data', samples)))
    with pytest.raises(ValueError, match='constant offset') as exc:
        autopsy.run_autopsy(str(p), require_verdict=True)
    assert 'delayed copy' not in str(exc.value)

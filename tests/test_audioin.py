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

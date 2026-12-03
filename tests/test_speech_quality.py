"""The speech-quality proxy (``hotato.metrics.speech_quality_*``) and its CLI
(``hotato metrics speech-quality``): deterministic per-channel signal measures
on the bundled sample audio and on synthetic signals."""
import glob
import json
import math
import os
import struct
import wave

import pytest

from hotato import cli
from hotato import metrics as M

AUDIO = os.path.join(os.path.dirname(M.__file__), "data", "audio")
SAMPLE = os.path.join(AUDIO, "01-hard-interruption.example.wav")
FIELD_NAMES = [f for f, _, _ in M.SPEECH_QUALITY_FIELDS]
META = ["channel", "role", "duration_sec", "active_frames", "level_null_reason"]


def _tone(seconds, amp, sr=16000, hz=220.0):
    return [amp * math.sin(2 * math.pi * hz * i / sr) for i in range(int(seconds * sr))]


def _write_wav(path, channels, sr=16000):
    n = len(channels[0])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(len(channels))
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            for ch in channels:
                frames += struct.pack("<h", int(max(-1.0, min(1.0, ch[i])) * 32767))
        w.writeframes(bytes(frames))
    return str(path)


def test_pinned_values_on_the_bundled_sample():
    rep = M.speech_quality_report(SAMPLE)
    assert rep["kind"] == "speech-quality" and rep["sample_rate"] == 16000
    got = [(c["role"], c["clipping_ratio"], c["silence_ratio"],
            c["active_level_dbfs"], c["loudness_range_db"]) for c in rep["channels"]]
    assert got == [("caller", 0.0, 0.62, -17.5, 29.3),
                   ("agent", 0.0, 0.5983, -15.1, 21.2)]


def test_report_is_deterministic():
    assert M.speech_quality_report(SAMPLE) == M.speech_quality_report(SAMPLE)


def test_report_emits_exactly_the_declared_fields():
    rep = M.speech_quality_report(SAMPLE)
    for ch in rep["channels"]:
        assert sorted(ch) == sorted(FIELD_NAMES + META)
    assert [f["field"] for f in rep["fields"]] == FIELD_NAMES


@pytest.mark.parametrize("path", sorted(glob.glob(os.path.join(AUDIO, "*.wav"))),
                         ids=os.path.basename)
def test_every_bundled_clip_measures_in_range(path):
    for ch in M.speech_quality_report(path)["channels"]:
        assert 0.0 <= ch["clipping_ratio"] <= 1.0
        assert 0.0 <= ch["silence_ratio"] <= 1.0
        assert ch["loudness_range_db"] is not None and ch["loudness_range_db"] >= 0.0
        assert ch["active_level_dbfs"] <= 0.0


def test_a_clipped_signal_reports_clipping():
    hot = [max(-1.0, min(1.0, 2.0 * s)) for s in _tone(1.0, 1.0)]
    ch = M.speech_quality_channel(hot, 16000, channel=0)
    assert ch["clipping_ratio"] > 0.1


def test_digital_silence_has_no_level_and_says_why():
    ch = M.speech_quality_channel([0.0] * 16000, 16000, channel=0)
    assert ch["silence_ratio"] == 1.0
    assert ch["active_level_dbfs"] is None and ch["loudness_range_db"] is None
    assert "too few active frames" in ch["level_null_reason"]


def test_a_steady_tone_has_a_narrow_loudness_range_and_a_wider_one_when_it_steps():
    steady = M.speech_quality_channel([0.0] * 8000 + _tone(1.0, 0.3), 16000, channel=0)
    assert steady["loudness_range_db"] <= 0.5
    stepped = M.speech_quality_channel(
        [0.0] * 8000 + _tone(0.5, 0.03) + _tone(0.5, 0.3), 16000, channel=0)
    assert stepped["loudness_range_db"] >= 18.0


def test_mono_file_measures_without_a_role(tmp_path):
    path = _write_wav(tmp_path / "mono.wav", [[0.0] * 4000 + _tone(0.5, 0.3)])
    rep = M.speech_quality_report(path)
    assert len(rep["channels"]) == 1 and rep["channels"][0]["role"] is None


def test_channel_mapping_follows_the_flags(tmp_path):
    path = _write_wav(tmp_path / "st.wav", [_tone(0.5, 0.3), _tone(0.5, 0.1)])
    rep = M.speech_quality_report(path, caller_channel=1, agent_channel=0)
    assert [c["role"] for c in rep["channels"]] == ["agent", "caller"]


def test_corrupt_file_is_a_value_error(tmp_path):
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not a wav file at all")
    with pytest.raises(ValueError):
        M.speech_quality_report(str(bad))


def test_cli_text_and_json(capsys):
    assert cli.main(["metrics", "speech-quality", SAMPLE]) == 0
    out = capsys.readouterr().out
    assert "caller ch0" in out and "loudness_range_db" in out
    assert cli.main(["metrics", "speech-quality", SAMPLE, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == M.speech_quality_report(SAMPLE)


def test_cli_json_flag_works_before_or_after_the_subcommand(capsys):
    want = M.speech_quality_report(SAMPLE)
    for argv in (["metrics", "--json", "speech-quality", SAMPLE],
                 ["metrics", "--format", "json", "speech-quality", SAMPLE],
                 ["metrics", "speech-quality", SAMPLE, "--format", "json"]):
        assert cli.main(argv) == 0
        assert json.loads(capsys.readouterr().out) == want, argv


def test_cli_unreadable_file_is_exit_2(tmp_path, capsys):
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"RIFF")
    assert cli.main(["metrics", "speech-quality", str(bad)]) == 2

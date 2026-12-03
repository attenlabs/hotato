"""Caller realism: persona voice/noise/channel/DTMF/IVR/barge-in and the audio
renderer (hotato.simulate_audio, simulate_channel, simulate_voices).

No network and no model downloads: the default ``tone`` engine is stdlib; Piper
is exercised through a fake shebang executable; Kokoro and audiomentations
through fake modules.
"""

from __future__ import annotations

import copy
import json
import math
import os
import stat
import sys
import types
import wave
from importlib import resources

import pytest

from hotato import cli
from hotato import scenario as SC
from hotato import simulate as SIM
from hotato import simulate_audio as SA
from hotato import simulate_channel as CH
from hotato import simulate_pack as PACK
from hotato import simulate_voices as V


def _base(**persona):
    doc = {
        "kind": "hotato.scenario", "version": 1, "id": "realism",
        "goal": {"type": "pay_bill", "target": "account 4417"},
        "facts": {"account": "4417"},
        "caller": {
            "script": [{"say": "Hi, I want to pay my bill."},
                       {"say": "My account is 4417."}],
            "behavior": {"interruptions": [{"trigger": "agent_speaking",
                                            "offset_ms": 1200}]},
        },
        "seed": 3,
    }
    if persona:
        doc["persona"] = {"name": "p", "version": 1, **persona}
    return doc


def _goertzel(x, rate, f):
    w = 2 * math.pi * f / rate
    c = 2 * math.cos(w)
    s1 = s2 = 0.0
    for v in x:
        s1, s2 = v + c * s1 - s2, s1
    return s1 * s1 + s2 * s2 - c * s1 * s2


# --- validation ----------------------------------------------------------------

@pytest.mark.parametrize("persona,frag", [
    ({"dtmf": [{"digits": "12X", "at_s": 1}]}, "DTMF keys"),
    ({"dtmf": [{"digits": "1"}]}, "at_s"),
    ({"dtmf": []}, "non-empty list"),
    ({"ivr": {"menu_path": []}}, "menu_path"),
    ({"ivr": {"menu_path": [{"for": "billing"}]}}, "press"),
    ({"ivr": {"menu_path": ["1"], "interval_s": 0}}, "interval_s"),
    ({"noise": {"kind": "thunder"}}, "noise.kind"),
    ({"noise": {"kind": "file"}}, "category"),
    ({"noise": {"kind": "file", "category": "../etc"}}, "category"),
    ({"noise": {"kind": "white", "snr_db": 99}}, "snr_db"),
    ({"channel": {"codec": "opus"}}, "codec"),
    ({"channel": {"codec": "mulaw", "sample_rate": 16000}}, "8000"),
    ({"channel": {"packet_loss": 0.9}}, "packet_loss"),
    ({"voice": {"engine": "espeak"}}, "voice.engine"),
    ({"voice": {}}, "engine"),
    ({"barge_in": {"jitter_ms": -1}}, "jitter_ms"),
])
def test_bad_realism_values_exit_2(persona, frag, tmp_path):
    doc = _base(**persona)
    with pytest.raises(ValueError, match=frag):
        SC.validate_scenario_doc(doc)
    path = tmp_path / "s.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert cli.main(["simulate", str(path)]) == 2


def test_barge_in_needs_interruptions():
    doc = _base(barge_in={"jitter_ms": 100})
    doc["caller"]["behavior"].pop("interruptions")
    with pytest.raises(ValueError, match="no interruptions"):
        SC.validate_scenario_doc(doc)
    doc = _base()
    doc["caller"]["behavior"].pop("interruptions")
    doc["variation_matrix"] = {"barge_in_shift_ms": [100]}
    with pytest.raises(ValueError, match="no interruptions"):
        SC.validate_scenario_doc(doc)


def test_realism_persona_and_pack_validate_against_json_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(resources.files("hotato").joinpath(
        "schema", "scenario.v1.json").read_text(encoding="utf-8"))
    doc = _base(voice={"engine": "piper", "id": "en_GB-alan-medium"},
                noise={"kind": "file", "category": "musan/noise", "snr_db": 5},
                channel={"codec": "alaw", "packet_loss": 0.1, "clip_dbfs": -3},
                dtmf=[{"digits": "4417#", "at_s": 6}],
                ivr={"menu_path": ["2", {"press": "1", "for": "billing"}]},
                barge_in={"jitter_ms": 200})
    doc["variation_matrix"] = {"barge_in_shift_ms": [-300, 0, 300]}
    SC.validate_scenario_doc(doc)
    jsonschema.validate(instance=doc, schema=schema)
    for name in ("ivr-keypad-caller", "noisy-line-caller"):
        jsonschema.validate(instance=PACK.load_scenario(name), schema=schema)
    bad = _base(dtmf=[{"digits": "9Z", "at_s": 1}])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad, schema=schema)


# --- scripted render: DTMF, IVR, barge-in jitter, shift axis ----------------------

def test_dtmf_and_ivr_render_as_caller_turns_seed_invariant():
    doc = _base(dtmf=[{"digits": "4417#", "at_s": 6.0}],
                ivr={"menu_path": ["2", {"press": "1", "for": "billing"}],
                     "at_s": 3.0, "interval_s": 1.5})
    r = SIM.render(doc, 1)
    dtmf = [s for s in r["transcript"]["segments"] if s["kind"] == "dtmf"]
    assert [s["text"] for s in dtmf] == ["2", "1", "4417#"]
    assert [s["start"] for s in dtmf] == [3.0, 4.5, 6.0]
    # 5 keys x 100 ms + 4 gaps x 100 ms
    assert dtmf[2]["end"] == pytest.approx(6.9)
    spans = [s for s in r["trace"]["spans"] if s["type"] == "caller_dtmf"]
    assert spans[1]["attributes"] == {"digits": "1", "source": "ivr[1]", "for": "billing"}
    assert SIM.validate_simulation(doc, r)["checks"]["dtmf_rendered"] is True
    assert [p["digits"] for p in r["dtmf"]] == ["2", "1", "4417#"]
    assert SIM.render(doc, 1)["content_hash"] == r["content_hash"]
    assert SIM.render(doc, 2)["content_hash"] == r["content_hash"]


def test_dropped_dtmf_is_simulator_invalid():
    doc = _base(dtmf=[{"digits": "1", "at_s": 2.0}])
    r = SIM.render(doc, 0)
    r = copy.deepcopy(r)
    r["transcript"]["segments"] = [s for s in r["transcript"]["segments"]
                                   if s["kind"] != "dtmf"]
    v = SIM.validate_simulation(doc, r)
    assert v["status"] == SIM.SIMULATOR_INVALID and "keypad" in v["reason"]


def test_barge_in_jitter_is_seeded_and_bounded():
    doc = _base(barge_in={"jitter_ms": 400})
    offs = {}
    for seed in range(12):
        r = SIM.render(doc, seed)
        (span,) = [s for s in r["trace"]["spans"] if s["type"] == "caller_barge_in"]
        assert 0.8 - 1e-9 <= span["time_sec"] <= 1.6 + 1e-9
        assert SIM.validate_simulation(doc, r)["ok"]
        assert SIM.render(doc, seed)["rendered_interruption_offsets_ms"] == \
            r["rendered_interruption_offsets_ms"]
        offs[seed] = span["time_sec"]
    assert len(set(offs.values())) > 3  # a spread of timings, not one
    # the transcript bytes are not touched by jitter
    assert SIM.render(doc, 0)["content_hash"] == SIM.render(_base(), 0)["content_hash"]
    # an offset outside the window is refused
    r = copy.deepcopy(SIM.render(doc, 0))
    for s in r["trace"]["spans"]:
        if s["type"] == "caller_barge_in":
            s["time_sec"] = 3.0
    assert not SIM.validate_simulation(doc, r)["ok"]


def test_barge_in_shift_axis_expands_and_shifts_offsets():
    doc = _base()
    plain = SIM.expand(doc)
    doc["variation_matrix"] = {"barge_in_shift_ms": [-1500, 0, 400]}
    runs = SIM.expand(doc)
    assert len(runs) == 3
    got = [r["scenario"]["caller"]["behavior"]["interruptions"][0]["offset_ms"]
           for r in runs]
    assert got == [0, 1200, 1600]  # clamped at 0
    assert len({r["seed"] for r in runs}) == 3
    assert all(r["variation"]["barge_in_shift_ms"] in (-1500, 0, 400) for r in runs)
    for r in runs:
        assert SIM.validate_simulation(r["scenario"], SIM.render(r["scenario"], r["seed"]))["ok"]
    assert "barge_in_shift_ms" not in plain[0]["variation"]


# --- DSP -------------------------------------------------------------------------

def test_dtmf_tones_carry_the_q23_frequency_pair():
    rate = 8000
    for key in "15#D":
        x = CH.dtmf_tone(key, rate)
        lo, hi = CH.DTMF_FREQS[key]
        energies = {f: _goertzel(x, rate, f) for f in (697, 770, 852, 941, 1209, 1336, 1477, 1633)}
        top2 = sorted(energies, key=energies.get, reverse=True)[:2]
        assert sorted(top2) == sorted([int(lo), int(hi)])
    assert len(CH.dtmf_tone("12", 8000, tone_ms=100, gap_ms=50)) == 800 + 400 + 800
    with pytest.raises(ValueError):
        CH.dtmf_tone("X", 8000)


def test_g711_roundtrip_is_close_and_matches_reference_points():
    assert CH._mulaw_encode(0) == 0xFF
    assert CH._mulaw_decode(0xFF) == 0
    assert CH._alaw_encode(0) == 0xD5
    x = [0.5 * math.sin(2 * math.pi * 440 * i / 8000) for i in range(800)]
    for codec in ("mulaw", "alaw"):
        y = CH.g711_roundtrip(x, codec)
        err = math.sqrt(sum((a - b) ** 2 for a, b in zip(x, y)) / len(x))
        assert err < 0.01, codec


def test_mix_at_snr_hits_the_target_over_active_speech():
    rate = 8000
    speech = [0.0] * 4000 + [0.3 * math.sin(i * 0.3) for i in range(8000)]
    noise = CH.noise_bed("white", len(speech), rate, seed=5)
    mixed = CH.mix_at_snr(speech, noise, 10.0, rate)
    added = [m - s for m, s in zip(mixed, speech)]
    s_rms = CH.active_rms(speech, rate)
    n_rms = math.sqrt(sum(v * v for v in added) / len(added))
    assert 20 * math.log10(s_rms / n_rms) == pytest.approx(10.0, abs=0.05)
    for kind in CH.NOISE_KINDS:
        a = CH.noise_bed(kind, 2000, rate, seed=1)
        assert a == CH.noise_bed(kind, 2000, rate, seed=1)
        assert any(a)


def test_band_limit_packet_loss_clip_and_resample():
    rate = 16000

    def tone(f):
        return [math.sin(2 * math.pi * f * i / rate) for i in range(rate // 2)]

    def rms(x):
        x = x[len(x) // 2:]
        return math.sqrt(sum(v * v for v in x) / len(x))

    assert rms(CH.band_limit(tone(1000), rate, "narrowband")) > 0.6
    assert rms(CH.band_limit(tone(100), rate, "narrowband")) < 0.15
    assert rms(CH.band_limit(tone(6000), rate, "narrowband")) < 0.1
    assert CH.band_limit(tone(100), rate, "full") == tone(100)
    y, dropped = CH.packet_loss([1.0] * rate, rate, 0.2, seed=9)
    assert (y, dropped) == CH.packet_loss([1.0] * rate, rate, 0.2, seed=9)
    assert 0 < dropped < 50 and y.count(0.0) == dropped * 320
    assert max(CH.clip([0.9, -0.9], -6.0)) == pytest.approx(10 ** (-6 / 20))
    assert len(CH.resample_linear([0.0] * 1600, 16000, 8000)) == 800


# --- audio renderer -----------------------------------------------------------------

def _realistic():
    return _base(accent="scottish", noise={"kind": "pink", "snr_db": 12},
                 channel={"codec": "mulaw", "packet_loss": 0.05},
                 dtmf=[{"digits": "4417#", "at_s": 7.0}],
                 barge_in={"jitter_ms": 300})


def test_audio_render_is_byte_deterministic_and_labelled_synthetic(tmp_path):
    doc = _realistic()
    a = SA.render_caller_audio(doc, 3, str(tmp_path / "a"))
    b = SA.render_caller_audio(doc, 3, str(tmp_path / "b"))
    c = SA.render_caller_audio(doc, 4, str(tmp_path / "c"))
    assert a["pcm_sha256"] == b["pcm_sha256"]
    assert a["pcm_sha256"] != c["pcm_sha256"]  # noise/loss/jitter follow the seed
    assert (tmp_path / "a" / "caller.wav").read_bytes() == (tmp_path / "b" / "caller.wav").read_bytes()
    assert a["origin"] == "simulated" and a["synthetic"] is True
    assert a["voice"]["engine"] == "tone" and a["voice"]["chosen_by"] == "accent scottish"
    assert a["sample_rate"] == 8000
    assert a["effects"][-2:] == ["G.711 mulaw", a["effects"][-1]]
    assert a["effects"][-1].startswith("packet loss 0.05")
    scripted = [t for t in a["turns"] if t["kind"] == "scripted"]
    assert scripted[1]["start"] >= scripted[0]["end"]  # never overlaps itself
    assert [t["text"] for t in a["turns"] if t["kind"] == "dtmf"] == ["4417#"]
    rec = json.loads((tmp_path / "a" / "caller_audio.json").read_text(encoding="utf-8"))
    assert rec["pcm_sha256"] == a["pcm_sha256"]
    with wave.open(str(tmp_path / "a" / "caller.wav"), "rb") as wf:
        assert (wf.getnchannels(), wf.getframerate(), wf.getsampwidth()) == (1, 8000, 2)
        assert wf.getnframes() == int(round(rec["duration_sec"] * 8000))


def test_dtmf_is_audible_in_the_rendered_wav(tmp_path):
    doc = _base(dtmf=[{"digits": "5", "at_s": 8.0, "tone_ms": 200}])
    rec = SA.render_caller_audio(doc, 0, str(tmp_path))
    x, rate = CH.read_wav_mono(str(tmp_path / "caller.wav"))
    seg = x[int(8.0 * rate): int(8.2 * rate)]
    e = {f: _goertzel(seg, rate, f) for f in (697, 770, 852, 941, 1209, 1336, 1477)}
    assert sorted(sorted(e, key=e.get)[-2:]) == [770, 1336]
    assert rec["noise"] == {"source": None, "rendered": False}


def test_environment_labels_map_to_noise_and_codec(tmp_path):
    doc = _base()
    doc["environment"] = {"noise": "cafe", "codec": "g711_alaw", "locale": "en-GB"}
    rec = SA.render_caller_audio(doc, 0, str(tmp_path / "x"))
    assert rec["noise"]["kind"] == "babble" and rec["noise"]["rendered"] is True
    assert "G.711 alaw" in rec["effects"] and rec["sample_rate"] == 8000
    doc["environment"] = {"noise": "echo", "codec": "opus"}
    rec = SA.render_caller_audio(doc, 0, str(tmp_path / "y"))
    assert rec["noise"]["rendered"] is False and "no audio mapping" in rec["noise"]["reason"]
    assert "not emulated" in rec["channel"]["note"]


def test_file_noise_from_a_musan_style_folder_records_attribution(tmp_path):
    folder = tmp_path / "noise" / "musan" / "noise" / "free-sound"
    folder.mkdir(parents=True)
    CH.write_wav_mono(str(folder / "noise-free-sound-0001.wav"),
                      CH.noise_bed("brown", 16000, 16000, seed=2), 16000)
    doc = _base(noise={"kind": "file", "category": "musan/noise", "snr_db": 5})
    rec = SA.render_caller_audio(doc, 1, str(tmp_path / "out"),
                                 noise_dir=str(tmp_path / "noise"))
    assert rec["noise"]["file"] == "musan/noise/free-sound/noise-free-sound-0001.wav"
    assert "CC BY 4.0" in rec["noise"]["attribution"]
    assert len(rec["noise"]["file_sha256"]) == 64
    with pytest.raises(ValueError, match="--noise-dir"):
        SA.render_caller_audio(doc, 1, str(tmp_path / "o2"))
    (tmp_path / "empty" / "musan" / "noise").mkdir(parents=True)
    with pytest.raises(ValueError, match="fetch_musan"):
        SA.render_caller_audio(doc, 1, str(tmp_path / "o3"), noise_dir=str(tmp_path / "empty"))


def test_voice_choice_order():
    assert V.choose_voice("piper", {"voice": {"id": "en_US-ryan-medium"}}, "en-US")[1] == "en_US-ryan-medium"
    assert V.choose_voice("kokoro", {"accent": "british"}, None)[1] == "bf_emma"
    assert V.choose_voice("piper", {}, "es-MX")[1] == "es_MX-ald-medium"
    assert V.choose_voice("kokoro", {}, "xx-XX")[1] == "af_heart"
    assert V.choose_voice("tone", {"voice": {"engine": "kokoro"}}, "ja-JP")[:2] == ("kokoro", "jf_alpha")


def test_kokoro_engine_with_a_fake_module(tmp_path):
    calls = []

    class KPipeline:
        def __init__(self, lang_code):
            calls.append(lang_code)

        def __call__(self, text, voice, speed):
            calls.append((voice, speed))
            yield ("g", "p", [0.1] * 2400)
            yield ("g", "p", [0.0] * 2400)

    fake = types.SimpleNamespace(KPipeline=KPipeline)
    doc = _base(accent="british", speaking_rate=1.2)
    doc["caller"]["behavior"]["speaking_rate"] = 1.2
    with SA.CallerAudioRenderer(engine="kokoro", kokoro_module=fake) as r:
        rec = r.render_to_dir(SIM.render(doc, 0), doc, str(tmp_path))
    assert calls[0] == "b" and calls[1] == ("bf_emma", 1.2)
    assert rec["voice"]["provider"] == "kokoro-82m" and rec["voice"]["deterministic"] is False
    # 4800 samples at 24 kHz -> 0.2 s per turn at 16 kHz
    t = [x for x in rec["turns"] if x["kind"] == "scripted"][0]
    assert t["end"] - t["start"] == pytest.approx(0.2, abs=0.002)


def test_missing_kokoro_extra_is_a_clean_exit_2(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "kokoro", None)
    with pytest.raises(V.VoiceUnavailable, match=r"hotato\[kokoro\]"):
        V.KokoroVoice("af_heart")
    code = cli.main(["simulate", "fast-interrupter", "--out", str(tmp_path),
                     "--audio", "--tts", "kokoro"])
    assert code == 2


def test_audio_flag_needs_out_and_refuses_matrix(tmp_path):
    assert cli.main(["simulate", "fast-interrupter", "--audio"]) == 2
    assert cli.main(["simulate", "fast-interrupter", "--audio", "--tts", "piper",
                     "--out", str(tmp_path / "p")]) == 2  # no --piper-voices


def test_missing_audiomentations_is_a_clean_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "audiomentations", None)
    with pytest.raises(ValueError, match=r"hotato\[augment\]"):
        SA.CallerAudioRenderer(augment_backend="audiomentations")


def test_audiomentations_backend_with_a_fake_module(tmp_path):
    np = pytest.importorskip("numpy")
    seen = {}

    class AddColorNoise:
        def __init__(self, **kw):
            seen.update(kw)

        def __call__(self, samples, sample_rate):
            return samples + np.float32(0.001)

    fake = types.SimpleNamespace(AddColorNoise=AddColorNoise, __version__="0-test")
    doc = _base(noise={"kind": "pink", "snr_db": 9})
    with SA.CallerAudioRenderer(augment_backend="audiomentations",
                                audiomentations_module=fake) as r:
        rec = r.render_to_dir(SIM.render(doc, 0), doc, str(tmp_path))
    assert seen["min_snr_db"] == 9 and seen["min_f_decay"] == pytest.approx(-3.01)
    assert rec["noise"]["backend"] == "audiomentations 0-test"


@pytest.mark.skipif(os.name != "posix", reason="fake piper is a shebang script")
def test_piper_engine_passes_length_scale_for_speaking_rate(tmp_path):
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "en_GB-alan-medium.onnx").write_bytes(b"model")
    (voices / "en_GB-alan-medium.onnx.json").write_text(
        json.dumps({"audio": {"sample_rate": 16000}}), encoding="utf-8")
    log = tmp_path / "argv.json"
    exe = tmp_path / "piper"
    exe.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.stdin.buffer.read()\nsys.stdout.buffer.write(b'\\x10\\x00' * 1600)\n",
        encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    doc = _base(accent="british")
    doc["caller"]["behavior"]["speaking_rate"] = 1.25
    with SA.CallerAudioRenderer(engine="piper", piper_voices=str(voices),
                                piper_command=str(exe)) as r:
        rec = r.render_to_dir(SIM.render(doc, 0), doc, str(tmp_path / "out"))
    argv = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(argv) == 2 and argv[0][-2:] == ["--length_scale", "0.8000"]
    assert rec["voice"]["id"] == "en_GB-alan-medium"
    assert rec["voice"]["settings"]["length_scale"] == 0.8


def test_cli_simulate_audio_json(tmp_path, capsys):
    out = tmp_path / "run"
    assert cli.main(["simulate", "noisy-line-caller", "--out", str(out), "--audio",
                     "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    audio = payload["runs"][0]["audio"]
    assert audio["voice"] == "tone:bm_lewis" or audio["voice"].startswith("tone:")
    assert audio["sample_rate"] == 8000
    assert (out / "caller.wav").is_file() and (out / "caller_audio.json").is_file()
    assert (out / "conversation.json").is_file()


def test_fetch_musan_extracts_only_the_noise_subset_offline(tmp_path):
    import importlib.util
    import io
    import tarfile

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "fetch_musan", os.path.join(root, "corpus", "noise", "fetch_musan.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in [("musan/noise/free-sound/a.wav", b"RIFFa"),
                           ("musan/music/x/b.wav", b"RIFFb"),
                           ("musan/noise/../../evil.txt", b"x"),
                           ("/abs/musan/noise/c.wav", b"x")]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("musan/noise/free-sound/link.wav")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tf.addfile(link)
    archive = tmp_path / "musan.tar.gz"
    archive.write_bytes(buf.getvalue())
    out = tmp_path / "cache"
    assert mod.main(["--out", str(out), "--from-file", str(archive)]) == 0
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert files == ["ATTRIBUTION-MUSAN.txt", "musan/noise/free-sound/a.wav"]
    assert "CC BY 4.0" in (out / "ATTRIBUTION-MUSAN.txt").read_text(encoding="utf-8")
    assert mod.main(["--out", os.path.join(root, "corpus", "x"),
                     "--from-file", str(archive)]) == 2

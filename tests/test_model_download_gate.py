"""Model weights are never downloaded unless the user asked for it.

A first use of Whisper or Kokoro with nothing in the cache stops with the
command that fetches the weights. Cached weights load, and
HOTATO_ALLOW_MODEL_DOWNLOAD=1 allows the download on first use.
"""
from __future__ import annotations

import sys
import types

import pytest

from hotato import setup_doctor, simulate_voices, transcribe
from hotato._engine.vad import BackendUnavailable


@pytest.fixture
def empty_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.delenv(setup_doctor.ALLOW_DOWNLOAD_ENV, raising=False)
    return tmp_path / "hub"


def _fill(cache, repo):
    snap = cache / ("models--" + repo.replace("/", "--")) / "snapshots" / "abc"
    snap.mkdir(parents=True)


def test_require_weights_refuses_uncached_and_names_the_command(empty_cache):
    with pytest.raises(ValueError) as exc:
        setup_doctor.require_weights("owner/repo", "hotato models pull thing")
    assert "hotato models pull thing" in str(exc.value)
    assert setup_doctor.ALLOW_DOWNLOAD_ENV in str(exc.value)


def test_require_weights_passes_when_cached_or_allowed(empty_cache, monkeypatch):
    _fill(empty_cache, "owner/repo")
    setup_doctor.require_weights("owner/repo", "x")
    monkeypatch.setenv(setup_doctor.ALLOW_DOWNLOAD_ENV, "1")
    setup_doctor.require_weights("owner/other", "x")


def test_require_weights_passes_for_a_local_checkpoint(empty_cache, tmp_path):
    folder = tmp_path / "my-diarizer"
    folder.mkdir()
    setup_doctor.require_weights(str(folder), "x")
    ckpt = tmp_path / "model.nemo"
    ckpt.write_bytes(b"")
    setup_doctor.require_weights(str(ckpt), "x")


def _fake_whisper(monkeypatch):
    loaded = []
    mod = types.ModuleType("faster_whisper")
    mod.WhisperModel = lambda *a, **k: loaded.append(a) or object()
    monkeypatch.setitem(sys.modules, "faster_whisper", mod)
    return loaded


def test_whisper_does_not_load_uncached_weights(empty_cache, monkeypatch):
    loaded = _fake_whisper(monkeypatch)
    with pytest.raises(BackendUnavailable) as exc:
        transcribe._load_whisper("base.en", "cpu", "default")
    assert "models pull whisper" in str(exc.value)
    assert loaded == []


def test_whisper_loads_cached_weights(empty_cache, monkeypatch):
    loaded = _fake_whisper(monkeypatch)
    _fill(empty_cache, setup_doctor.WHISPER_REPO.format(size="base.en"))
    transcribe._load_whisper("base.en", "cpu", "default")
    assert len(loaded) == 1


def test_whisper_loads_a_local_model_folder(empty_cache, monkeypatch, tmp_path):
    loaded = _fake_whisper(monkeypatch)
    folder = tmp_path / "model"
    folder.mkdir()
    transcribe._load_whisper(str(folder), "cpu", "default")
    assert len(loaded) == 1


def test_kokoro_does_not_load_uncached_weights(empty_cache, monkeypatch):
    built = []
    mod = types.ModuleType("kokoro")
    mod.KPipeline = lambda **k: built.append(k) or object()
    monkeypatch.setitem(sys.modules, "kokoro", mod)
    with pytest.raises(simulate_voices.VoiceUnavailable) as exc:
        simulate_voices.KokoroVoice("af_heart")
    assert "models pull kokoro" in str(exc.value)
    assert built == []
    _fill(empty_cache, setup_doctor.KOKORO_REPO)
    simulate_voices.KokoroVoice("af_heart")
    assert len(built) == 1


def test_drive_refuses_to_place_a_call_without_the_opt_in(monkeypatch):
    from hotato import drive

    monkeypatch.delenv(drive.OPT_IN_ENV, raising=False)
    calls = []
    monkeypatch.setattr(drive._tel, "provider_lifecycle_url",
                        lambda *a, **k: calls.append(a) or "http://127.0.0.1:1/")
    with pytest.raises(ValueError) as exc:
        drive.place_call_twilio({"id": "s"}, to_number="+15550100", from_number="+15550101",
                                sid="AC1", token="t")
    assert drive.OPT_IN_ENV in str(exc.value)
    assert calls == []

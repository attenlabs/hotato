"""The language-model and text-to-speech seams (llm.py, tts.py): off by
default, a local provider from the environment, an injectable stand-in, PII
masked before a prompt leaves the caller, one usage row a call."""

from __future__ import annotations

import io
import wave

import pytest

pytest.importorskip("sqlalchemy", minversion="2.0")

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import llm, tts  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in (llm.ENV_PROVIDER, llm.ENV_MODEL_PATH, llm.ENV_CONTEXT, llm.ENV_THREADS):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOTATO_CLOUD_REDACT_ENGINE", "regex")
    llm.set_provider(None)
    tts.set_provider(None)
    yield
    llm.set_provider(None)
    tts.set_provider(None)


def _db():
    engine = m.make_engine("sqlite://")
    m.ensure_schema(engine)
    return m.make_session_factory(engine)


def test_off_by_default():
    assert llm.provider() is None and not llm.enabled()
    with pytest.raises(llm.LlmUnavailable):
        llm.complete([{"role": "user", "content": "hi"}], feature="t")


def test_local_provider_from_the_environment_needs_its_model_file(monkeypatch, tmp_path):
    monkeypatch.setenv(llm.ENV_PROVIDER, "local")
    monkeypatch.setenv(llm.ENV_MODEL_PATH, str(tmp_path / "missing.gguf"))
    p = llm.provider()
    assert isinstance(p, llm.LocalProvider) and p.model == "missing.gguf"
    assert not llm.enabled()                       # no weights file: not available
    with pytest.raises(llm.LlmUnavailable):
        llm.complete([llm.Message("user", "hi")], feature="t")
    assert llm.provider() is p                     # one shared instance


def test_a_fake_provider_answers_masks_pii_and_records_usage():
    fake = llm.FakeProvider(reply="two words")
    llm.set_provider(fake)
    assert llm.enabled()
    sessions = _db()
    with sessions() as db:
        out = llm.complete([llm.Message("system", "Summarise."),
                            {"role": "user", "content": "Call me at jane@example.com today"}],
                           feature="summary", db=db, project_id="p1", org_id="o1")
        db.commit()
        assert out.text == "two words" and out.completion_tokens == 2
        sent = fake.calls[0][1].content
        assert "jane@example.com" not in sent
        (row,) = db.scalars(select(m.LlmUsage))
        assert (row.feature, row.provider, row.model, row.project_id, row.ok) == (
            "summary", "fake", "fake", "p1", True)
        assert row.prompt_tokens == out.prompt_tokens and row.completion_tokens == 2


def test_a_failing_provider_records_a_failed_row_and_raises():
    def boom(messages):
        raise RuntimeError("model crashed")
    llm.set_provider(llm.FakeProvider(reply=boom))
    sessions = _db()
    with sessions() as db:
        with pytest.raises(RuntimeError):
            llm.complete([llm.Message("user", "x")], feature="title", db=db)
        db.commit()
        (row,) = db.scalars(select(m.LlmUsage))
        assert row.ok is False and row.completion_tokens == 0


def test_redact_false_sends_the_text_as_is():
    fake = llm.FakeProvider(reply="ok")
    llm.set_provider(fake)
    llm.complete([llm.Message("user", "jane@example.com")], feature="t", redact=False)
    assert fake.calls[0][0].content == "jane@example.com"


def test_tts_off_by_default_and_the_silent_provider_returns_wav():
    assert not tts.enabled()
    with pytest.raises(tts.TtsUnavailable):
        tts.synthesize("hello there")
    tts.set_provider(tts.SilentProvider())
    data = tts.synthesize("one two three four five", voice="any")
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, tts.RATE)
        assert w.getnframes() == 2 * tts.RATE           # five words at 2.5 a second


def test_tts_refuses_a_provider_that_returns_no_wav():
    class Bad:
        name = "bad"

        def synthesize(self, text, voice):
            return b"not audio"
    tts.set_provider(Bad())
    with pytest.raises(tts.TtsUnavailable):
        tts.synthesize("x")

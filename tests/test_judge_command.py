"""hotato judge: model-judged rubrics (local model seam) and deterministic assertions."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli, llm, store

TX = [{"role": "caller", "text": "I need to move my appointment to Friday"},
      {"role": "agent", "text": "Done, you are booked for Friday at ten."}]


class _Fake(BaseHTTPRequestHandler):
    verdict = {"verdict": "pass", "rationale": "booked as asked",
               "citations": [{"turn": 1, "quote": "booked for Friday"}]}

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"data": [{"id": "local-judge"}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n))
        self._send({"model": req["model"], "choices": [{
            "message": {"role": "assistant", "content": json.dumps(type(self).verdict)},
            "finish_reason": "stop"}]})


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in (llm.URL_ENV, llm.MODEL_ENV, llm.TIMEOUT_ENV, llm.KEY_ENV,
              llm.ALLOW_REMOTE_ENV, "HOTATO_JUDGE"):
        monkeypatch.delenv(k, raising=False)
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv(llm.URL_ENV, f"http://127.0.0.1:{srv.server_address[1]}/v1")
    (tmp_path / "call.json").write_text(json.dumps(TX))
    yield tmp_path
    srv.shutdown()
    srv.server_close()


def _run(argv, capsys):
    code = cli.main(argv)
    return code, capsys.readouterr()


def test_registered_and_listed(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "judge" in capsys.readouterr().out


def test_packs_cover_the_judges(capsys):
    code, out = _run(["judge", "packs", "--format", "json"], capsys)
    assert code == 0
    doc = json.loads(out.out)
    names = {p["name"] for p in doc["packs"]}
    assert {"task-completion", "hallucination", "sentiment-trajectory"} <= names
    assert doc["deterministic"] is False


def test_run_uses_local_model_and_labels_result(env, capsys):
    code, out = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                      str(env / "call.json"), "--format", "json"], capsys)
    assert code == 0
    doc = json.loads(out.out)
    assert doc["results"][0]["status"] == "PASS"
    assert doc["results"][0]["deterministic"] is False
    assert "non-deterministic" in doc["label"]
    assert doc["results"][0]["judge"]["model"] == "local-judge"


def test_run_text_says_model_judged(env, capsys):
    code, out = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                      str(env / "call.json")], capsys)
    assert code == 0 and "model-judged" in out.out


def test_gate_fails_on_a_fail_verdict(env, capsys):
    _Fake.verdict = {"verdict": "fail", "rationale": "not done", "citations": []}
    try:
        code, _ = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                        str(env / "call.json"), "--gate", "--no-store"], capsys)
        assert code == 1
        code, _ = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                        str(env / "call.json"), "--no-store"], capsys)
        assert code == 0  # advisory by default
    finally:
        _Fake.verdict = {"verdict": "pass", "rationale": "booked as asked",
                         "citations": [{"turn": 1, "quote": "booked for Friday"}]}


def test_hallucination_needs_knowledge_file(env, capsys):
    code, out = _run(["judge", "run", "--pack", "hallucination", "--transcript",
                      str(env / "call.json"), "--format", "json", "--no-store"], capsys)
    assert json.loads(out.out)["results"][0]["status"] == "INCONCLUSIVE"
    (env / "kb.md").write_text("Appointments can be moved to any weekday.")
    code, out = _run(["judge", "run", "--pack", "hallucination", "--transcript",
                      str(env / "call.json"), "--knowledge", str(env / "kb.md"),
                      "--format", "json", "--no-store"], capsys)
    assert json.loads(out.out)["results"][0]["status"] == "PASS"


def test_save_writes_judgments_to_the_store(env, capsys):
    code, _ = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                    str(env / "call.json"), "--save", "--no-store"], capsys)
    assert code == 0
    with store.open_store() as db:
        rows = db.judgments()
    assert len(rows) == 1 and rows[0]["model"] == "local-judge"


def test_remote_judge_refused_without_opt_in(env, capsys):
    code, out = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                      str(env / "call.json"), "--judge",
                      "openai-compat:https://api.example.com/v1#m"], capsys)
    assert code == 2


def test_no_model_server_exits_2(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.setenv(llm.URL_ENV, "http://127.0.0.1:1/v1")
    (tmp_path / "c.json").write_text(json.dumps(TX))
    code, out = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                      str(tmp_path / "c.json"), "--no-store"], capsys)
    assert code == 2


def test_assert_packs_and_assert_are_deterministic(env, capsys):
    code, out = _run(["judge", "assert-packs", "--format", "json"], capsys)
    assert code == 0
    packs = json.loads(out.out)["packs"]
    assert any(p["name"] == "pii-leak" for p in packs)
    code, out = _run(["judge", "assert", "--pack", "pii-leak", "--transcript",
                      str(env / "call.json"), "--format", "json"], capsys)
    assert code == 0
    assert "rubric" not in json.loads(out.out).get("schema", "")

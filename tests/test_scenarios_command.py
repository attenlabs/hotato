"""hotato scenario / generate / suite as registered commands, the one-sentence
describe on the local LLM seam, and CSV/JSONL dataset import."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli, llm
from hotato import scenario_llm as SL

from ._one import only

CASE = {"name": "interrupt at refund", "kind": "scenario", "edge_case": "interruption",
        "persona": "A hurried caller who cuts in mid-sentence.",
        "goal": "I need a refund\nWait, how much was that?",
        "success_criteria": ["the agent stops talking when interrupted"],
        "forbidden": ["reads a card number"]}


class _Fake(BaseHTTPRequestHandler):
    reply = json.dumps(CASE)
    seen: list = []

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
        self._send({"data": [{"id": "fake-7b"}]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        type(self).seen.append(req)
        self._send({"model": "fake-7b", "choices": [
            {"message": {"role": "assistant", "content": type(self).reply},
             "finish_reason": "stop"}]})


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOTATO_NO_RETIRE_NOTICE", "1")
    _Fake.seen = []
    _Fake.reply = json.dumps(CASE)
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv(llm.URL_ENV, f"http://127.0.0.1:{srv.server_address[1]}/v1")
    yield srv
    srv.shutdown()
    srv.server_close()


def test_commands_are_registered_and_replace_the_removal_rows():
    from hotato import commands, retire
    names = commands.registered_names()
    assert {"scenario", "generate", "suite"} <= names
    live = {r.old.split()[0] for r in retire.active_removed()}
    assert not ({"scenario", "generate", "suite"} & live)


def test_scenario_generate_then_validate(tmp_path, capsys):
    prompt = tmp_path / "p.txt"
    prompt.write_text("You are a support agent. You can look up orders and issue refunds.\n")
    out = tmp_path / "sc"
    assert cli.main(["scenario", "generate", "--prompt", str(prompt), "--out", str(out)]) == 0
    assert "next: hotato scenario validate" in capsys.readouterr().out
    assert cli.main(["scenario", "validate", str(out), "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] and len(doc["results"]) >= 2


def test_scenario_validate_flags_a_bad_file(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert cli.main(["scenario", "validate", str(bad)]) == 2


def test_scenario_init_refuses_overwrite(tmp_path):
    out = tmp_path / "t.yaml"
    assert cli.main(["scenario", "init", "x", "--out", str(out)]) == 0
    assert cli.main(["scenario", "init", "x", "--out", str(out)]) == 2
    assert cli.main(["scenario", "validate", str(out)]) == 0


@pytest.mark.parametrize("agent", [
    r"corp\bot", r"corp\\bot", "corp\\", 'the "night" bot', r'a\"b', 'say ": hi', "it's # 4",
])
def test_scenario_init_writes_the_agent_as_typed(tmp_path, agent):
    from hotato.assert_ import parse_assertions_yaml
    out = tmp_path / "t.yaml"
    assert cli.main(["scenario", "init", "x", "--agent", agent, "--out", str(out)]) == 0
    assert parse_assertions_yaml(out.read_text(encoding="utf-8"))["agent"] == agent
    assert cli.main(["scenario", "validate", str(out)]) == 0


def test_generate_from_prompt_offline(tmp_path, capsys):
    p = tmp_path / "p.txt"
    p.write_text("You are a booking agent. You can book and cancel appointments.\n")
    out = tmp_path / "t"
    assert cli.main(["generate", "--from-prompt", str(p), "--out", str(out), "--max", "4"]) == 0
    text = capsys.readouterr().out
    assert "hotato test run" not in text
    assert len(list((out / "scenarios").glob("*.yaml"))) == 4
    assert (out / "evaluators.json").exists()


def test_generate_needs_exactly_one_source(tmp_path):
    assert cli.main(["generate", "--out", str(tmp_path / "o")]) == 2
    assert cli.main(["generate", "--describe", "x", "--from-dataset", "y.csv",
                     "--out", str(tmp_path / "o")]) == 2


def test_describe_writes_one_scenario_from_the_local_model(server, tmp_path, capsys):
    out = tmp_path / "d"
    rc = cli.main(["generate", "--describe",
                   "the caller interrupts while the agent reads back the refund",
                   "--out", str(out)])
    assert rc == 0
    body = only((out / "scenarios").glob("*.yaml")).read_text()
    assert "interrupt at refund" in body and "reads a card number" in body
    sent = _Fake.seen[0]
    assert "the caller interrupts while the agent reads back the refund" in sent["messages"][-1]["content"]
    assert "fake-7b" in capsys.readouterr().out
    ev = json.loads((out / "evaluators.json").read_text())
    assert any(e["key"] == "talk_over_s" for e in ev["evaluators"])


def test_describe_rejects_a_reply_that_is_not_a_scenario(server, tmp_path):
    _Fake.reply = "sorry, I cannot do that"
    assert cli.main(["generate", "--describe", "a test", "--out", str(tmp_path / "d")]) == 2
    _Fake.reply = json.dumps({"name": "x", "persona": "p", "goal": "g"})  # no criteria
    assert cli.main(["generate", "--describe", "a test", "--out", str(tmp_path / "d2")]) == 2


def test_describe_without_a_model_exits_2_with_how_to_start(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOTATO_NO_RETIRE_NOTICE", "1")
    monkeypatch.setenv(llm.URL_ENV, "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "h"))
    assert cli.main(["generate", "--describe", "a test", "--out", str(tmp_path / "d")]) == 2
    assert "ollama" in capsys.readouterr().err.lower()


def test_describe_empty_sentence():
    with pytest.raises(ValueError):
        SL.describe("   ", llm=object())


def test_llm_flag_uses_the_local_model_for_a_prompt(server, tmp_path, capsys):
    _Fake.reply = json.dumps({"scenarios": [CASE]})
    p = tmp_path / "p.txt"
    p.write_text("You are a support agent. You can issue refunds.\n")
    out = tmp_path / "t"
    assert cli.main(["generate", "--from-prompt", str(p), "--llm", "--out", str(out)]) == 0
    assert "written by local/fake-7b" in capsys.readouterr().out


CSV = ("name,goal,success_criteria,forbidden,city\n"
       'refund,"I want a refund for order {{city}}",agent confirms refund|agent states amount,'
       "reads card number,Paris\n"
       "hours,What are your hours?,agent gives hours,,\n")


def test_dataset_csv(tmp_path, capsys):
    f = tmp_path / "d.csv"
    f.write_text(CSV)
    out = tmp_path / "o"
    assert cli.main(["generate", "--from-dataset", str(f), "--out", str(out)]) == 0
    files = sorted((out / "scenarios").glob("*.yaml"))
    assert len(files) == 2
    first = files[0].read_text()
    assert "I want a refund for order Paris" in first
    assert "agent states amount" in first and "reads card number" in first
    assert "2 scenario(s) read from d.csv" in capsys.readouterr().out


def test_dataset_jsonl_aliases_and_lists(tmp_path):
    f = tmp_path / "d.jsonl"
    f.write_text(json.dumps({"caller": "hello", "expected": ["greets"], "tools": ["lookup"]}) + "\n"
                 + "\n" + json.dumps({"input": "bye", "must_not": "rude"}) + "\n")
    suite = SL.from_dataset(str(f))
    assert [s["case"]["goal"] for s in suite["scenarios"]] == ["hello", "bye"]
    assert suite["scenarios"][0]["case"]["expected_tool_calls"][0]["name"] == "lookup"
    assert suite["scenarios"][1]["case"]["forbidden"] == ["rude"]
    assert any(e["key"] == "check:tool_call" for e in suite["evaluators"])


@pytest.mark.parametrize("name,text,fragment", [
    ("a.csv", "name,city\nx,Paris\n", "needs a goal column"),
    ("a.csv", "goal\nhello\n", "success_criteria"),
    ("a.jsonl", '{"goal": "x", "success_criteria": ["y"]}\nnot json\n', "line 2 is not JSON"),
    ("a.jsonl", '[1]\n', "must be a JSON object"),
    ("a.csv", "goal,success_criteria\n", "no rows"),
    ("a.txt", "x", ".csv or .jsonl"),
])
def test_dataset_errors_name_the_file_and_line(tmp_path, name, text, fragment):
    f = tmp_path / name
    f.write_text(text)
    with pytest.raises(ValueError) as e:
        SL.from_dataset(str(f))
    assert fragment in str(e.value)


def test_dataset_cli_error_exits_2(tmp_path, capsys):
    f = tmp_path / "bad.csv"
    f.write_text("goal\nhello\n")
    assert cli.main(["generate", "--from-dataset", str(f), "--out", str(tmp_path / "o")]) == 2
    assert "bad.csv line 2" in capsys.readouterr().err


def test_suite_run_passes_the_offline_fixture_suite(tmp_path, capsys):
    import os
    import shutil
    src = os.path.join(os.path.dirname(__file__), "fixtures", "action-consumer", "suite")
    dst = tmp_path / "suite"
    shutil.copytree(src, dst)
    out = tmp_path / "o"
    rc = cli.main(["suite", "run", str(dst / "pass.suite.json"), "--agent", "a1",
                   "--no-registry", "--out", str(out), "--junit", str(tmp_path / "j.xml"),
                   "--format", "json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0 and doc["exit_code"] == 0
    assert doc["suite_id"] == "action-consumer-pass-suite"
    for name in ("suite-run.json", "suite-report.md", "suite-report.html"):
        assert (out / name).exists()
    assert (tmp_path / "j.xml").exists()


def test_suite_run_missing_file_exits_2(tmp_path):
    assert cli.main(["suite", "run", str(tmp_path / "none.json"), "--agent", "a",
                     "--no-registry"]) == 2


# --- the shared results store -------------------------------------------------

@pytest.fixture
def store_path(monkeypatch, tmp_path):
    p = tmp_path / "s.db"
    monkeypatch.setenv("HOTATO_STORE", str(p))
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOTATO_NO_RETIRE_NOTICE", "1")
    return str(p)


def _payload(row):
    p = row["payload"]
    return json.loads(p) if isinstance(p, str) else p


def test_generate_dataset_records_a_run(store_path, tmp_path):
    from hotato import store
    f = tmp_path / "d.csv"
    f.write_text(CSV)
    assert cli.main(["generate", "--from-dataset", str(f), "--out", str(tmp_path / "o")]) == 0
    with store.open_store() as db:
        runs = db.runs(kind="generate")
        assert len(runs) == 1 and runs[0]["status"] == "done"
        res = db.results(run_id=runs[0]["id"])
        assert len(res) == 1
        payload = _payload(res[0])
        assert payload["mode"] == "from-dataset" and payload["scenarios"] == ["refund", "hours"]


def test_describe_records_the_model(server, store_path, tmp_path):
    from hotato import store
    assert cli.main(["generate", "--describe", "interrupt", "--out", str(tmp_path / "o")]) == 0
    with store.open_store() as db:
        payload = _payload(db.results(kind="generate")[0])
        assert payload["mode"] == "describe" and "fake-7b" in payload["model"]


def test_suite_run_records_a_run(store_path, tmp_path):
    import os
    import shutil

    from hotato import store
    dst = tmp_path / "suite"
    shutil.copytree(os.path.join(os.path.dirname(__file__), "fixtures", "action-consumer",
                                 "suite"), dst)
    assert cli.main(["suite", "run", str(dst / "pass.suite.json"), "--agent", "a1",
                     "--no-registry"]) == 0
    with store.open_store() as db:
        runs = db.runs(kind="suite")
        assert len(runs) == 1 and runs[0]["label"] == "action-consumer-pass-suite"
        assert runs[0]["status"] == "done"
        assert db.results(run_id=runs[0]["id"])[0]["ok"] in (1, True)


def test_an_unwritable_store_only_warns(monkeypatch, tmp_path, capsys):
    (tmp_path / "nodir").write_text("a file, not a directory")
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "nodir" / "x" / "s.db"))
    monkeypatch.setenv("HOTATO_NO_RETIRE_NOTICE", "1")
    f = tmp_path / "d.csv"
    f.write_text(CSV)
    assert cli.main(["generate", "--from-dataset", str(f), "--out", str(tmp_path / "o")]) == 0
    assert "could not record" in capsys.readouterr().err


def test_scenario_llm_has_no_transport_of_its_own():
    import inspect
    src = inspect.getsource(SL)
    assert "urllib" not in src and "socket" not in src and "http.client" not in src

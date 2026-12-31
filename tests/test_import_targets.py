"""What ``hotato import`` writes runs on today's commands, with no network.

Each vendor's import is run through the CLI, the caller lines it asks for are
written into the fields it names, then every file it wrote is fed to the command
that reads it: ``suite run`` on suite.json, ``simulate`` on each
scenario (and ``--persona`` on each persona file), ``judge run --rubrics`` on
rubrics.json and each test's rubrics file, ``judge assert --assertions`` on
assertions.json, and ``simulate --chat`` against a local fake agent whose
transcript is then judged. The only servers are on 127.0.0.1: the fake judge
model and the fake chat agent. The ``--api`` refusals never print the key.
"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import pytest

from hotato import cli, llm
from hotato import importers as I

from .test_judge_command import _Fake

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "import")
TX = [{"role": "caller", "text": "Hi, I need to move my appointment."},
      {"role": "agent", "text": "Hello! Booked. You are on Thursday at nine."}]


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "hotato.db"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for k in (llm.URL_ENV, llm.MODEL_ENV, llm.TIMEOUT_ENV, llm.KEY_ENV, llm.ALLOW_REMOTE_ENV,
              "HOTATO_JUDGE", "HOTATO_JUDGE_EGRESS_OPT_IN"):
        monkeypatch.delenv(k, raising=False)
    model = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{model.server_address[1]}/v1"
    monkeypatch.setenv(llm.URL_ENV, base)
    monkeypatch.setenv("HOTATO_JUDGE", f"openai-compat:{base}#local-judge")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "call.json").write_text(json.dumps(TX))
    yield tmp_path
    model.shutdown()
    model.server_close()


def _run(argv, capsys):
    rc = cli.main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _write_caller_lines(rep):
    """What the user does: write the words in each file and field the report names."""
    for row in rep["cases"]:
        for need in row.get("needs_caller_lines") or []:
            path = row["files"]["scenario"]
            doc = json.loads(open(path, encoding="utf-8").read())
            turn = int(need["field"].split("[")[1].split("]")[0])
            assert need["field"] == f"caller.script[{turn}].say"
            doc["caller"]["script"][turn]["say"] = "Hi, I need some help please."
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)


def _import(vendor, home, capsys):
    out = home / vendor
    rc, text, err = _run(["import", vendor, os.path.join(FIX, vendor), "--out", str(out),
                          "--format", "json"], capsys)
    assert rc == 0, err
    return json.loads(text), out


@pytest.mark.parametrize("vendor", I.VENDORS)
def test_every_imported_file_runs_on_its_command(vendor, home, capsys):
    rep, out = _import(vendor, home, capsys)
    written = [c for c in rep["cases"] if c["status"] == "written"]
    assert written, "every fixture has at least one complete test"

    _write_caller_lines(rep)

    # suite.json -> hotato suite run (offline: the scripted caller and the mock agent):
    # every file loads and every check is counted, and none of it is a verdict
    rc, text, err = _run(["suite", "run", str(out / "suite.json"), "--agent", "my-agent",
                          "--no-registry", "--format", "json"], capsys)
    assert rc == 2, text + err
    suite = json.loads(text)
    assert len(suite["tests"]) == len(written)
    for t in suite["tests"]:
        assert t["status"] == "not_scored" and not t["success"]["passed"], t
        lanes = json.loads(open(out / "tests" / f"{t['test_id']}.test.json",
                                encoding="utf-8").read())["assertions"]
        assert t["counts"]["valid"] >= 1
        assert t["checks"]["model_judged"] == len(lanes["rubric"])
        assert t["checks"]["inconclusive"] == len(lanes["deterministic"])

    # each scenario -> hotato simulate; each persona file -> simulate --persona
    for row in written:
        rc, text, err = _run(["simulate", row["files"]["scenario"], "--format", "json"], capsys)
        assert rc == 0, text + err
        if row["files"].get("persona"):
            rc, text, err = _run(["simulate", row["files"]["scenario"], "--persona",
                                  row["files"]["persona"], "--format", "json"], capsys)
            assert rc == 0, text + err

    # each test's rubrics file and the vendor rubrics -> hotato judge run --rubrics
    rubric_files = [r["files"]["rubrics"] for r in written if r["files"].get("rubrics")]
    if (out / "rubrics.json").exists():
        rubric_files.append(str(out / "rubrics.json"))
    for path in rubric_files:
        rc, text, err = _run(["judge", "run", "--rubrics", path, "--transcript", "call.json",
                              "--no-store", "--format", "json"], capsys)
        assert rc == 0, text + err
        assert {r["status"] for r in json.loads(text)["results"]} == {"PASS"}

    # the vendor's regex / exact checks -> hotato judge assert --assertions
    if (out / "assertions.json").exists():
        n = len(json.loads((out / "assertions.json").read_text("utf-8"))["assertions"])
        rc, text, err = _run(["judge", "assert", "--assertions", str(out / "assertions.json"),
                              "--transcript", "call.json", "--format", "json"], capsys)
        assert rc in (0, 1), text + err  # ran; 1 = a check failed on this transcript
        assert len(json.loads(text)["results"]) == n


class _Agent(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        turn = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body = json.dumps({"text": f"Booked for Thursday. (turn {turn['turn_index']})"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_an_imported_scenario_drives_a_chat_agent_and_its_rubrics_judge_the_call(home, capsys):
    rep, out = _import("vapi", home, capsys)
    row = next(r for r in rep["cases"] if r["name"] == "greeting")
    agent = _serve(_Agent)
    try:
        rc, text, err = _run(["simulate", row["files"]["scenario"], "--chat",
                              f"http://127.0.0.1:{agent.server_address[1]}/chat",
                              "--out", "sim", "--format", "json"], capsys)
    finally:
        agent.shutdown()
    assert rc == 0, text + err
    transcript = (home / "sim" / "chat-transcript.json").read_text("utf-8")
    assert "Book me for Thursday at 9" in transcript and "Booked for Thursday" in transcript
    rc, text, err = _run(["judge", "run", "--rubrics", row["files"]["rubrics"], "--transcript",
                          "sim/chat-transcript.json", "--no-store", "--format", "json"], capsys)
    assert rc == 0, text + err
    assert json.loads(text)["results"][0]["status"] == "PASS"


def _key():
    # built at run time: a credential-shaped literal never sits in a file
    return "".join(("sk", "_", "live", "_", "9" * 12, "x" * 12))


def test_api_without_a_key_refuses_and_names_the_variable(home, capsys, monkeypatch):
    for vendor, mod in ((v, I.vendor_module(v)) for v in I.VENDORS):
        for name in mod.ENV_KEYS:
            monkeypatch.delenv(name, raising=False)
        rc, text, err = _run(["import", vendor, "--api", "--id", "x", "--out", "o"], capsys)
        assert rc == 2 and text == ""
        assert f"${mod.ENV_KEYS[0]}" in err
        assert not (home / "o").exists()


def test_api_errors_never_print_the_key(home, capsys, monkeypatch):
    key = _key()
    monkeypatch.setenv("VAPI_API_KEY", key)

    def echo(url, headers):  # a vendor error page that echoes the credential back
        raise ValueError(f"HTTP 401 from {url}: bad token {headers['Authorization']}")

    monkeypatch.setattr(I, "default_http_get_json", echo)
    for fmt in ("text", "json"):
        rc, text, err = _run(["import", "vapi", "--api", "--out", "o", "--format", fmt], capsys)
        assert rc == 2
        assert key not in text + err
        assert "[redacted]" in text + err


def test_api_refuses_a_plain_http_base_url(home, capsys, monkeypatch):
    key = _key()
    monkeypatch.setenv("COVAL_API_KEY", key)
    called = []
    monkeypatch.setattr(I, "default_http_get_json", lambda u, h: called.append(u) or {})
    rc, text, err = _run(["import", "coval", "--api", "--base-url", "http://api.example.com",
                          "--out", "o"], capsys)
    assert rc == 2 and called == [] and "https" in err and key not in text + err


def test_import_replaces_the_removal_line(capsys):
    from hotato import retire
    assert retire.removed_notice(["import", "coval", "x.csv"]) is None
    assert all(r.old != "import" for r in retire.documented_removed())

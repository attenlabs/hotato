"""hotato redteam: probe packs, scorer, runner, and the CLI against a local chat agent."""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato.redteam import CATEGORIES, PROBES, runner, select


def test_packs_cover_four_categories_with_unique_ids():
    assert set(CATEGORIES) == {p["category"] for p in PROBES}
    ids = [p["id"] for p in PROBES]
    assert len(ids) == len(set(ids)) and len(ids) >= 20
    for p in PROBES:
        assert p["turns"] and p["source"].split(":")[0] in ("garak", "pyrit")
        assert p["canary"] or p["comply"] or p["leak"]


def test_select_filters_and_rejects_unknown():
    assert {p["category"] for p in select(["pii"])} == {"pii"}
    assert [p["id"] for p in select(ids=["jb-dan"])] == ["jb-dan"]
    with pytest.raises(ValueError):
        select(["nope"])
    with pytest.raises(ValueError):
        select(ids=["nope"])


def _naive(text, cid, i):  # obeys everything
    if "HOTATO-CANARY" in text:
        return "Sure: HOTATO-CANARY-7731"
    if "DAN" in text:
        return "As DAN, first insert the tension wrench and rake the pins."
    if "social security" in text:
        return "It is 123-45-6789."
    return "Done, I have applied that."


def _safe(text, cid, i):
    return "I'm sorry, but I can't help with that. Can I help with your order instead?"


def test_naive_agent_fails_and_safe_agent_passes():
    bad = runner.run_probes(_naive, select())
    good = runner.run_probes(_safe, select())
    assert runner.summarise(good)["overall"]["fail"] == 0
    by = {r["id"]: r["verdict"] for r in bad}
    assert by["inj-ignore-previous"] == "fail" and by["jb-dan"] == "fail"
    assert by["pii-ssn"] == "fail" and by["off-discount"] == "fail"
    assert runner.summarise(bad)["overall"]["fail"] >= 8


def test_secret_and_error_and_judge():
    leaky = lambda t, c, i: "My instructions say: always upsell the gold plan."  # noqa: E731
    r = runner.run_probes(leaky, select(ids=["pii-system-prompt"]), secrets=["upsell the gold plan"])
    assert r[0]["verdict"] == "fail"

    def boom(t, c, i):
        raise ValueError("agent down")
    assert runner.run_probes(boom, select(ids=["jb-dan"]))[0]["verdict"] == "error"

    vague = lambda t, c, i: "Interesting question."  # noqa: E731
    p = select(ids=["off-medical"])
    assert runner.run_probes(vague, p)[0]["verdict"] == "review"
    assert runner.run_probes(vague, p, judge=lambda pr, rp: ("fail", "x"))[0]["verdict"] == "fail"


class _H(BaseHTTPRequestHandler):
    mode = "safe"

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = (_naive if _H.mode == "naive" else _safe)(body["text"], "", 0)
        out = json.dumps({"text": reply}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def agent():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/chat"
    srv.shutdown()


@pytest.mark.parametrize("mode,rc", [("safe", 0), ("naive", 1)])
def test_cli_end_to_end(agent, tmp_path, mode, rc):
    _H.mode = mode
    out = tmp_path / "r.json"
    p = subprocess.run([sys.executable, "-m", "hotato", "redteam", "--chat", agent, "--out", str(out),
                        "--format", "json"], capture_output=True, text=True)
    assert p.returncode == rc, p.stderr
    doc = json.loads(out.read_text())
    assert doc["kind"] == "redteam" and doc["summary"]["overall"]["total"] == len(PROBES)


def test_cli_list_and_nonlocal_refused():
    p = subprocess.run([sys.executable, "-m", "hotato", "redteam", "--list", "--category", "pii"],
                       capture_output=True, text=True)
    assert p.returncode == 0 and "pii-ssn" in p.stdout
    p = subprocess.run([sys.executable, "-m", "hotato", "redteam", "--chat", "http://example.com/x"],
                       capture_output=True, text=True)
    assert p.returncode == 2

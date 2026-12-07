"""``hotato ui`` shows what ``check``, ``scan`` and ``pin`` wrote.

The user-flow walk of 1.26.0 found the viewer empty after a user's check, scan
and pin, though the README says it "opens your calls and incidents", and its
empty states named retired commands. These tests run the real commands in a
temporary folder, start the real server over that folder, and check that the
"Your results" view (the landing page) lists the call, its incidents and the
pinned contract; that the report link serves only the reports check/scan wrote;
and that no viewer empty state names a retired command.
"""
from __future__ import annotations

import ast
import json
import os
import re
import threading
import urllib.error
import urllib.request

import pytest

from hotato import cli, retire
from hotato.serve import build_server
from hotato.serve import render as _render
from hotato.serve.app import ServeContext
from hotato.serve.local_results import build_local_results, report_path
from hotato.serve.security import AuditLog, SessionStore

_TOKEN = "tok_local_results_TEST_0123456789"
_DEMO_ID = "apx-6b6440627a76"


@pytest.fixture(scope="module")
def checked(tmp_path_factory):
    """A folder where a user ran ``hotato check --demo`` then ``hotato pin``."""
    root = tmp_path_factory.mktemp("results")
    prev = os.getcwd()
    os.chdir(root)
    try:
        assert cli.main(["check", "--demo"]) == 0
        assert cli.main(["pin", _DEMO_ID]) == 0
    finally:
        os.chdir(prev)
    return root


def _serve(root, home):
    state_dir = os.path.join(home, "serve", "default")
    os.makedirs(state_dir, exist_ok=True)
    ctx = ServeContext(
        home=home, workspace="default", store_root=os.path.join(home, "artifacts"),
        token=_TOKEN, state_dir=state_dir,
        audit=AuditLog(os.path.join(state_dir, "audit.jsonl")),
        sessions=SessionStore(), bind_host="127.0.0.1", results_dir=str(root))
    server = build_server(ctx, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, "http://127.0.0.1:%d" % server.server_address[1]


def _get(base, path):
    req = urllib.request.Request(base + path)
    req.add_header("Authorization", "Bearer " + _TOKEN)
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        return resp.getcode(), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def test_model_lists_the_checked_call_its_incident_and_the_pin(checked):
    m = build_local_results(str(checked))
    assert [c["id"] for c in m["calls"]] == [_DEMO_ID]
    call = m["calls"][0]
    assert call["critical"] == 1
    assert call["incidents"][0]["id"] == _DEMO_ID + "#1"
    assert call["incidents"][0]["kind"] == "BARGE-IN"
    assert call["report"] == "autopsy-%s.html" % _DEMO_ID
    assert [k["id"] for k in m["contracts"]] == ["pin-6b6440627a76-1-barge-in"]
    assert m["contracts"][0]["expect"] == "yield"


def test_ui_lands_on_your_results_and_shows_them(checked, tmp_path):
    server, thread, base = _serve(checked, str(tmp_path / "fleet"))
    try:
        code, body = _get(base, "/local")
        assert code == 200
        assert _DEMO_ID in body
        assert "BARGE-IN" in body
        assert "pin-6b6440627a76-1-barge-in" in body
        code, raw = _get(base, "/local?format=json")
        assert code == 200 and json.loads(raw)["calls"][0]["id"] == _DEMO_ID
        code, report = _get(base, "/local/report/autopsy-%s.html" % _DEMO_ID)
        assert code == 200 and "<html" in report.lower()
        for bad in ("..%2Fcontracts", "autopsy-apx-zz.html", "x.html"):
            assert _get(base, "/local/report/" + bad)[0] == 404, bad
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_ui_command_lands_on_local_and_takes_results(monkeypatch):
    import hotato.serve as serve_mod

    seen = {}
    monkeypatch.setattr(serve_mod, "run_serve", lambda **kw: seen.update(kw) or 0)
    assert cli.main(["ui", "--no-open", "--results", "somewhere"]) == 0
    assert seen["landing"] == "/local"
    assert seen["results_dir"] == "somewhere"


def test_empty_folder_points_at_current_commands(tmp_path):
    html = _render.render_local_results(build_local_results(str(tmp_path)))
    assert "hotato check" in html and "hotato pin" in html


def test_report_path_refuses_anything_but_a_written_report(checked):
    assert report_path(str(checked), "autopsy-%s.html" % _DEMO_ID)
    for bad in ("../x.html", "autopsy-%s.json" % _DEMO_ID, "", "scan-scn-00.html"):
        assert report_path(str(checked), bad) is None


def _string_literals(path):
    """Every string constant in a module except docstrings (what the viewer
    renders or returns to a user)."""
    tree = ast.parse(open(path, encoding="utf-8").read())
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef,
                             ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(
                    getattr(body[0], "value", None), ast.Constant):
                docs.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docs:
            yield node.value


def test_no_viewer_page_names_a_retired_command():
    """Every ``hotato <command>`` the viewer can show must be live in this
    release (the retire table in hotato.retire is the source of truth)."""
    import hotato.serve as pkg

    folder = os.path.dirname(pkg.__file__)
    text = []
    for name in sorted(os.listdir(folder)):
        if name.endswith(".py"):
            text.extend(_string_literals(os.path.join(folder, name)))
    # adjacent literals are concatenated in the source; join so a command split
    # across two literals is still seen whole
    joined = "".join(text)
    retired = sorted({m.group(0) for m in re.finditer(
        r"hotato ([a-z][a-z-]*)(?: ([a-z][a-z-]*))?", joined)
        if retire.is_retired([w for w in m.groups() if w])})
    assert sorted(set(retired) - _ALLOWED) == []


# Phrases that match the pattern but are not a command to run, or a retired
# command with no successor that the viewer surfaces on purpose.
_ALLOWED = {
    "hotato console sidecar",        # a noun: the derived score file's name
    "hotato production evidence",    # a noun: the evidence database's name
    # the finalized-session export (R11); the retire row names no successor,
    # and the command still runs in this release
    "hotato production export-regression",
}

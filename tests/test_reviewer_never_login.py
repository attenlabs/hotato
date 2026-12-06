"""The OS login (USER, USERNAME, LOGNAME) reaches no file a contract path
writes: contract create, the CLI pin, the web UI pin and the fleet API all use
--reviewer / HOTATO_REVIEWER, else "unsigned"."""

import os
import re
import shutil
from importlib import resources

import pytest

from hotato import cli
from tests.test_serve_pin import _pin_form, _req, live  # noqa: F401

MARKER = "login-marker-7f3a9c"
HARD = str(resources.files("hotato").joinpath(
    "data", "audio", "01-hard-interruption.example.wav"))


def _set_login(monkeypatch):
    for k in ("USER", "USERNAME", "LOGNAME"):
        monkeypatch.setenv(k, MARKER)
    monkeypatch.delenv("HOTATO_REVIEWER", raising=False)


def _tree_has_marker(root):
    hits = []
    for d, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(d, f)
            try:
                data = open(p, "rb").read()
            except OSError:
                continue
            if MARKER.encode() in data:
                hits.append(p)
    return hits


def _reviewers(root):
    out = []
    for d, _, fs in os.walk(root):
        for f in fs:
            if f == "contract.json":
                out.append(open(os.path.join(d, f)).read())
    return out


def test_contract_create_ignores_the_login(tmp_path, monkeypatch):
    _set_login(monkeypatch)
    assert cli.main(["contract", "create", "--stereo", HARD, "--id", "c1",
                     "--onset", "2.40", "--expect", "yield",
                     "--out", str(tmp_path)]) == 0
    assert _tree_has_marker(tmp_path) == []
    assert any('"reviewer": "unsigned"' in b for b in _reviewers(tmp_path))


def test_cli_pin_ignores_the_login(tmp_path, monkeypatch, capsys):
    _set_login(monkeypatch)
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(HARD, src)
    assert cli.main(["check", str(src)]) == 0
    apx = re.search(r"pin: (apx-[0-9a-f]{12})", capsys.readouterr().out).group(1)
    assert cli.main(["pin", f"{apx}#1"]) == 0
    capsys.readouterr()
    assert _tree_has_marker(tmp_path) == []


def test_web_pin_and_fleet_api_ignore_the_login(live, monkeypatch):  # noqa: F811
    _set_login(monkeypatch)
    code, body, _h = _req(live.base, "/calls/call-pin/pin?format=json",
                          method="POST", token=live.token,
                          form=_pin_form(live, "call-pin"))
    assert code == 200, body
    assert _tree_has_marker(live.home) == []
    assert any('"reviewer": "unsigned"' in b for b in _reviewers(live.home))


def test_web_pin_uses_hotato_reviewer_when_set(live, monkeypatch):  # noqa: F811
    _set_login(monkeypatch)
    monkeypatch.setenv("HOTATO_REVIEWER", "Ada")
    code, body, _h = _req(live.base, "/calls/call-pin/pin?format=json",
                          method="POST", token=live.token,
                          form=_pin_form(live, "call-pin"))
    assert code == 200, body
    assert _tree_has_marker(live.home) == []
    assert any('"reviewer": "Ada"' in b for b in _reviewers(live.home))

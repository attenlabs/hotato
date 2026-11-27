"""Atlas ids on findings: the bundled snapshot is self-consistent and the id
and URL reach the CLI text, the JSON envelope and the HTML report."""
import json
import os
import re
import subprocess
import sys

import pytest

from hotato import autopsy
from hotato.atlas_ids import _snapshot, atlas_for_kind

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ID_RE = re.compile(r"^VFA-\d{4}-\d{4}$")


def test_snapshot_ids_exist_and_urls_match():
    snap = _snapshot()
    assert snap["kinds"] and snap["modes"]
    for kind, aid in snap["kinds"].items():
        assert kind in autopsy.COST_KIND_KEYS
        assert ID_RE.match(aid)
        mode = snap["modes"][aid]
        assert mode["id"] == aid
        assert mode["url"] == f"https://hotato.dev/atlas/{mode['name']}/"


def test_unmapped_kinds_have_no_atlas():
    assert atlas_for_kind("barge-in") is None
    assert atlas_for_kind("echo-suspected") is None


def _wav():
    return os.path.join(ROOT, "examples", "audio", "lat-03-prompt-response-overeager.example.wav")


def test_autopsy_output_carries_atlas_ids(tmp_path):
    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))
    r = subprocess.run([sys.executable, "-m", "hotato", "autopsy", _wav(), "--format", "json"],
                       cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode in (0, 1), r.stderr
    res = json.loads(r.stdout)
    assert any(i["kind_key"] == "talk-over" for i in res["incidents"])
    for inc in res["incidents"]:
        want = atlas_for_kind(inc["kind_key"])
        assert inc.get("atlas") == want
    text = autopsy.render_text(res)
    for inc in res["incidents"]:
        if inc.get("atlas"):
            assert inc["atlas"]["id"] in text and inc["atlas"]["url"] in text


def test_html_report_links_the_atlas_id(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    res, html = autopsy.run_autopsy(_wav())
    assert 'atlas: VFA-2026-0004 https://hotato.dev/atlas/agent-interrupts-caller/' in html


def test_synthetic_incident_renders_everywhere():
    inc = {"rank": 1, "id": "apx-x#1", "kind": "DEAD AIR", "kind_key": "dead-air",
           "severity": "CRITICAL", "t_sec": 1.0, "detail": "d", "plain_english": "p",
           "atlas": atlas_for_kind("dead-air")}
    res = {"source": "x.wav", "duration_sec": 2.0, "channels": 2, "mode": "stereo",
           "incidents": [inc], "total_incidents": 1,
           "summary": {"critical": 1, "warning": 0}, "cost": None,
           "report_path": "r", "id": "apx-x"}
    text = autopsy.render_text(res)
    assert "atlas: VFA-2026-0006  https://hotato.dev/atlas/dead-air-after-caller/" in text

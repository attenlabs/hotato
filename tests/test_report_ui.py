"""Report UI: call drawer, status chips, fix slot, prove compare view."""

from __future__ import annotations

import json
import re
from importlib import resources

from hotato import autopsy as A
from hotato import autopsy_view as V
from hotato import cli
from hotato import prove_view as PV

DEMO = str(resources.files("hotato").joinpath(
    "data", "demo", "failing", "audio", "fd-01-missed-interruption.example.wav"))


def _page(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result, html = A.run_autopsy(DEMO)
    return result, html


def test_drawer_chips_and_offline(tmp_path, monkeypatch):
    result, html = _page(tmp_path, monkeypatch)
    assert 'details class="drawer"' in html
    assert html.count('<details class="drawer"') == len(result["problems"])
    # two tracks drawn in the drawer waveform
    drawer = html.split('class="dwave"')[1].split('class="dleg"')[0]
    assert "<text" not in drawer                      # labels are HTML, outside the plot
    assert ">caller</span>" in drawer and ">agent</span>" in drawer
    assert 'class="waxis"' in drawer
    assert 'class="mini"' not in html                 # card strip removed
    assert 'class="drawer" id="d1" open' in html      # first drawer open
    assert "Why it matters" in html and html.count("Why it matters") == len(result["problems"])
    # transcript rows carry the interruption tag and a verdict with its reason
    assert "INTERRUPT" in html
    assert 'class="chip fail">FAIL' in html
    assert 'id="incidents"' in html and 'class="ilist"' in html
    # offline: no network reference of any kind
    assert not re.search(r'(src|href)="https?://(?!github\.com/attenlabs)', html)
    assert "<script src" not in html and "@import" not in html


def test_fix_slot_only_when_incident_carries_fix(tmp_path, monkeypatch):
    result, html = _page(tmp_path, monkeypatch)
    assert 'data-slot="change-this-setting"' not in html
    assert "SLOT change-this-setting" in html   # clearly marked, empty
    incs = [dict(i) for i in result["incidents"]]
    incs[0]["fix"] = {"setting": "stopSpeakingPlan.numWords", "from": 3, "to": 0}
    probs = V.merge_problems(incs)
    sc = V.build_scorecard(probs, None, result["mode"])
    html2 = A.build_report_html(result | {"incidents": incs}, [("caller", [0.1] * 650), ("agent", [0.1] * 650)],
                                problems=probs, scorecard=sc)
    assert "First setting to check" in html2
    assert "stopSpeakingPlan.numWords 3 → 0" in html2


def test_status_chip_override_and_empty():
    p = {"severity": "CRITICAL", "status": "fixed"}
    assert V.problem_status(p) == ("fixed", "FIXED")
    assert V.problem_status({"severity": "WARNING"}) == ("warn", "WARN")
    assert 'chip pass">PASS' in V._incident_list([])


def test_speech_spans_close_short_gaps():
    act = [True] * 10 + [False] * 5 + [True] * 10 + [False] * 40 + [True] * 2
    spans = V.speech_spans(act, 0.02)
    assert spans == [(0.0, 0.5)]


def _ev(eid, passed, tov, tty, onset=2.0):
    return {"event_id": eid, "scenario_id": eid, "title": eid, "expected_yield": True,
            "measurements": {"caller_onset_sec": onset},
            "verdict": {"passed": passed, "did_yield": tty is not None,
                        "talk_over_sec": tov, "seconds_to_yield": tty}}


def test_compare_rows_and_html():
    before = [_ev("a", False, 1.9, None), _ev("b", False, 1.4, 1.4), _ev("c", True, 0.1, 0.2)]
    after = [_ev("a", True, 0.2, 0.3), _ev("b", False, 1.2, 1.2), _ev("c", False, 1.0, 1.0)]
    rows = PV.compare_rows(before, after)
    assert [r["status"] for r in rows] == ["FIXED", "STILL FAILING", "REGRESSED"]
    html = PV.render_compare_html(rows)
    assert html.count('class="mrow"') == 6
    assert "FIXED" in html and "STILL FAILING" in html
    assert "http://" not in html and "https://" not in html


def test_prove_writes_compare_html(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    b, a = tmp_path / "b", tmp_path / "a"
    b.mkdir(); a.mkdir()
    def env(events):
        return {"tool": "hotato", "mode": "suite", "events": events, "offline": True,
                "summary": {"events": len(events), "passed": 0, "failed": 0}, "exit_code": 0}
    ev_b = [_ev(f"f{i}", False, 1.0, None) for i in range(3)]
    ev_a = [_ev(f"f{i}", True, 0.1, 0.2) for i in range(3)]
    (b / "r.json").write_text(json.dumps(env(ev_b)))
    (a / "r.json").write_text(json.dumps(env(ev_a)))
    out = tmp_path / "out"
    cli.main(["prove", "--before", str(b), "--after", str(a), "--out", str(out)])
    assert (out / "compare.html").exists()
    assert "FIXED 3" in (out / "compare.html").read_text()

"""Insights: scoring, gates, weekly flow and site overlay. Offline; Gemini is a fake."""
import json
import os

import pytest

import common
import insights as ins

FEED = {"entries": [
    {"atlas_id": "VFA-1", "url": "https://hotato.dev/atlas/a/", "pattern_class": "a", "statement": "Turn ends early.",
     "status": "open", "report_count": 4, "independent_sources": 2, "stacks": ["livekit"], "first_reported": "2026-01-02T00:00:00Z",
     "last_reported": "2026-11-01T00:00:00Z", "status_history": [], "references": [{"url": "https://example.org/x"}]},
    {"atlas_id": "VFA-2", "url": "https://hotato.dev/atlas/b/", "pattern_class": "b", "statement": "Echo loop.",
     "status": "open", "report_count": 2, "independent_sources": 1, "stacks": ["pipecat"], "first_reported": "2026-02-02T00:00:00Z",
     "last_reported": "2026-11-01T00:00:00Z", "status_history": [], "references": []}]}


@pytest.fixture
def store(tmp_path):
    return common.Store(local_dir=str(tmp_path / "b"))


def cur_after():
    f = json.loads(json.dumps(FEED))
    f["entries"][0]["report_count"] = 9
    f["entries"][1]["status"] = "fixed"
    f["entries"][1]["status_history"] = [{"to": "fixed", "evidence_date": "2026-11-20T00:00:00Z", "evidence_url": "https://github.com/o/r/pull/1"}]
    f["entries"].append(dict(f["entries"][0], atlas_id="VFA-3", report_count=1, stacks=["twilio"], status_history=[]))
    return f


def test_scoring_is_deterministic_and_finds_each_kind():
    prev, cur = ins.summarize(FEED), ins.summarize(cur_after())
    kinds = sorted(c["kind"] for c in ins.score(prev, cur, "2026-11-28"))
    assert ins.score(prev, cur, "2026-11-28") == ins.score(prev, cur, "2026-11-28")
    assert {"new_pattern", "fix_recorded", "report_spike", "threshold", "stack_spike"} <= set(kinds)
    assert ins.score(prev, prev, "2026-11-28") == []


def test_daily_first_pass_is_baseline_then_appends(store, monkeypatch):
    rec = {}
    assert ins.daily(store, rec, fetch=lambda u: json.dumps(FEED).encode()) == "0 candidates"
    assert store.get_json(ins.SNAPSHOT)
    assert ins.daily(store, rec, fetch=lambda u: json.dumps(cur_after()).encode()).endswith("candidates")
    assert len(store.get_json(ins.CANDIDATES)["items"]) >= 4


def test_daily_off_switch(store, monkeypatch):
    monkeypatch.setenv("INSIGHTS_ENABLED", "0")
    rec = {}
    assert "off" in ins.daily(store, rec, fetch=lambda u: 1 / 0)


def good():
    return {"title": "Fixes recorded for echo loops", "summary": "One echo loop mode now has a recorded fix.",
            "sections": [{"heading": "The fix", "paragraphs": [
                {"text": "VFA-2 is fixed per https://github.com/o/r/pull/1 on 2026-11-20 after 2 reports.", "cites": ["VFA-2"]}]}]}


def facts():
    cur = ins.summarize(cur_after())
    return ins.build_facts([{"kind": "fix_recorded", "ids": ["VFA-2"], "detail": {"reports": 2}, "day": "2026-11-27", "score": 8}], cur, "2026-11-28")


@pytest.mark.parametrize("edit,frag", [
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="It happened 7 times."), "number 7"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="See https://evil.example/x for 2 reports."), "link"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="A real fix for 2 reports."), "vouching"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="Coming soon for 2 reports."), "roadmap"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="Our customers saw 2 reports."), "customer"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="Hotato's model flags 2 reports."), "internals"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(cites=[]), "citation"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(cites=["VFA-99"]), "citation"),
    (lambda a: a["sections"][0]["paragraphs"][0].update(text="Three reports."), "spelled"),
])
def test_gates_refuse(edit, frag):
    a = good()
    edit(a)
    assert any(frag in p for p in ins.gate_problems(a, facts(), {"notes": []}))


def test_gates_pass_and_dedupe():
    assert ins.gate_problems(good(), facts(), {"notes": []}) == []
    pub = {"notes": [{"slug": "x", "title": "Fixes recorded for echo loops", "summary": "One echo loop mode now has a recorded fix."}]}
    assert any("too close" in p or "already" in p for p in ins.gate_problems(good(), facts(), pub))


class Fake:
    def __init__(self, out):
        self.out, self.calls = out, 0

    def run(self, prompt, ctx):
        self.calls += 1
        return json.dumps(self.out)


def seeded(store, live=True):
    store.put_json(ins.CANDIDATES, {"items": [
        {"kind": "fix_recorded", "ids": ["VFA-2"], "detail": {"reports": 2}, "day": common.now().strftime("%Y-%m-%d"), "score": 8, "key": "k1"},
        {"kind": "new_pattern", "ids": ["VFA-3"], "detail": {"reports": 1}, "day": common.now().strftime("%Y-%m-%d"), "score": 5, "key": "k2"}]})


def test_weekly_nothing_worth_sharing(store):
    rec = {}
    assert "nothing worth" in ins.weekly(store, rec, make_engines=lambda: 1 / 0)


def test_weekly_publish_and_overlay(store, monkeypatch, tmp_path):
    seeded(store)
    monkeypatch.setenv("DRY_RUN", "0")
    common._RUN.update(mode="live")
    d, r = Fake(good()), Fake({"verdict": "pass", "problems": []})
    rec = {}
    fetch = lambda u: json.dumps(cur_after()).encode()
    assert ins.weekly(store, rec, make_engines=lambda: (d, r), fetch=fetch) == "published"
    assert (d.calls, r.calls) == (1, 1)
    assert store.get_json(ins.PUBLISHED)["topics"] == ["k1", "k2"]
    assert ins.weekly(store, {}, make_engines=lambda: 1 / 0, fetch=fetch).startswith("nothing")  # topics used
    tree = tmp_path / "tree"
    (tree / "atlas").mkdir(parents=True)
    (tree / "atlas" / "index.html").write_text('<html><head><title>x</title><meta name="description" content="d"><link rel="canonical" href="c"></head><body><main id="main"><h1>Atlas</h1></main></body></html>')
    (tree / "atlas" / "feed.json").write_text(json.dumps({"entries": [{"atlas_id": "VFA-2", "url": "https://hotato.dev/atlas/b/"}]}))
    (tree / "atlas" / "sitemap.xml").write_text("<urlset></urlset>")
    assert ins.overlay(store, str(tree)) == 1
    page = (tree / "atlas/notes/fixes-recorded-for-echo-loops/index.html").read_text()
    assert page.count("<h1") == 1 and "https://hotato.dev/atlas/b/" in page and "<style" not in page
    assert "/atlas/notes/" in (tree / "atlas/index.html").read_text()
    assert "notes/fixes-recorded" in (tree / "atlas/sitemap.xml").read_text()


@pytest.mark.parametrize("verdict", [{"verdict": "fail", "problems": ["x"]}, {"verdict": "pass", "problems": ["x"]}, "junk"])
def test_weekly_reviewer_must_pass(store, monkeypatch, verdict):
    seeded(store)
    monkeypatch.setenv("DRY_RUN", "0")
    common._RUN.update(mode="live")
    rec = {}
    out = ins.weekly(store, rec, make_engines=lambda: (Fake(good()), Fake(verdict)), fetch=lambda u: json.dumps(cur_after()).encode())
    assert out == "refused" and not store.get_json(ins.PUBLISHED)


def test_weekly_shadow_saves_draft_only(store, monkeypatch):
    seeded(store)
    common._RUN.update(mode="shadow")
    monkeypatch.setenv("DRY_RUN", "1")
    out = ins.weekly(store, {}, make_engines=lambda: (Fake(good()), Fake({"verdict": "pass", "problems": []})),
                     fetch=lambda u: json.dumps(cur_after()).encode())
    assert out == "shadow" and not store.get_json(ins.PUBLISHED)


def test_terraform_declares_both_jobs():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    t = lambda f: open(os.path.join(root, "infra", f)).read()
    assert 'insights-daily' in t("main.tf") and 'insights-weekly' in t("main.tf")
    assert 'variable "insights_enabled"' in t("variables.tf") and "default     = true" in t("variables.tf").split("insights_enabled")[1]
    assert "0 14 * * 1" in t("schedule.tf")

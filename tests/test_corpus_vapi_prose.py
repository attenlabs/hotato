"""The sentences and pictures about the Vapi example set must match its measured numbers.

The numbers live in manifest.json and battery-result.json. The pages, the notes
and the sample report quote them, and have drifted from them before.
"""

import json
import os
import re

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DIR = os.path.join(_REPO, "corpus", "vapi-defaults")


def _text(*parts):
    with open(os.path.join(_DIR, *parts), encoding="utf-8") as fh:
        return fh.read()


def _flat(*parts):
    return " ".join(_text(*parts).split())


def _clips():
    return {c["id"]: c for c in json.loads(_text("manifest.json"))["clips"]}


def _prose_files():
    names = ["README.md", "RESULTS.md", "manifest.json", "build_vapi_defaults.py"]
    names += [
        os.path.join("scenarios", n)
        for n in sorted(os.listdir(os.path.join(_DIR, "scenarios")))
    ]
    return names


def test_readme_claims_only_the_agreement_between_clip_and_full_call_that_holds():
    readme = _flat("README.md")
    assert "agree on yield, talk-over and verdict for every clip" in readme
    assert "agree on every value" not in readme
    keys = ("scorable", "passed", "did_yield", "seconds_to_yield", "talk_over_sec")
    for cid, clip in _clips().items():
        full = clip["measured_full_call_44k"]
        assert {k: clip["measured"][k] for k in keys} == {k: full[k] for k in keys}, cid


def test_no_note_says_the_whole_correction_was_talked_over():
    for name in _prose_files():
        flat = _flat(name)
        assert "entire correction" not in flat, name
        assert "entire 1.01 s" not in flat, name


def test_notes_quote_the_current_measured_times():
    clips = _clips()

    def note(cid):
        clip = clips[cid]
        return clip["onset_derivation"] + " " + clip["agreement_with_field_note"]

    for cid in (
        "vapi-default-02-one-word-stop",
        "vapi-default-04-backchannel-restart",
        "vapi-default-04-backchannel-halt",
    ):
        assert "%.2f s" % clips[cid]["measured"]["seconds_to_yield"] in note(cid), cid
    gap = clips["vapi-default-09-pause-jump-in"]["measured"]["response_gap_sec"]
    assert "response_gap_sec %.2f" % gap in note("vapi-default-09-pause-jump-in")
    gap = clips["vapi-default-07-correction"]["measured_full_call_44k"]["response_gap_sec"]
    assert "%.2f s response_gap" % gap in note("vapi-default-07-correction")

    # Times from the earlier voice detection, which no current run produces.
    stale = (
        "1.46 s", "4.19 s", "31.1 s", "21.38 s", "3.44", "26.93", "36.83",
        "within 0.34 s", "0.34 s later", "4.66", "48.86", "8.7 s",
    )
    for name in _prose_files():
        flat = _flat(name)
        assert [s for s in stale if s in flat] == [], name


def test_scenario_labels_carry_the_same_notes_as_the_manifest():
    for cid, clip in _clips().items():
        if "label" not in clip:
            continue
        provenance = json.loads(_text(clip["label"]))["provenance"]
        for key in ("onset_derivation", "agreement_with_field_note"):
            assert provenance[key] == clip[key], (cid, key)


def test_sample_report_draws_the_committed_battery_times():
    if not os.path.exists(os.path.join(_DIR, "sample-report.html")):
        pytest.skip("sample-report.html is not in the source package")
    html = _text("sample-report.html")
    drawn = dict(re.findall(r"<title>(vapi-default-[a-z0-9-]+): ([0-9.]+)s</title>", html))
    events = json.loads(_text("battery-result.json"))["events"]
    measured = {
        e["event_id"]: "%.2f" % e["verdict"]["seconds_to_yield"]
        for e in events
        if e["verdict"]["seconds_to_yield"] is not None
    }
    assert drawn == measured


def test_results_page_counts_the_scored_moments_it_has():
    clips = _clips()
    # Script 7 agrees in part; scripts 2 and 3 disagree on did_yield.
    agreeing = len(clips) - 3
    assert "on %d of %d committed moments" % (agreeing, len(clips)) in _flat("RESULTS.md")


def test_notes_give_no_length_or_end_that_includes_the_detector_tail():
    # Each of these counts the 0.15 s release tail that the scores leave out.
    tailed = (
        "2.06 s long", "47.60 s (0.45 s", "49.48 s (0.38 s", "0.35 s total",
        "20.57 s (0.32 s", "36.49 s (0.32 s", "17.64 s (0.38 s",
        "19.67 to 26.63", "(0.72 s", "2.32 s run", "(1.52 s", "21.04 to 22.48",
        "19.75 s (0.91 s", "36.62 s (0.85 s", "66.18 s (0.75 s",
        "(0.25 s above", "19.27 s (0.59 s", "19.14 to 19.87", "(0.88 s",
        "5.69 to 6.85", "uninterrupted to 72.4 s",
    )
    for name in _prose_files():
        flat = _flat(name).replace('" "', "")  # joined string literals
        assert [s for s in tailed if s in flat] == [], name


def test_installed_demo_note_quotes_the_measured_yield():
    path = os.path.join(
        _REPO, "src", "hotato", "data", "demo", "failing", "scenarios",
        "fd-02-backchannel-yielded.json",
    )
    with open(path, encoding="utf-8") as fh:
        provenance = json.load(fh)["provenance"]
    assert "(0.17 s, peak" in provenance["onset_derivation"]
    assert "0.19 s later at 36.68 s" in provenance["onset_derivation"]
    assert "false yield 0.19 s" in provenance["agreement_with_field_note"]


def test_picture_caption_names_a_command_that_exists():
    for name in ("render_funnel.py", "both-directions-fail.svg"):
        text = _text(name)
        assert "hotato diagnose" not in text, name
        assert "hotato check --diagnose" in text, name

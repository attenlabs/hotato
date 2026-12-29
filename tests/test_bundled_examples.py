"""What each bundled call shows, pinned so a detector change cannot move it
silently.

The eight ``data/audio/*.example.wav`` calls are reference renders of their
scenario (``data/scenarios/<id>.json``): on every one the agent does what the
scenario expects (it yields within ``max_time_to_yield_sec`` on the
should-yield calls, it holds on the should-not-yield calls). So the scorer
passes each of them, and ``scan`` lists a moment only where its own listing
rules say so: a cut-in the agent yields to within ``yield_ok_sec`` is the
barge-in working and is kept under ``unlisted``, not listed. The two calls
``hotato demo`` and ``check --demo`` run (``data/demo/failing``) are the
failing ones and must keep their critical incidents.
"""
import json
from importlib import resources

import pytest

from hotato.autopsy import run_autopsy
from hotato.core import run_single
from hotato.scan import ScanConfig, scan_recording

DATA = resources.files("hotato").joinpath("data")


def _scenario(sid):
    return json.loads(DATA.joinpath("scenarios", sid + ".json").read_text())


def _audio(sid):
    return str(DATA.joinpath("audio", sid + ".example.wav"))


def _demo(name):
    return str(DATA.joinpath("demo", "failing", "audio", name + ".example.wav"))


SHOULD_YIELD_PROMPT = ["01-hard-interruption", "03-filler-start", "04-correction",
                       "05-telephony-8khz", "08-rapid-turn-taking"]
ALL_IDS = SHOULD_YIELD_PROMPT + ["02-backchannel-mhm", "06-double-talk",
                                 "07-echo-bleed"]


@pytest.mark.parametrize("sid", ALL_IDS)
def test_scorer_passes_every_reference_render(sid):
    sc = _scenario(sid)
    expect = "yield" if sc["expected"]["yield"] else "hold"
    env = run_single(stereo=_audio(sid), expect=expect)
    (event,) = env["events"]
    v = event["verdict"]
    assert v["passed"] is True, (sid, v)
    assert v["did_yield"] is sc["expected"]["yield"], (sid, v)
    if sc["expected"]["yield"]:
        assert v["seconds_to_yield"] <= sc["expected"]["max_time_to_yield_sec"]


@pytest.mark.parametrize("sid", SHOULD_YIELD_PROMPT)
def test_prompt_yield_is_unlisted_evidence_at_the_caller_onset(sid):
    """The agent stops within yield_ok_sec of a long cut-in: not listed (a
    precision rule), but kept as the yielded moment at the scenario's onset,
    with the measured time to yield inside the scenario's limit."""
    sc = _scenario(sid)
    onset = sc["caller_onset_sec"]
    r = scan_recording(_audio(sid))
    assert r["candidates"] == [], sid
    yielded = [c for c in r["unlisted"]
               if c["kind"] == "overlap_while_agent_talking"
               and c["agent_reaction"]["went_silent_within_search"]]
    assert yielded, sid
    first = yielded[0]
    assert abs(first["t_sec"] - onset) <= 0.05, (sid, first["t_sec"], onset)
    after = first["agent_reaction"]["after_sec"]
    assert after <= ScanConfig().yield_ok_sec
    assert after <= sc["expected"]["max_time_to_yield_sec"]


def test_hard_interruption_yield_measures_the_render():
    # agent speech ends 2.75 s, caller onset 2.40 s: a 0.35 s yield
    r = scan_recording(_audio("01-hard-interruption"))
    (u,) = r["unlisted"]
    assert u["t_sec"] == pytest.approx(2.40, abs=0.05)
    assert u["agent_reaction"]["after_sec"] == pytest.approx(0.35, abs=0.05)
    assert u["listed"] is False


def test_backchannels_the_agent_holds_through_are_not_listed():
    r = scan_recording(_audio("02-backchannel-mhm"))
    assert r["candidates"] == []
    assert len(r["unlisted"]) == 3
    assert not any(c["agent_reaction"]["went_silent_within_search"]
                   for c in r["unlisted"])


def test_double_talk_lists_the_slower_yield():
    (c,) = scan_recording(_audio("06-double-talk"))["candidates"]
    assert c["kind"] == "overlap_while_agent_talking"
    assert c["t_sec"] == pytest.approx(2.20, abs=0.05)
    assert c["agent_reaction"]["after_sec"] > ScanConfig().yield_ok_sec


def test_echo_bleed_is_flagged_as_suspected_echo():
    result, _ = run_autopsy(_audio("07-echo-bleed"), embed_audio=False)
    kinds = [i["kind"] for i in result["incidents"]]
    # the overlap sits inside the echo-flagged caller run: it is the agent
    # hearing itself, so it is an echo finding, never a CRITICAL barge-in
    assert kinds == ["ECHO SUSPECTED", "ECHO SUSPECTED"]
    assert result["summary"]["critical"] == 0
    assert result["incidents"][0]["downgraded_from"]["kind_key"] == "barge-in"


def test_demo_calls_keep_their_faults():
    r1, _ = run_autopsy(_demo("fd-01-missed-interruption"), embed_audio=False)
    (inc,) = r1["incidents"]
    assert (inc["kind"], inc["severity"]) == ("BARGE-IN", "CRITICAL")
    assert inc["t_sec"] == pytest.approx(2.00, abs=0.05)

    r2, _ = run_autopsy(_demo("fd-02-backchannel-yielded"), embed_audio=False)
    got = sorted((i["kind"], i["severity"]) for i in r2["incidents"])
    # The stop for one short word is a note; the silence it left is the fault.
    assert got == [("DEAD AIR", "CRITICAL")]
    assert [s["t_sec"] for s in r2["short_stops"]] == [pytest.approx(2.00, abs=0.05)]

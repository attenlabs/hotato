"""The bundled judge rubric packs and the rubric knowledge source.

Every pack is exercised through the offline FAKE judge (canned responses,
injected), the same test double the rubric lane's own suite uses, so the
shipped path runs with no daemon and no network.
"""
import json

import pytest

from hotato import rubric as R
from tests.test_rubric import FakeJudge, _fail

EXPECTED_PACKS = (
    "call-resolution", "compliance-disclosure-read", "csat-proxy", "empathy",
    "hallucination", "instruction-following", "sentiment-trajectory",
    "task-completion",
)

_TX = [
    {"role": "agent", "text": "Thanks for calling. This call may be recorded for quality."},
    {"role": "caller", "text": "My order never arrived and I am really frustrated."},
    {"role": "agent", "text": "I am sorry it did not arrive. I have sent a replacement today."},
    {"role": "caller", "text": "Great, thank you so much for sorting that out."},
]
_KB = "Replacements ship the same day. Refunds take 5 business days."


def _pass_on(turn=3, quote="thank you so much"):
    return json.dumps({"verdict": "pass", "rationale": "the transcript shows it",
                       "citations": [{"turn": turn, "quote": quote}]})


class RecordingJudge(FakeJudge):
    """A FakeJudge that also keeps every user prompt it was sent."""

    def __init__(self, responses, **kw):
        super().__init__(responses, **kw)
        self.prompts = []

    def complete(self, system, user):
        self.prompts.append(user)
        return super().complete(system, user)


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


# --- the packs themselves -----------------------------------------------------------

def test_the_eight_packs_ship():
    assert R.rubric_pack_names() == sorted(EXPECTED_PACKS)


@pytest.mark.parametrize("name", EXPECTED_PACKS)
def test_each_pack_states_pass_and_fail_criteria(name):
    rubrics = R.load_rubric_pack(name)
    assert len(rubrics) == 1
    r = rubrics[0]
    assert r["id"] == name and r["kind"] == "judge_rubric"
    assert "PASS:" in r["criterion"] and "FAIL:" in r["criterion"]
    assert r["examples"]["pass"] and r["examples"]["fail"]
    assert r["dimension"] in ("outcome", "policy", "conversation")
    assert r["evidence"] == ["transcript"]


def test_knowledge_modes_per_pack():
    modes = {e["name"]: e["knowledge"] for e in R.rubric_pack_entries()}
    assert modes["hallucination"] == ["required"]
    assert modes["instruction-following"] == ["optional"]
    assert modes["compliance-disclosure-read"] == ["optional"]
    assert all(modes[n] == [] for n in ("task-completion", "sentiment-trajectory",
                                        "csat-proxy", "empathy", "call-resolution"))


@pytest.mark.parametrize("name", EXPECTED_PACKS)
def test_each_pack_passes_and_fails_through_the_stub_judge(name):
    rubric = R.load_rubric_pack(name)[0]
    ok = R.evaluate_rubric(rubric, transcript=_TX, judge=FakeJudge([_pass_on()]),
                           knowledge=_KB)
    assert ok["status"] == "PASS"
    assert ok["deterministic"] is False
    assert ok["judge"]["citations"] == [
        {"type": "transcript_span", "turn": 3, "quote": "thank you so much"}]
    bad = R.evaluate_rubric(rubric, transcript=_TX, judge=FakeJudge([_fail("no")]),
                            knowledge=_KB)
    assert bad["status"] == "FAIL"
    assert bad["review"]["human_required"] is True


@pytest.mark.parametrize("name", EXPECTED_PACKS)
def test_each_pack_is_inconclusive_without_a_transcript(name):
    judge = FakeJudge([_pass_on()])
    res = R.evaluate_rubric(R.load_rubric_pack(name)[0], transcript=None, judge=judge,
                            knowledge=_KB)
    assert res["status"] == "INCONCLUSIVE"
    assert judge.calls == 0


def test_unknown_pack_names_the_available_ones():
    with pytest.raises(ValueError, match="available: call-resolution"):
        R.load_rubric_pack("nope")


# --- knowledge source --------------------------------------------------------------

def test_hallucination_without_knowledge_is_inconclusive_with_no_model_call():
    judge = FakeJudge([_pass_on()])
    res = R.evaluate_rubric(R.load_rubric_pack("hallucination")[0], transcript=_TX,
                            judge=judge)
    assert res["status"] == "INCONCLUSIVE"
    assert "knowledge source" in res["rationale"]
    assert judge.calls == 0
    assert res["input_refs"]["knowledge_sha256"] is None


def test_knowledge_is_rendered_bound_and_recorded():
    judge = RecordingJudge([_pass_on()])
    res = R.evaluate_rubric(R.load_rubric_pack("hallucination")[0], transcript=_TX,
                            judge=judge, knowledge=_KB)
    assert "KNOWLEDGE SOURCE" in judge.prompts[0] and _KB in judge.prompts[0]
    assert res["input_refs"]["knowledge_sha256"] == R._sha256_text(_KB)
    other = R.evaluate_rubric(R.load_rubric_pack("hallucination")[0], transcript=_TX,
                              judge=FakeJudge([_pass_on()]), knowledge=_KB + " More.")
    assert other["judge"]["cache_key"] != res["judge"]["cache_key"]


def test_optional_knowledge_runs_without_a_source_and_says_so():
    judge = RecordingJudge([_pass_on()])
    res = R.evaluate_rubric(R.load_rubric_pack("compliance-disclosure-read")[0],
                            transcript=_TX, judge=judge)
    assert res["status"] == "PASS"
    assert "(no knowledge source supplied)" in judge.prompts[0]


def test_a_rubric_without_knowledge_never_sees_it_and_keeps_its_cache_key():
    rubric = R.load_rubric_pack("empathy")[0]
    j1, j2 = RecordingJudge([_pass_on()]), RecordingJudge([_pass_on()])
    a = R.evaluate_rubric(rubric, transcript=_TX, judge=j1)
    b = R.evaluate_rubric(rubric, transcript=_TX, judge=j2, knowledge=_KB)
    assert a["judge"]["cache_key"] == b["judge"]["cache_key"]
    assert j1.prompts == j2.prompts
    assert "KNOWLEDGE SOURCE" not in j1.prompts[0]
    assert "knowledge_sha256" not in a["input_refs"]


def test_prompt_of_a_rubric_without_knowledge_is_pinned():
    # The exact rendering a rubric without ``knowledge`` had before the
    # knowledge source existed: its prompt (and so its cache key) is unchanged.
    rubric = R.validate_rubric_object(
        {"id": "p", "criterion": "polite?", "examples": {"pass": "a", "fail": "b"}})
    got = R._render_user_prompt(rubric, R._norm_turns(_TX[:1]), [], _KB)
    assert got == (
        "RUBRIC CRITERION: polite?\n"
        "Example that should PASS: a\n"
        "Example that should FAIL: b\n"
        "\n"
        "TRANSCRIPT (numbered turns):\n"
        f"[0] agent: {_TX[0]['text']}\n"
        "\n"
        "Return ONLY the JSON verdict object described in the system instructions.")


def test_knowledge_mode_is_validated():
    with pytest.raises(ValueError, match="'knowledge'"):
        R.validate_rubric_object({"id": "x", "criterion": "c?", "knowledge": "maybe"})
    norm = R.validate_rubric_object({"id": "x", "criterion": "c?", "knowledge": None})
    assert "knowledge" not in norm


def test_lane_threads_knowledge_to_every_rubric():
    env = R.evaluate_rubric_lane(
        R.rubrics_for_run(None, ["hallucination", "empathy"]), transcript=_TX,
        judge=FakeJudge([_pass_on()]), knowledge=_KB)
    assert [r["status"] for r in env["results"]] == ["PASS", "PASS"]


def test_load_knowledge_file_refuses_empty_oversize_and_non_utf8(tmp_path):
    good = tmp_path / "kb.md"
    good.write_text(_KB, encoding="utf-8")
    assert R.load_knowledge_file(str(good)) == _KB
    empty = tmp_path / "empty.md"
    empty.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        R.load_knowledge_file(str(empty))
    big = tmp_path / "big.md"
    big.write_bytes(b"a" * (R.KNOWLEDGE_MAX_BYTES + 1))
    with pytest.raises(ValueError, match="larger than"):
        R.load_knowledge_file(str(big))
    binary = tmp_path / "bin.md"
    binary.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ValueError, match="UTF-8"):
        R.load_knowledge_file(str(binary))


# --- merging packs with a rubrics file ---------------------------------------------

def test_rubrics_for_run_merges_and_refuses_duplicates(tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"version": 1, "rubrics": [
        {"id": "polite", "criterion": "polite?"}]}), encoding="utf-8")
    ids = [r["id"] for r in R.rubrics_for_run(str(f), ["empathy", "csat-proxy"])]
    assert ids == ["polite", "empathy", "csat-proxy"]
    with pytest.raises(ValueError, match="duplicate rubric id 'empathy'"):
        R.rubrics_for_run(None, ["empathy", "empathy"])
    clash = tmp_path / "c.json"
    clash.write_text(json.dumps({"rubrics": [{"id": "empathy", "criterion": "c?"}]}),
                     encoding="utf-8")
    with pytest.raises(ValueError, match="collides with the --rubrics file"):
        R.rubrics_for_run(str(clash), ["empathy"])
    with pytest.raises(ValueError, match="--rubrics FILE, --pack NAME"):
        R.rubrics_for_run(None, [])

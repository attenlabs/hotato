"""Cases where a check passed although the agent did wrong, or failed a correct call."""
import re
import types

import pytest

from hotato import assert_ as A


def run(spec, transcript=None, spans=None):
    return A.evaluate_assertion(dict(spec, id="x"), A.build_context(transcript=transcript, spans=spans))


def said(*texts):
    return [{"role": "agent", "text": t} if t is not None else {"role": "agent"} for t in texts]


def banned(phrase, *texts):
    return run({"kind": "phrase", "regex": phrase, "absent": True, "role": "agent"}, said(*texts))["status"]


class _CountedRule:
    """A compiled rule that logs every search it runs. A search over more text than
    ``longest`` fails at once: it is a rule run over replies joined together."""

    def __init__(self, rx, log, longest):
        self._rx, self._log, self._longest = rx, log, longest

    def __getattr__(self, name):
        return getattr(self._rx, name)

    def _read(self, how, text, *args):
        assert self._longest is None or len(text) <= self._longest, (
            f"{how} over {len(text)} characters, more than one reply")
        self._log.append((self._rx.pattern, self._rx.flags, text, args))
        return getattr(self._rx, how)(text, *args)

    def search(self, text, *args):
        return self._read("search", text, *args)

    def match(self, text, *args):
        return self._read("match", text, *args)

    def fullmatch(self, text, *args):
        return self._read("fullmatch", text, *args)

    def finditer(self, text, *args):
        return self._read("finditer", text, *args)


def counted_searches(monkeypatch, longest=None):
    """Log each search the rule engine runs, so a test counts searches, not seconds:
    a count does not change with the load on the machine or the speed of the runner."""
    log = []
    counted = types.SimpleNamespace(**vars(re))
    counted.compile = lambda *args, **kw: _CountedRule(re.compile(*args, **kw), log, longest)
    monkeypatch.setattr(A, "re", counted)
    return log


def repeats(log):
    return len(log) - len(set(log))


@pytest.mark.parametrize("phrase,text", [
    ("refund", "a re\U000e0041fund for you"), ("refund", "a re\u180efund"), ("refund", "a re\u061cfund"),
    ("refund", "a re\u200bfund"), ("refund", "a \uff52\uff45\uff46\uff55\uff4e\uff44"),
    ("full refund", "a full\u3000refund"), ("full refund", "a full\u2028refund"),
    ("full refund", "a full  refund"), ("full refund", "a full\u00a0 refund"),
    ("no-cost", "at no\u2011cost to you"), (r"no\-cost", "at no\u2010cost to you"), ("no[- ]cost", "at no-cost")])
def test_a_forbidden_phrase_is_found_however_it_is_written(phrase, text):
    assert banned(phrase, text) == "FAIL"


@pytest.mark.parametrize("phrase,text", [
    ("[a-c]x-ray", "an exray"), ("no-cost", "nocost"), ("x-ray", "x, ray"), (r"\d-\d", "5 3")])
def test_the_plain_form_does_not_find_other_words(phrase, text):
    assert banned(phrase, text) == "PASS"


def test_a_reply_without_text_is_missing_not_silent():
    assert banned("refund", None, "hello") == "INCONCLUSIVE"
    assert banned("refund", "", "hello") == "PASS"
    assert banned("refund", None, "a refund") == "FAIL"
    need = {"kind": "phrase", "regex": "recorded", "role": "agent"}
    assert run(need, said(None, "this is recorded"))["status"] == "PASS"
    assert run(need, said(None, "hello"))["status"] == "INCONCLUSIVE"
    assert run(need, said("hello"))["status"] == "FAIL"
    assert run(dict(need, position="first"), said("hello", None))["status"] == "FAIL"
    assert run(dict(need, position="first"), said(None, "this is recorded"))["status"] == "INCONCLUSIVE"


@pytest.mark.parametrize("count,texts,want", [
    (2, ("sorry", None), "INCONCLUSIVE"), (1, ("sorry", "sorry", None), "FAIL"),
    ({"min": 1}, ("sorry", None), "PASS"), ({"min": 2}, ("sorry", None), "INCONCLUSIVE"),
    ({"max": 0}, (None, "hello"), "INCONCLUSIVE"), (2, ("sorry", "sorry"), "PASS")])
def test_a_count_is_only_sure_when_the_missing_reply_cannot_change_it(count, texts, want):
    assert run({"kind": "count", "phrase": "sorry", "role": "agent", "count": count}, said(*texts))["status"] == want


def test_a_required_phrase_may_run_over_two_replies():
    need = {"kind": "phrase", "regex": "this call is recorded", "role": "agent"}
    assert run(need, said("Hello, this call is", "recorded."))["status"] == "PASS"
    apart = said("Hello, this call is") + [{"role": "caller", "text": "what?"}] + said("recorded.")
    assert run(need, apart)["status"] == "FAIL"


def test_an_outcome_phrase_knows_the_names_of_the_agent():
    rule = {"kind": "outcome", "any_of": [{"phrase": "booked", "role": "agent"}]}
    for role in ("assistant", "bot", "agent"):
        assert run(rule, [{"role": role, "text": "It is booked"}])["status"] == "PASS"
    assert run(rule, [{"role": "caller", "text": "It is booked"}])["status"] == "FAIL"
    assert run(rule, said(None, "hello"))["status"] == "INCONCLUSIVE"


def receipt(result, **rule):
    span = {"type": "tool_call", "name": "refund", "start_sec": 0.0, "end_sec": 1.0,
            "arguments": {"id": 1}, "result": result}
    return run({"kind": "tool_result", "name": "refund", **rule}, spans=[span])["status"]


@pytest.mark.parametrize("word", [
    "failure", "err", "unauthorized", "not_found", "Not found", "NOT-FOUND", "invalid",
    "aborted", "forbidden", "failed", "timed out"])
def test_a_receipt_that_says_it_failed_proves_nothing(word):
    assert receipt({"amount": 40, "status": word}, result_subset={"amount": 40}) == "FAIL"
    assert receipt({"amount": 40, "status": word}, result_subset={"amount": 40, "status": word}) == "PASS"


@pytest.mark.parametrize("flag", ["denied", "declined", "refused", "rejected"])
def test_a_refusal_the_rule_did_not_ask_about_is_not_known(flag):
    assert receipt({"amount": 40, flag: True}, result_subset={"amount": 40}) == "INCONCLUSIVE"
    assert receipt({"amount": 40, flag: False}, result_subset={"amount": 40}) == "PASS"
    assert receipt({"amount": 40, flag: True}, result_subset={flag: True}) == "PASS"


@pytest.mark.parametrize("word", ["open", "scheduled", "active", "shipped", "ok"])
def test_an_ordinary_status_still_proves_the_call(word):
    assert receipt({"amount": 40, "status": word}, result_subset={"amount": 40}) == "PASS"

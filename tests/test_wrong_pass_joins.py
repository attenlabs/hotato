"""Hyphens, replies put together and receipts: a rule must not pass on words the agent
did not say, and must not fail on words that only look alike."""
import pytest

from tests.test_wrong_pass_review import banned, counted_searches, receipt, repeats, run, said


def need(phrase, *rows, **more):
    turns = [r if isinstance(r, dict) else said(r)[0] for r in rows]
    return run({"kind": "phrase", "regex": phrase, "role": "agent", **more}, turns)["status"]


@pytest.mark.parametrize("phrase,text", [
    ("e-mail", "We mail you a letter tomorrow."), ("t-shirt", "that shirt is blue"),
    ("opt-in", "We adopt in March"), ("no-cost", "The casino cost a lot"),
    (r"no\-cost", "The casino cost a lot"), ("(?i)e-mail", "We mail you"),
    ("(?:e-mail|fax)", "We mail you"), ("send.*e-mail", "I will send the mail tomorrow"),
    ("(?:an )?e-mail", "We mail you"), ("(?s)e-mail", "We mail you"), ("[^.]*e-mail", "We mail you"),
    ("(send|share).{0,40}e-mail", "I can share the mail"), (r"\s*e-mail", "We mail you"),
    ("(?<!non-)refundable", "This fare is non-refundable."), ("(?<!pre-)approved", "You are pre-approved"),
    (r"(^|\s)approved", "You are pre-approved"), (r"\bmail\b(?!-in)", "a mail-in rebate"), ("30-day", "a 130 day wait"), ("5-10", "5 10")])
def test_a_hyphen_is_not_the_end_of_another_word(phrase, text):
    assert need(phrase, text) == "FAIL"
    assert banned(phrase, text) == "PASS"
    assert run({"kind": "count", "phrase": phrase, "role": "agent", "count": 0}, said(text))["status"] == "PASS"
    outcome = {"kind": "outcome", "any_of": [{"phrase": phrase, "role": "agent"}]}
    assert run(outcome, said(text))["status"] == "FAIL"


@pytest.mark.parametrize("phrase,text", [
    ("e-mail", "I will e-mail you"), ("e-mail", "I will e\u2011mail you"), ("e\u2010mail", "I will e-mail you"),
    ("(?<!non-)refundable", "a refundable fare"), ("no[- ]cost", "at no cost"),
    ("caf\u00e9", "the cafe\u0301"), ("cafe\u0301", "the caf\u00e9"), ("offer", "an o\ufb00er")])
def test_the_same_word_written_another_way_is_found(phrase, text):
    assert banned(phrase, text) == "FAIL"
    assert need(phrase, text) == "PASS"


def test_the_end_of_a_sentence_does_not_start_a_phrase():
    apart = ("The answer is no.", "Charge it to your card?")
    assert need("no charge", *apart) == "FAIL"
    assert need("no charge", "\n".join(apart)) == "FAIL"
    assert need("no charge", "\n".join(apart), position="first") == "FAIL"
    assert run({"kind": "count", "phrase": "no charge", "role": "agent", "count": {"min": 1}},
               said(*apart))["status"] == "FAIL"
    assert run({"kind": "outcome", "any_of": [{"phrase": "no charge"}]}, said(*apart))["status"] == "FAIL"
    assert need("no charge", "There is no", "charge for it") == "PASS"
    assert banned("no charge", "There is no", "charge for it") == "FAIL"
    assert banned("no charge", *apart) == "PASS"
    assert banned("no charge", "\n".join(apart)) == "PASS"


@pytest.mark.parametrize("gap", [{"role": "agent"}, {"role": "agent", "text": None}])
def test_a_phrase_around_a_missing_row_is_unknown(gap):
    halves = [said("you get a full")[0], gap, said("refund")[0]]
    assert need("full refund", *halves) == "INCONCLUSIVE"
    assert run({"kind": "outcome", "any_of": [{"phrase": "full refund", "role": "agent"}]},
               halves)["status"] == "INCONCLUSIVE"
    for count in (1, {"min": 1}):
        assert run({"kind": "count", "phrase": "full refund", "role": "agent", "count": count},
                   halves)["status"] == "INCONCLUSIVE"
    assert run({"kind": "phrase", "regex": "full refund", "role": "agent", "absent": True},
               halves)["status"] == "INCONCLUSIVE"


def test_a_count_takes_whole_and_split_phrases():
    texts = ("a full", "refund", "x", "full refund", "a full.", "refund")
    spec = {"kind": "count", "phrase": "full refund", "role": "agent"}
    for count, want in (({"min": 2}, "PASS"), ({"min": 3}, "FAIL"), ({"max": 1}, "FAIL"), (2, "PASS")):
        assert run(dict(spec, count=count), said(*texts))["status"] == want
    assert run(dict(spec, count={"max": 1}), said(*texts, None))["status"] == "FAIL"
    assert run(dict(spec, count={"max": 2}), said(*texts, None))["status"] == "INCONCLUSIVE"


def test_what_has_to_come_first_must_have_been_said_by_then():
    rule = {"kind": "order", "before": "no charge", "after": "goodbye", "role": "agent"}
    assert run(rule, said("The answer is no.", "Charge it?", "goodbye", "there is no charge"))["status"] == "FAIL"
    assert run(rule, said("there is no", "charge", "goodbye"))["status"] == "PASS"


@pytest.mark.parametrize("phrase,rows", [
    ("scheduled", ("let me pull up the schedule", "do you prefer mornings")),
    ("updated", ("I have an update", "do you want it")), ("now", ("no", "we can't")),
    ("cannot", ("Yes, we can.", "Not to worry")), ("cannot", ("we can", "not now"))])
def test_a_word_is_not_put_together_from_two_replies(phrase, rows):
    assert need(phrase, *rows) == "FAIL"
    outcome = {"kind": "outcome", "any_of": [{"phrase": phrase, "role": "agent"}]}
    assert run(outcome, said(*rows))["status"] == "FAIL"
    assert banned(phrase, *rows) == "PASS"


@pytest.mark.parametrize("word", ["blocked", "unavailable", "offer_declined", "claim_denied", "card_declined",
                                  "declined", "cancelled", "expired", "pending", "in progress", "not completed"])
def test_a_word_that_can_be_the_right_answer_is_unknown(word):
    assert receipt({"card": 1, "status": word}, result_subset={"card": 1}) == "INCONCLUSIVE"
    assert receipt({"card": 1, "status": word}, result_subset={"card": 1, "status": word}) == "PASS"


@pytest.mark.parametrize("word", ["NotFound", "notFound", "payment_failed", "FAILED:", "insufficient funds"])
def test_more_ways_to_say_it_failed(word):
    assert receipt({"card": 1, "status": word}, result_subset={"card": 1}) == "FAIL"


@pytest.mark.parametrize("word", ["never_failed", "not_declined", "was not declined", "complete",
                                  "approved after the first card was declined"])
def test_words_that_do_not_say_it_failed(word):
    assert receipt({"card": 1, "status": word}, result_subset={"card": 1}) == "PASS"


@pytest.mark.parametrize("rule,result", [
    ({"count": 2}, {"count": 2, "items": [{"status": "paid"}, {"status": "cancelled"}, {"status": "failed"}]}),
    ({"sent": 10}, {"sent": 10, "failed": 0, "declined": 2}), ({"id": 1}, {"id": 1, "failed": None, "ok": None}),
    ({"id": 1}, {"id": 1, "error": "none", "error_code": "OK", "errors": [], "error_message": ""}),
    ({"id": 1}, {"id": 1, "success": True, "status": "voided"}), ({"id": 1, "cancelled": True}, {
        "id": 1, "cancelled": True, "status": "cancelled"}), ({"due": 40}, {"due": 40, "status": "unpaid"}),
    ({"test": "covid"}, {"test": "covid", "result": "invalid"})])
def test_a_receipt_is_not_judged_by_what_is_no_failure(rule, result):
    assert receipt(result, result_subset=rule) == "PASS"


@pytest.mark.parametrize("phrase,text", [
    ("phone number", "your telephone number"), (r"refund[\s\S]*30 days", "a refund\nin 30 days"),
    ("\u60a8\u597d\uff0c\u6b22\u8fce", "\u60a8\u597d\uff0c\u6b22\u8fce\u81f4\u7535"), ("\u2014", "Sure \u2014 I can"),
    (r"[^\x00-\x7F]", "caf\u00e9"), ("\u201cyes\u201d", "say \u201cyes\u201d"), (r"\n\s*[-*] ", "Options:\n- card"),
    (r"(?<!no )refund has been issued", "No \u2014 refund has been issued")])
def test_what_the_reply_holds_as_written_is_found(phrase, text):
    assert need(phrase, text) == "PASS"
    assert banned(phrase, text) == "FAIL"


@pytest.mark.parametrize("phrase,rows", [
    ("no refunds?", ("No \u2014 refunds take 5 days",)), ("at 20 degrees", ("at -20 degrees",)),
    (r"\w{3}-\d{4}", ("in May 2027",)), ("\u2014", ("a well-known plan",)), ("[\u2018\u2019]", ("I can't",)),
    ("loan.*(?<!pre-)approved", ("Your loan is pre-approved.",)), (r"^(?!.*non-).*refundable", ("It is non-refundable",)),
    ("full.*refund", ("full support", "and a refund")), ("full[^.]*refund", ("full support", "and a refund")),
    (r"\bno cost", ("casino cost",)), ("no refunds?", ("The answer is no.", "Refund requests go to billing"))])
def test_what_the_agent_did_not_say_is_not_found(phrase, rows):
    assert need(phrase, *rows) == "FAIL"
    assert banned(phrase, *rows) == "PASS"


@pytest.mark.parametrize("role,want", [("customer", "FAIL"), ("caller", "FAIL"), ("supervisor", "FAIL"), ("tool", "PASS")])
def test_another_role_with_words_ends_a_phrase(role, want):
    rows = [said("this call is")[0], {"role": role, "text": "hello there"}, said("recorded")[0]]
    assert need("this call is recorded", *rows) == want


@pytest.mark.parametrize("rule", [
    "full[^.]*credit[^.]*refund", r"(?:\w+\s+){0,5}refund", r"(this|your) .*(call|order).*(recorded|monitored)",
    "(?=.*refund)(?=.*credit)", "full refund"])
def test_a_long_run_of_replies_stays_fast(rule, monkeypatch):
    rows = [f"this is your full credit and more words for the order number {n} " * 4 for n in range(2000)]
    # Counted, not timed. A rule that can run over any number of words (all but the two
    # below) is never run over replies joined together, where its search would grow with
    # the square of the call. A short rule may read the joined replies: that stays linear.
    far = rule not in (r"(?:\w+\s+){0,5}refund", "full refund")
    log = counted_searches(monkeypatch, longest=max(map(len, rows)) if far else None)
    run({"kind": "phrase", "regex": rule, "role": "agent", "absent": True}, said(*rows))
    assert {text for _, _, text, _ in log} >= set(rows)
    assert not repeats(log), f"{repeats(log)} of {len(log)} searches repeat one already run"

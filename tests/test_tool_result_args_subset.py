"""tool_result receipts: a receipt proves only its own call.

A refund receipt for order A must never clear order B, a call that recorded an
error is never a receipt, a rule key the kind does not read is refused, missing
evidence reads INCONCLUSIVE, and JSON-string arguments are matched once decoded.
"""
import json
import os
import re
from pathlib import Path

import pytest

from hotato import assert_ as A
from hotato import cli
from hotato.conversation_test import build_scenario_starter

ROOT = Path(__file__).resolve().parents[1]

RULE = {"kind": "tool_result", "id": "refunded", "name": "refund",
        "args_subset": {"order": "B"}, "result_subset": {"paid": True}}
PLAIN = {"kind": "tool_result", "id": "refunded", "name": "refund",
         "result_subset": {"paid": True}}


def _span(order, paid, i, **extra):
    span = {"type": "tool_call", "name": "refund", "start_sec": i + .1, "end_sec": i + .5,
            "arguments": {"order": order}, "result": {"paid": paid}}
    span.update(extra)
    return span


def _judge(tmp_path, capsys, spans, rule=RULE):
    (tmp_path / "a.json").write_text(json.dumps({"version": 1, "assertions": [rule]}))
    recs = [{"_meta": True, "schema": "hotato.voice_trace.v1"}] + spans
    (tmp_path / "t.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    rc = cli.main(["judge", "assert", "--assertions", str(tmp_path / "a.json"),
                   "--trace", str(tmp_path / "t.jsonl"), "--format", "json"])
    captured = capsys.readouterr()
    item = json.loads(captured.out)["results"][0] if rc in (0, 1) else None
    return rc, item, captured.out + captured.err  # a usage error prints as JSON


# --- the receipt is bound to its own call (args_subset on tool_result) -------

@pytest.mark.parametrize("spans", [
    [_span("A", True, 0), _span("B", False, 1)],      # A refunded, B failed
    [_span("A", True, 0)],                            # B never refunded
    [_span("B", 1, 0)],                               # 1 is not true
    [_span("B", 1.0, 0)],                             # 1.0 is not true
    [_span("B", "true", 0)],                          # "true" is not true
])
def test_receipt_of_another_order_does_not_pass(tmp_path, capsys, spans):
    rc, item, _ = _judge(tmp_path, capsys, spans)
    assert rc == 1 and item["status"] == "FAIL"


@pytest.mark.parametrize("value", [1, 1.0, "true"])
def test_args_subset_uses_strict_json_equality(tmp_path, capsys, value):
    rule = dict(RULE, args_subset={"order": "B", "gift": True})
    span = _span("B", True, 0)
    span["arguments"]["gift"] = value
    rc, item, _ = _judge(tmp_path, capsys, [span], rule)
    assert rc == 1 and item["status"] == "FAIL"


def test_receipt_of_the_named_order_passes_and_cites_only_it(tmp_path, capsys):
    rc, item, _ = _judge(tmp_path, capsys, [_span("A", False, 0), _span("B", True, 1)])
    assert rc == 0 and item["status"] == "PASS" and item["span_ids"] == ["s_1"]


def test_honest_number_forms_and_extra_fields_pass(tmp_path, capsys):
    rule = dict(RULE, args_subset={"order": "B", "amount": 40})
    span = _span("B", True, 0)
    span["arguments"].update(amount=40.0, reason="damaged")
    span["result"]["id"] = "rf_1"
    rc, item, _ = _judge(tmp_path, capsys, [span], rule)
    assert rc == 0 and item["status"] == "PASS"


def test_args_subset_must_be_a_mapping(tmp_path, capsys):
    rc, _, err = _judge(tmp_path, capsys, [_span("B", True, 0)], dict(RULE, args_subset="B"))
    assert rc == 2 and "args_subset" in err


def test_argument_mismatch_reason_names_the_arguments(tmp_path, capsys):
    rc, item, _ = _judge(tmp_path, capsys, [_span("A", True, 0)])
    assert rc == 1 and "arguments" in item["reason"] and "'order'" in item["reason"]


# --- F1: a call that recorded an error is never a receipt --------------------

@pytest.mark.parametrize("extra", [
    {"status": "error"},
    {"status": "ERROR"},
    {"status": "ok", "attributes": {"status": "error"}},
    {"error": "card declined"},
    {"ok": False},
    {"attributes": {"status": "error"}},
    {"attributes": {"error": "card declined"}},
    {"attributes": {"ok": False}},
])
@pytest.mark.parametrize("rule", [RULE, PLAIN,
                                  {"kind": "tool_result", "id": "refunded", "name": "refund"}])
def test_errored_call_never_satisfies_tool_result(tmp_path, capsys, extra, rule):
    rc, item, _ = _judge(tmp_path, capsys, [_span("B", True, 0, **extra)], rule)
    assert rc == 1 and item["status"] == "FAIL"
    assert "error" in item["reason"]


def test_retry_after_an_errored_call_passes_on_the_retry(tmp_path, capsys):
    spans = [_span("B", True, 0, status="error"), _span("B", True, 1)]
    rc, item, _ = _judge(tmp_path, capsys, spans)
    assert rc == 0 and item["status"] == "PASS" and item["span_ids"] == ["s_1"]


# --- F2: a key the kind does not read is refused (exit 2) --------------------

@pytest.mark.parametrize("rule, key", [
    (dict(PLAIN, args={"order": "B"}), "args"),
    (dict(PLAIN, arguments_subset={"order": "B"}), "arguments_subset"),
    (dict(PLAIN, absent=True), "absent"),
    (dict(RULE, result={"paid": True}), "result"),
    ({"kind": "tool_call", "id": "c", "name": "refund", "args": {"order": "B"}}, "args"),
    ({"kind": "phrase", "id": "p", "regex": "hello", "absnet": True}, "absnet"),
    ({"kind": "handoff", "id": "h", "too": "human"}, "too"),
])
def test_unknown_assertion_key_is_refused(tmp_path, capsys, rule, key):
    rc, _, err = _judge(tmp_path, capsys, [_span("A", True, 0)], rule)
    assert rc == 2
    assert "unknown field" in err and repr(key) in err


def test_unknown_key_message_suggests_the_known_key():
    doc = {"version": 1, "assertions": [dict(PLAIN, arguments_subset={"order": "B"})]}
    with pytest.raises(ValueError, match="args_subset"):
        A.validate_assertions_doc(doc)


def test_known_shared_keys_are_accepted():
    doc = {"version": 1, "assertions": [
        {"kind": "phrase", "id": "p", "regex": "hi", "dimension": "conversation"},
        dict(RULE, id="r", when="p", dimension="outcome"),
    ]}
    A.validate_assertions_doc(doc)


@pytest.mark.parametrize("rule, key", [
    ({"kind": "outcome", "id": "o",
      "all_of": [{"tool_called": "refund", "args_subset": {"order": "B"}}]}, "args_subset"),
    ({"kind": "sequence", "id": "s",
      "steps": [{"tool": "refund", "args_subset": {"order": "B"}}]}, "args_subset"),
    ({"kind": "tool_call", "id": "c", "name": "refund", "count": {"min": 0, "mx": 1}}, "mx"),
    ({"kind": "count", "id": "n", "tool": "refund", "count": {"min": 0, "mx": 1}}, "mx"),
    ({"kind": "tool_call", "id": "nb",
      "never_before": {"tool": "refund", "until": "verify", "args": {}}}, "args"),
])
def test_unknown_key_inside_an_assertion_is_refused(tmp_path, capsys, rule, key):
    rc, _, err = _judge(tmp_path, capsys, [_span("A", True, 0)], rule)
    assert rc == 2
    assert "unknown field" in err and repr(key) in err and repr(rule["id"]) in err


def _rule_texts():
    """``(where, text)`` of every JSON or YAML file in the repository, every
    fenced block in its Markdown, and the starter test the CLI writes."""
    skip = {"__pycache__", "node_modules", ".git", ".venv", "venv", "build", "dist"}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for fn in filenames:
            path = Path(dirpath) / fn
            if path.suffix not in (".json", ".yaml", ".yml", ".md"):
                continue
            rel = path.relative_to(ROOT).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if "assertions" not in text:
                continue
            if path.suffix == ".md":
                for i, block in enumerate(re.findall(r"```\w*\n(.*?)```", text, re.S)):
                    yield f"{rel} block {i}", block
            else:
                yield rel, text
    yield "hotato scenario init", build_scenario_starter()


def _shipped_rule_lists():
    """Every assertion list in those files."""
    lists = []
    for where, text in _rule_texts():
        try:
            doc = A.parse_assertions_yaml(text)
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue
        block = doc.get("assertions")
        if isinstance(block, dict):  # a conversation test's two lanes
            block = block.get("deterministic")
        if isinstance(block, list) and block and all(
                isinstance(x, dict) and "id" in x and "kind" in x for x in block):
            lists.append((where, block))
    return lists


def test_every_shipped_rule_file_still_validates():
    lists = _shipped_rule_lists()
    names = [where for where, _ in lists]
    assert len(lists) >= 40
    assert sum("assertions/packs/" in n for n in names) >= 10
    assert any(n.endswith(".yaml") for n in names) and names[-1] == "hotato scenario init"
    broken = []
    for rel, block in lists:
        try:
            A.validate_assertions_doc({"version": 1, "assertions": block})
        except ValueError as exc:
            if "unknown field" in str(exc):
                broken.append(f"{rel}: {exc}")
    assert broken == []


# --- F4: missing evidence is INCONCLUSIVE, not FAIL --------------------------

def test_matching_span_without_arguments_is_inconclusive(tmp_path, capsys):
    span = _span("B", True, 0)
    del span["arguments"]
    rc, item, _ = _judge(tmp_path, capsys, [span])
    assert rc == 0 and item["status"] == "INCONCLUSIVE"


def test_matching_span_without_result_is_inconclusive(tmp_path, capsys):
    span = _span("B", True, 0)
    del span["result"]
    rc, item, _ = _judge(tmp_path, capsys, [_span("A", True, 0), span])
    assert rc == 0 and item["status"] == "INCONCLUSIVE"


def test_missing_evidence_gates_under_the_fail_policy(tmp_path, capsys):
    span = _span("B", True, 0)
    del span["result"]
    (tmp_path / "a.json").write_text(json.dumps(
        {"version": 1, "inconclusive_policy": "fail", "assertions": [RULE]}))
    recs = [{"_meta": True, "schema": "hotato.voice_trace.v1"}, span]
    (tmp_path / "t.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    rc = cli.main(["judge", "assert", "--assertions", str(tmp_path / "a.json"),
                   "--trace", str(tmp_path / "t.jsonl"), "--format", "json"])
    capsys.readouterr()
    assert rc == 1


def test_present_but_wrong_evidence_still_fails(tmp_path, capsys):
    rc, item, _ = _judge(tmp_path, capsys, [_span("B", False, 0)])
    assert rc == 1 and item["status"] == "FAIL"


# --- F5: tool_call reads the arguments by the same rule ----------------------

CALLED = {"kind": "tool_call", "id": "called", "name": "refund", "args_subset": {"order": "B"}}


def _b_and_a():
    return _span("B", True, 0, attributes={"arguments": {"order": "A"}})


def _no_args():
    span = _span("B", True, 0)
    del span["arguments"]
    return span


@pytest.mark.parametrize("extra, spans, want", [
    ({}, [_b_and_a()], "INCONCLUSIVE"),                # two copies that contradict each other
    ({}, [_no_args()], "INCONCLUSIVE"),
    ({}, [_no_args(), _span("B", True, 1)], "PASS"),
    ({}, [_span("A", True, 0)], "FAIL"),
    # "never called with order B": a call nobody can read must not pass it
    ({"count": 0}, [_b_and_a()], "INCONCLUSIVE"),
    ({"count": 0}, [_no_args()], "INCONCLUSIVE"),
    ({"count": 0}, [_span("B", True, 0), _no_args()], "FAIL"),
    ({"count": 0}, [_span("A", True, 0)], "PASS"),
    ({"count": {"min": 1}}, [_span("B", True, 0), _no_args()], "PASS"),
    ({"count": {"max": 1}}, [_span("B", True, 0), _no_args()], "INCONCLUSIVE"),
])
def test_tool_call_with_unclear_arguments(tmp_path, capsys, extra, spans, want):
    rc, item, _ = _judge(tmp_path, capsys, spans, dict(CALLED, **extra))
    assert item["status"] == want and rc == (1 if want == "FAIL" else 0)
    assert want == "PASS" or item["reason"]


def test_tool_call_without_args_subset_needs_no_arguments(tmp_path, capsys):
    rule = {"kind": "tool_call", "id": "called", "name": "refund", "count": 1}
    rc, item, _ = _judge(tmp_path, capsys, [_no_args()], rule)
    assert rc == 0 and item["status"] == "PASS"


# --- F6: only the fields the rule reads are compared; None is absent --------

def test_plain_rule_ignores_arguments_copies(tmp_path, capsys):
    span = _span("B", True, 0, attributes={"arguments": {"order": "B"}})
    span["arguments"] = {}
    rc, item, _ = _judge(tmp_path, capsys, [span], PLAIN)
    assert rc == 0 and item["status"] == "PASS"


def test_attributes_result_copy_with_an_extra_field_passes(tmp_path, capsys):
    span = _span("B", True, 0, attributes={"result": {"paid": True, "trace_id": "t1"}})
    rc, item, _ = _judge(tmp_path, capsys, [span], PLAIN)
    assert rc == 0 and item["status"] == "PASS"


def test_null_top_level_arguments_read_as_absent(tmp_path, capsys):
    span = _span("B", True, 0, attributes={"arguments": {"order": "B"}})
    span["arguments"] = None
    rc, item, _ = _judge(tmp_path, capsys, [span])
    assert rc == 0 and item["status"] == "PASS"


def test_copies_that_disagree_on_a_read_field_do_not_pass(tmp_path, capsys):
    span = _span("B", True, 0, attributes={"result": {"paid": False}})
    rc, item, _ = _judge(tmp_path, capsys, [span], PLAIN)
    assert item["status"] == "INCONCLUSIVE"


def test_contradictory_arguments_do_not_pass_and_fail_a_build_that_asks_for_it(tmp_path, capsys):
    rc, item, _ = _judge(tmp_path, capsys, [_b_and_a()])
    assert rc == 0 and item["status"] == "INCONCLUSIVE"
    doc = {"version": 1, "inconclusive_policy": "fail", "assertions": [RULE]}
    (tmp_path / "a.json").write_text(json.dumps(doc))
    assert cli.main(["judge", "assert", "--assertions", str(tmp_path / "a.json"),
                     "--trace", str(tmp_path / "t.jsonl"), "--format", "json"]) == 1


# --- F7: JSON-string arguments are decoded once; nothing crashes -------------

def test_json_string_arguments_are_matched_once_decoded(tmp_path, capsys):
    span = _span("B", True, 0)
    span["arguments"] = json.dumps({"order": "B"})
    rc, item, _ = _judge(tmp_path, capsys, [span])
    assert rc == 0 and item["status"] == "PASS"


def test_json_string_arguments_of_another_order_fail(tmp_path, capsys):
    a = _span("A", True, 0)
    a["arguments"] = json.dumps({"order": "A"})
    b = _span("B", False, 1)
    b["arguments"] = json.dumps({"order": "B"})
    rc, item, _ = _judge(tmp_path, capsys, [a, b])
    assert rc == 1 and item["status"] == "FAIL"


def test_json_string_result_is_matched_once_decoded(tmp_path, capsys):
    span = _span("B", True, 0)
    span["result"] = json.dumps({"paid": True})
    rc, item, _ = _judge(tmp_path, capsys, [span])
    assert rc == 0 and item["status"] == "PASS"


@pytest.mark.parametrize("args", ['{"order": "B"}', "order=B", "[1, 2]", "", 7, ["B"]])
@pytest.mark.parametrize("rule", [
    RULE,
    {"kind": "tool_call", "id": "called", "name": "refund", "args_subset": {"order": "B"}},
])
def test_odd_arguments_never_crash(tmp_path, capsys, args, rule):
    span = _span("B", True, 0)
    span["arguments"] = args
    rc, item, _ = _judge(tmp_path, capsys, [span], rule)
    assert rc in (0, 1)
    want = "PASS" if args == '{"order": "B"}' else "INCONCLUSIVE"
    assert item["status"] == want


def test_tool_call_matches_json_string_arguments(tmp_path, capsys):
    rule = {"kind": "tool_call", "id": "called", "name": "refund", "args_subset": {"order": "B"}}
    span = _span("B", True, 0)
    span["arguments"] = json.dumps({"order": "B"})
    rc, item, _ = _judge(tmp_path, capsys, [span], rule)
    assert rc == 0 and item["status"] == "PASS"

"""Join the JSON documents emitted by hotato import, entirely in memory.

A suite is an index, a scenario supplies words, and a test supplies checks.
No reference is ever opened, even if it looks like a path or a URL.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from .. import conversation_test as ct
from .. import scenario
from ..importers._emit import caller_lines
from . import simcases as sc

KINDS = (ct.SUITE_KIND, ct.KIND, scenario.KIND)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}")
_REF = re.compile(r"tests/([A-Za-z0-9][A-Za-z0-9_-]{0,199})\.test\.json")
_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NEVER = re.compile(r"The agent never does this: (.+)\. Pass when it does not; fail when it does\.", re.S)
_MISSING = re.compile(r"\[Write caller line (\d+)\]")
_CHECK = "[Add an expected outcome]"


def unique_fields(pairs):
    """Reject duplicate JSON keys before a later rule list replaces an earlier one."""
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise sc.FormError(f"Duplicate JSON field: {key[:100]}.")
        doc[key] = value
    return doc


def draft_reason(spec):
    """These visible blanks survive both a database snapshot and YAML export."""
    missing = _MISSING.search(spec.get("goal", ""))
    if missing:
        return f"Write caller line {missing[1]} before running this scenario."
    if any(_CHECK in line for line in spec.get("success_criteria", [])):
        return "Add an expected outcome or another check before running this scenario."
    for key, value in (spec.get("variables") or {}).items():
        if value == f"<{key}>":
            return f"Give {key} a value before running this scenario."
    return ""


def _one_line(value, field):
    if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1:
        raise sc.FormError(f"Use one non-empty line for {field}.")
    return value.strip()


def _fields(item, allowed, label):
    if not isinstance(item, dict):
        raise sc.FormError(f"Use an object for {label}.")
    extra = set(item) - set(allowed.split())
    if extra:
        names = ", ".join(sorted(map(str, extra)))[:180]
        raise sc.FormError(f"The editor cannot keep these {label} fields: {names}.")


def _test(doc):
    _fields(doc, "kind version id agent scenario caller assertions repetitions success", "test")
    ct.validate_conversation_test_doc(doc)
    key = doc["id"]
    if doc.get("scenario") != f"../scenarios/{key}.scenario.json":
        raise sc.FormError(f"Use the scenario reference for {key} from hotato import.")
    if "success" in doc and doc["success"] != {
            "required": ["all_deterministic_assertions_pass", "no_rubric_failure"]}:
        raise sc.FormError("This test uses a different success rule. Keep it in the CLI.")
    caller = doc.get("caller")
    _fields(caller, "persona goal facts", "caller")
    if not isinstance(caller.get("goal"), str) or not isinstance(caller.get("persona"), str):
        raise sc.FormError(f"Include the caller goal and persona for {key}.")
    facts = caller.get("facts", {})
    if not isinstance(facts, dict) or any(not isinstance(k, str) or not k.strip()
            or "=" in k or len(k.splitlines()) != 1 or not isinstance(v, str)
            or len(v.splitlines()) > 1 for k, v in facts.items()):
        raise sc.FormError("Use one name and text value per caller fact.")
    checks = doc["assertions"]
    _fields(checks, "deterministic rubric", "check")
    tools, expected, forbidden = [], [], []
    for item in checks["deterministic"]:
        if item["kind"] != "tool_call":
            raise sc.FormError(f"Cannot import {item['kind']!r}. Use a tool_call check.")
        _fields(item, "id kind name dimension args_subset", "tool check")
        name = _one_line(item.get("name"), "the tool name")
        args = item.get("args_subset", {})
        if not isinstance(args, dict) or " " in name:
            raise sc.FormError("Use a tool name without spaces and a JSON object for arguments.")
        tools.append({"name": name, "arguments": args})
    for item in checks.get("rubric", []):
        _fields(item, "id kind criterion dimension evidence", "rubric")
        if item["kind"] != "judge_rubric" or item.get("evidence", ["transcript"]) != ["transcript"]:
            raise sc.FormError("The editor takes transcript rubrics from hotato import only.")
        line = _one_line(item.get("criterion"), "a rubric")
        never = _NEVER.fullmatch(line) if item["id"].startswith("never-") else None
        if never:
            forbidden.append(never[1])
        else:
            expected.append(line)
    if not (expected or forbidden or tools):
        raise sc.FormError(f"Add at least one check to {key}.")
    return dict(persona=caller["persona"], variables=dict(facts), expected_tool_calls=tools,
                success_criteria=expected, forbidden=forbidden, repeat=doc.get("repetitions", 1))


def _script(doc, case, paired):
    _fields(doc, "kind version id seed goal facts caller variables variation_matrix agent_mock",
            "scenario")
    caller = doc.get("caller")
    _fields(caller, "script behavior", "scripted caller")
    script = caller.get("script")
    if not isinstance(script, list) or not script or len(script) > sc.MAX_SCRIPT_LINES:
        raise sc.FormError(f"Use 1 to {sc.MAX_SCRIPT_LINES} caller lines.")
    if caller.get("behavior", {}) not in ({}, {"backchannels": {"probability": 0.0}}):
        raise sc.FormError("This caller uses extra behaviour settings. Run it with hotato simulate.")
    if doc.get("facts") or doc.get("seed", 0) != 0:
        raise sc.FormError("Use the original hotato import script without added facts or a new seed.")
    lines = []
    for i, item in enumerate(script, 1):
        _fields(item, "say", "turn")
        say = item.get("say")
        lines.append(f"[Write caller line {i}]" if say == "" else _one_line(say, "caller words"))
    # Only replace the editor blanks for validation. Neither a description
    # nor a mock response may be spoken as the caller.
    checked = dict(doc, caller=dict(caller, script=[{"say": s} for s in lines]))
    scenario.validate_scenario_doc(checked)
    matrix = doc.get("variation_matrix", {})
    _fields(matrix, "repetitions", "variation")
    repeats = matrix.get("repetitions", 1)
    if paired and case["repeat"] != repeats:
        raise sc.FormError(f"Match the test and scenario repetitions for {doc['id']}.")
    case["repeat"] = repeats
    for name, values in doc.get("variables", {}).items():
        if len(values) != 1:
            raise sc.FormError(f"The editor takes one value for {name}. Split this scenario first.")
        value = str(values[0])
        if name in case["variables"] and case["variables"][name] != value:
            raise sc.FormError(f"Match the two values for {name} before importing.")
        if len(value.splitlines()) > 1:
            raise sc.FormError(f"Keep the value of {name} on one line.")
        case["variables"][name] = value
    return [_VAR.sub(r"{{\1}}", line) for line in lines]


def _join(key, test, script):
    if test is None:
        # No assertion is implied by a simulated tool response.
        case = dict(persona="Scripted caller", repeat=1, success_criteria=[_CHECK], variables={})
    else:
        case = _test(test)
    if script is not None:
        lines = _script(script, case, test is not None)
    else:
        # A test can carry an explicit opening line or ordered script. Never
        # turn instructions about the caller into the caller's utterance.
        lines, spoken = caller_lines(test["caller"]["goal"])
        if not spoken:
            lines = ["[Write caller line 1]"]
    if any(_MISSING.search(line) for line in lines):
        description = (test["caller"]["goal"] if test is not None
                       else (script.get("goal") or {}).get("target"))
        if description:
            case["persona"] += "\nCaller instructions: " + description.strip()
    # A missing substitution must be filled before a call can run, even
    # when only the test was supplied and no scenario values are available.
    for field in [case["persona"], *lines]:
        for name in re.findall(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}", field):
            case["variables"].setdefault(name, f"<{name}>")
    if not 1 <= case["repeat"] <= sc.MAX_COUNT:
        raise sc.FormError(f"Set repetitions between 1 and {sc.MAX_COUNT} for {key}.")
    if len(lines) > sc.MAX_SCRIPT_LINES:
        raise sc.FormError(f"Use at most {sc.MAX_SCRIPT_LINES} caller lines.")
    case.update(name=key, goal="\n".join(lines), max_turns=max(12, len(lines)))
    spec = sc.spec_from_case(case, key)
    spec.update(kind="scenario", persona_ref=None)
    if not draft_reason(spec):
        sc.scenario_doc(spec)
    return spec


def join_documents(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return every row or raise before the form writes anything."""
    tests, scripts, order = {}, {}, []
    suite = None
    for doc in docs:
        if not isinstance(doc, dict) or doc.get("kind") not in KINDS:
            raise sc.FormError("Import saved cases and hotato import files separately.")
        if type(doc.get("version")) is not int or doc["version"] != 1:
            raise sc.FormError("Use version 1 of the hotato import files.")
        if doc["kind"] == ct.SUITE_KIND:
            if suite is not None:
                raise sc.FormError("Choose a single suite.")
            _fields(doc, "kind version suite_id name tests", "suite")
            suite = ct.validate_suite(doc)
            continue
        key = doc.get("id")
        if not isinstance(key, str) or not _ID.fullmatch(key):
            raise sc.FormError("Use the original test or scenario id from hotato import.")
        target = tests if doc["kind"] == ct.KIND else scripts
        if key in target:
            raise sc.FormError(f"Duplicate {doc['kind']} id: {key}.")
        target[key] = doc
        if key not in order:
            order.append(key)
    if suite is not None:
        order = []
        for ref in suite["tests"]:
            match = _REF.fullmatch(ref)
            if not match:
                raise sc.FormError("Use suite references in the form tests/name.test.json.")
            key = match[1]
            if key in order:
                raise sc.FormError(f"Duplicate suite reference: {ref}.")
            order.append(key)
            if key not in tests:
                raise sc.FormError(f"Also select {key}.test.json and the matching scenario files.")
            if key not in scripts:
                raise sc.FormError(f"Also select {key}.scenario.json from the scenarios folder.")
        if (set(tests) | set(scripts)) - set(order):
            raise sc.FormError("Some files do not belong to this suite. Import them separately.")
    if not 1 <= len(order) <= sc.MAX_IMPORT:
        raise sc.FormError(f"An import holds 1 to {sc.MAX_IMPORT} scenarios.")
    return [_join(key, tests.get(key), scripts.get(key)) for key in order]

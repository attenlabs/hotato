"""Coval to hotato.

Source formats:

* the test-set CSV/XLSX Coval imports
  (https://docs.coval.ai/concepts/test-sets/create): header row,
  case-insensitive; ``input`` (required), ``expected_behaviors`` (a JSON array,
  a comma-separated string, or one string), ``type`` (SCENARIO or TRANSCRIPT),
  ``metadata`` (a JSON object), ``agent_ids``, ``knowledge_base_entries``; any
  other column is a test-case attribute;
* the REST API JSON (https://docs.coval.ai/api-reference/v1/introduction,
  ``https://api.coval.dev/v1``, header ``X-API-Key``): ``GET /test-sets``,
  ``GET /test-cases`` (``{test_cases: [...], next_page_token}``, paged with
  ``page_size`` / ``page_token``) and ``GET /metrics``. A JSON file holding a
  test case, a list of them or a list response is read the same way.

Mapping: each test case becomes one hotato case: ``input`` / ``input_str`` is
the caller's goal, a TRANSCRIPT case's caller turns and a SCRIPT case's
``script_turns`` are the caller's lines, each expected behaviour a success
criterion, metadata and extra columns become case variables. Coval's personas live in its persona
library, not in the test set, so the persona is generic (noted per case).
LLM-judged metrics become judge rubrics; transcript-regex metrics become
``assert.v1`` phrase checks.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple
from urllib.parse import urlencode

from ._common import (
    Fields,
    ImportInputError,
    Result,
    as_lines,
    as_text,
    iter_files,
    judge_rubric,
    list_items,
    load_structured,
    phrase_assertion,
    read_csv_rows,
    read_xlsx_rows,
    slug,
    unique_id,
)

TITLE = "Coval"
BASE_URL = "https://api.coval.dev"
ENV_KEYS = ("COVAL_API_KEY",)
FILE_HINT = "a test-set .csv or .xlsx, or API JSON"

_JUDGE_TYPES = {
    "METRIC_LLM_BINARY", "METRIC_AGENT_JUDGE", "METRIC_AGENT_JUDGE_CATEGORICAL",
    "METRIC_CATEGORICAL", "METRIC_AGENT_JUDGE_NUMERICAL", "METRIC_NUMERICAL_LLM_JUDGE",
    "METRIC_MATCH_EXPECTED_OUTPUT",
}
_BOOKKEEPING = ("id", "test_set_id", "created_at", "created_by", "updated_at", "updated_by",
                "create_time", "update_time", "slug")


def read_file(path: str) -> Dict[str, Any]:
    rows: List[Tuple[str, Dict[str, Any]]] = []
    api: List[Any] = []
    for p in iter_files(path, (".csv", ".xlsx", ".json")):
        low = p.lower()
        if low.endswith(".csv"):
            rows += [(p, r) for r in read_csv_rows(p)]
        elif low.endswith(".xlsx"):
            rows += [(p, r) for r in read_xlsx_rows(p)]
        else:
            api.append(load_structured(p))
    return {"rows": rows, "api": api}


def _headers(key: str) -> Dict[str, str]:
    return {"X-API-Key": key, "Accept": "application/json"}


def _paged(http, url: str, key: str, list_key: str, extra=None) -> List[Any]:
    out: List[Any] = []
    token = None
    for _ in range(500):
        params = {"page_size": "100"}
        params.update(extra or {})
        if token:
            params["page_token"] = token
        data = http.get_json(f"{url}?{urlencode(params)}", _headers(key))
        out.extend(list_items(data, (list_key, "results", "data")))
        token = data.get("next_page_token") if isinstance(data, dict) else None
        if not token:
            break
    return out


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> Dict[str, Any]:
    cases = _paged(http, f"{base_url}/v1/test-cases", key, "test_cases")
    if ids:
        wanted = set(ids)
        cases = [c for c in cases if isinstance(c, dict)
                 and (as_text(c.get("test_set_id")) in wanted or as_text(c.get("id")) in wanted)]
    metrics = _paged(http, f"{base_url}/v1/metrics", key, "metrics",
                     {"include_builtin": "false"})
    return {"rows": [], "api": [{"test_cases": cases}, {"metrics": metrics}]}


_SPOKEN = re.compile(r"(user|caller|customer|agent|assistant)\s*:\s*(.+)", re.IGNORECASE)


def _labelled_turns(text: str) -> List[str]:
    """The caller's turns when every line of an input is labelled with who says it
    (``User: ...``): those are words, whatever the case's type says. Else empty."""
    turns = [_SPOKEN.fullmatch(ln.strip()) for ln in text.splitlines() if ln.strip()]
    if not all(turns):
        return []
    return [m.group(2) for m in turns if m and m.group(1).lower() not in ("agent", "assistant")]


def _json_or_text(value: Any) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in ("[", "{"):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return value
    return value


def _behaviors(value: Any) -> List[str]:
    v = _json_or_text(value)
    if isinstance(v, list):
        return as_lines(v)
    s = as_text(v)
    if not s:
        return []
    if "\n" in s:
        return as_lines(s)
    return [p.strip() for p in s.split(",") if p.strip()]


def _attrs(value: Any) -> Dict[str, str]:
    v = _json_or_text(value)
    if isinstance(v, dict):
        return {str(k): as_text(x) for k, x in v.items() if x not in (None, "")}
    return {}


#: The input types that say what hotato does anyway: a described or scripted caller.
_PLAIN_TYPES = ("SCENARIO", "SCRIPT")
_TYPE_WHY = "hotato reads the input as a described caller, or as script turns when it has them"


def _row_case(src: str, idx: int, row: Dict[str, Any], result: Result) -> None:
    lower = {k.lower(): k for k in row}
    norm = {k.lower(): v for k, v in row.items()}
    f = Fields(norm, f"rows[{idx + 2}]")
    notes = ["Coval personas live in its persona library, not the test set; edit the persona"]
    goal = as_text(f.get("input", to="case.goal"))
    if not goal:
        result.unmapped_top.append({"field": f.path, "value": row,
                                    "reason": "row has no input (Coval skips it too)"})
        return
    script = _labelled_turns(goal)
    if script:
        f.mapped.append({"field": f"{f.path}.input", "to": "case.script"})
    ttype = as_text(f.get("type")).upper()
    if ttype == "TRANSCRIPT":
        goal = ("Replay the caller's side of this conversation, turn by turn:\n" + goal)
        f.mapped.append({"field": f"{f.path}.type", "to": "case.goal (transcript replay)"})
    elif ttype and ttype not in _PLAIN_TYPES:
        f.note_unmapped("type", ttype, _TYPE_WHY)
    criteria = _behaviors(f.get("expected_behaviors", to="case.success_criteria"))
    variables = _attrs(f.get("metadata", to="case.variables"))
    for col in list(norm):
        if col in ("input", "type", "expected_behaviors", "metadata"):
            continue
        if col in ("agent_ids",):
            f.skip(col)
            continue
        if col == "knowledge_base_entries":
            if as_text(norm[col]):
                f.note_unmapped(col, norm[col], "knowledge-base attachment; give the "
                                "documents to `hotato judge run --knowledge`")
            continue
        if col == "__extra_columns__":
            f.note_unmapped(col, norm[col], "cells beyond the header row")
            continue
        if as_text(norm[col]):
            variables.setdefault(lower[col], as_text(norm[col]))
            f.get(col, to="case.variables")
    name = variables.get("name") or (goal.splitlines()[-1][:60])
    result.add_case(source_id=f"{src}:{idx + 2}", name=name, persona="", goal=goal,
                    success_criteria=criteria, script=script, variables=variables, fields=f,
                    notes=notes)


def _api_case(i: int, c: Dict[str, Any], result: Result) -> None:
    f = Fields(c, f"test_cases[{as_text(c.get('id')) or i}]")
    f.skip(*_BOOKKEEPING)
    notes = ["Coval personas live in its persona library, not the test case; edit the persona"]
    goal = as_text(f.first(("input_str", "input"), to="case.goal"))
    itype = as_text(f.first(("input_type", "type"))).upper()
    if itype == "TRANSCRIPT":
        goal = "Replay the caller's side of this conversation, turn by turn:\n" + goal
        f.mapped.append({"field": f"{f.path}.input_type", "to": "case.goal (transcript replay)"})
    elif itype and itype not in _PLAIN_TYPES:
        f.note_unmapped("input_type", itype, _TYPE_WHY)
    script = _script_turns(c, f) or _labelled_turns(as_text(c.get("input_str") or c.get("input")))
    criteria = _behaviors(f.get("expected_behaviors", to="case.success_criteria"))
    exp_out = as_text(f.get("expected_output_str", to="case.success_criteria"))
    if exp_out:
        criteria.append(f"The agent's answer matches: {exp_out}")
    variables = _attrs(f.first(("simulation_metadata_input", "metadata"), to="case.variables"))
    variables.pop("script_turns", None)
    name = as_text(f.get("name", to="case.name")) or as_text(c.get("description"))[:60] \
        or goal[:60]
    desc = f.get("description")
    if desc and as_text(desc) != name:
        f.note_unmapped("description", desc, "a note for people; kept in the report")
    for k, why in (("expected_output_json", "structured expected output: check it with an "
                    "assert.v1 tool_result or state assertion"),
                   ("metric_input", "per-case metric inputs have no case field"),
                   ("user_notes", "a note for people")):
        if f.has(k) and c.get(k) not in (None, "", [], {}):
            f.note_unmapped(k, c[k], why)
    result.add_case(source_id=as_text(c.get("id")) or str(i), name=name, persona="",
                    goal=goal, success_criteria=criteria, script=script, variables=variables,
                    fields=f, notes=notes)


def _script_turns(c: Dict[str, Any], f: Fields) -> List[str]:
    """The spoken turns of a SCRIPT case (the Test Cases API spec): top-level
    ``script_turns``, or the older ``simulation_metadata_input.script_turns``.
    A turn is a string or ``{"type": "text", "text": ...}``; keypad and skip
    turns have no spoken words and are reported."""
    turns = f.get("script_turns")
    if not turns:
        meta = _json_or_text(c.get("simulation_metadata_input"))
        turns = meta.get("script_turns") if isinstance(meta, dict) else None
    says: List[str] = []
    for i, t in enumerate(turns if isinstance(turns, list) else []):
        text = as_text(t.get("text")) if isinstance(t, dict) else as_text(t)
        if text:
            says.append(text)
        else:
            f.unmapped.append({"field": f"{f.path}.script_turns[{i}]", "value": t,
                               "reason": "a turn with no spoken words (keypad or silence); "
                                         "keypad presses go in a persona (docs/SIMULATE.md)"})
    if says:
        f.mapped.append({"field": f"{f.path}.script_turns", "to": "case.script"})
    return says


def _metric(i: int, m: Dict[str, Any], result: Result, r_taken: set, a_taken: set) -> None:
    name = as_text(m.get("metric_name")) or as_text(m.get("name")) or f"metric-{i + 1}"
    f = Fields(m, f"metrics[{name}]")
    f.skip(*_BOOKKEEPING)
    mtype = as_text(f.get("metric_type")).upper()
    f.get("name")
    f.get("metric_name")
    if mtype == "METRIC_TRANSCRIPT_REGEX" and as_text(m.get("regex_pattern")):
        pattern = as_text(f.get("regex_pattern", to="assertions[].regex"))
        role = as_text(f.get("role", to="assertions[].role")).lower()
        try:
            import re
            re.compile(pattern)
        except re.error as exc:
            result.unmapped_top.append({"field": f.path, "value": m,
                                        "reason": f"regex does not compile in Python ({exc})"})
            return
        aid = unique_id(slug(name), a_taken)
        result.add_assertion(phrase_assertion(
            aid, regex=pattern, role="caller" if role == "persona" else "agent"))
        f.mapped.append({"field": f"{f.path}.metric_type", "to": "assertions[] (phrase)"})
        _, unm = f.finish()
        result.unmapped_top.extend(unm)
        return
    if mtype not in _JUDGE_TYPES or not as_text(m.get("prompt") or m.get("description")):
        result.unmapped_top.append({
            "field": f.path, "value": m,
            "reason": f"{mtype or 'untyped'} metric: no hotato rubric or assertion "
                      "equivalent (audio and timing metrics: hotato check measures timing "
                      "from the recording)"})
        return
    f.mapped.append({"field": f"{f.path}.metric_type", "to": "rubrics[] (judge_rubric)"})
    prompt = as_text(f.get("prompt", to="rubrics[].criterion"))
    desc = as_text(f.get("description", to="rubrics[].criterion"))
    criterion = prompt or desc
    if prompt and desc and desc not in prompt:
        criterion = f"{desc}: {prompt}"
    cats = f.get("categories", to="rubrics[].criterion")
    if cats:
        criterion += f" (categories: {as_text(cats)})"
    for k in ("min_value", "max_value", "threshold", "operator"):
        if f.has(k) and m.get(k) not in (None, ""):
            f.note_unmapped(k, m[k], "numeric pass bar: hotato rubrics are pass/fail; "
                            "state the bar in the criterion")
    if mtype not in ("METRIC_LLM_BINARY", "METRIC_AGENT_JUDGE", "METRIC_MATCH_EXPECTED_OUTPUT"):
        result.warnings.append(f"metric {name}: a {mtype} metric was written as a pass/fail "
                               "rubric; edit its criterion to state the pass bar")
    rid = unique_id(slug(name), r_taken)
    mapped, unmapped = f.finish()
    result.add_rubric(judge_rubric(rid, criterion), as_text(m.get("id")) or name,
                      mapped, unmapped)


def convert(raw: Dict[str, Any], result: Result) -> None:
    for i, (src, row) in enumerate(raw.get("rows", [])):
        _row_case(src, i, row, result)
    cases: List[Dict[str, Any]] = []
    metrics: List[Dict[str, Any]] = []
    for doc in raw.get("api", []):
        for d in doc if isinstance(doc, list) else [doc]:
            if not isinstance(d, dict):
                continue
            container = False
            if isinstance(d.get("test_cases"), list):
                cases += [c for c in d["test_cases"] if isinstance(c, dict)]
                container = True
            if isinstance(d.get("test_case"), dict):
                cases.append(d["test_case"])
                container = True
            if isinstance(d.get("metrics"), list):
                metrics += [m for m in d["metrics"] if isinstance(m, dict)]
                container = True
            if isinstance(d.get("test_sets"), list):
                for ts in d["test_sets"]:
                    result.ignored.append(f"test_sets[{as_text(ts.get('id'))}] "
                                          "(test-set metadata; its cases are imported)")
                container = True
            if container:
                continue
            if "metric_type" in d:
                metrics.append(d)
            elif "input_str" in d or "expected_behaviors" in d:
                cases.append(d)
            else:
                result.unmapped_top.append({"field": "json", "value": d,
                                            "reason": "not a Coval test case or metric"})
    # a JSON list of cases at the top level
    for i, c in enumerate(cases):
        _api_case(i, c, result)
    r_taken: set = set()
    a_taken: set = set()
    for i, m in enumerate(metrics):
        _metric(i, m, result, r_taken, a_taken)
    if not raw.get("rows") and not cases and not metrics:
        raise ImportInputError("no Coval test cases or metrics found")

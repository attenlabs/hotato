"""Cekura to hotato.

Cekura has no export command; ``cekura scenarios list --format json`` and the
API (https://docs.cekura.ai/cli-sdk/cli, https://docs.cekura.ai/openapi.json)
return the evaluators ("scenarios") as JSON. Fields read: ``name``,
``personality`` / ``personality_name``, ``scenario_type``, ``instructions``,
``expected_outcome_prompt``, ``first_message``, ``metrics`` /
``metric_names``, ``tags``, ``folder_path``, ``scenario_language``,
``dynamic_variable_values``. Metric objects (``eval_type``, ``type``,
``prompt``, ``custom_code``) and personality objects in the same input are
used too.

API: ``https://api.cekura.ai`` with header ``X-CEKURA-API-KEY``;
``GET /test_framework/v2/scenarios/`` (``{count, next, results}``, ``page``),
``GET /test_framework/v2/metrics/`` and ``GET /test_framework/v1/personalities/``.
``--id`` limits to an agent id.

Mapping: one case per scenario: the personality is the persona, the
instructions the goal (with the first message), the expected-outcome prompt
the success criterion. LLM-judged metrics become judge rubrics; Python
metrics are listed as not mapped with their code (port them to a hotato
custom metric, `hotato judge run --metrics`).
"""

from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import urlencode

from ._common import (
    Fields,
    ImportInputError,
    Result,
    as_lines,
    as_text,
    extend_persona,
    iter_files,
    judge_rubric,
    list_items,
    load_structured,
    persona_text,
    slug,
    unique_id,
)

TITLE = "Cekura"
BASE_URL = "https://api.cekura.ai"
ENV_KEYS = ("CEKURA_API_KEY",)
FILE_HINT = "scenario JSON from `cekura scenarios list --format json` or the API"
_BOOK = ("id", "project", "agent", "agent_name", "assistant_id", "created_at", "updated_at",
         "created_by", "last_updated_by", "inbound_phone_number_data", "test_profile",
         "slug", "display_order")


def read_file(path: str) -> List[Any]:
    return [load_structured(p) for p in iter_files(path, (".json",))]


def _pages(http, url: str, key: str, params: Dict[str, str]) -> List[Any]:
    headers = {"X-CEKURA-API-KEY": key, "Accept": "application/json"}
    out: List[Any] = []
    for page in range(1, 501):
        q = dict(params, page=str(page), page_size="100")
        data = http.get_json(f"{url}?{urlencode(q)}", headers)
        items = list_items(data)
        out.extend(items)
        if not isinstance(data, dict) or not data.get("next") or not items:
            break
    return out


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> List[Any]:
    docs: List[Any] = []
    for agent in ids or [None]:
        params = {"agent_id": agent} if agent else {}
        docs += [dict(s, _cekura_kind="scenario") for s in
                 _pages(http, f"{base_url}/test_framework/v2/scenarios/", key, params)
                 if isinstance(s, dict)]
        docs += [dict(m, _cekura_kind="metric") for m in
                 _pages(http, f"{base_url}/test_framework/v2/metrics/", key, params)
                 if isinstance(m, dict)]
    docs += [dict(p, _cekura_kind="personality") for p in
             _pages(http, f"{base_url}/test_framework/v1/personalities/", key, {})
             if isinstance(p, dict)]
    return docs


def _kind(d: Dict[str, Any]) -> str:
    if d.get("_cekura_kind"):
        return d["_cekura_kind"]
    if "eval_type" in d or "custom_code" in d or "evaluation_trigger" in d:
        return "metric"
    if any(k in d for k in ("instructions", "expected_outcome_prompt", "scenario_type",
                            "personality")):
        return "scenario"
    return "personality"


def _flatten(raw: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for doc in raw if isinstance(raw, list) else [raw]:
        if isinstance(doc, list):
            out.extend(_flatten(doc))
        elif isinstance(doc, dict):
            is_item = "name" in doc or "id" in doc
            for k in ("scenarios", "results", "metrics", "personalities"):
                if not is_item and isinstance(doc.get(k), list):
                    kind = {"scenarios": "scenario", "metrics": "metric",
                            "personalities": "personality"}.get(k)
                    out.extend(dict(x, _cekura_kind=kind) if kind else x
                               for x in doc[k] if isinstance(x, dict))
                    break
            else:
                out.append(doc)
    return out


def _personality_text(p: Dict[str, Any]) -> str:
    name = as_text(p.get("name"))
    desc = next((as_text(p[k]) for k in ("description", "prompt", "instructions", "personality")
                 if as_text(p.get(k))), "")
    traits = [(k.replace("_", " "), p.get(k)) for k in ("language", "accent", "gender", "voice")
              if p.get(k) not in (None, "")]
    return persona_text(name, desc, traits)


def _scenario(s: Dict[str, Any], personalities: Dict[str, Dict[str, Any]],
              metrics_by_id: Dict[str, str], result: Result) -> None:
    name = as_text(s.get("name")) or as_text(s.get("id")) or "scenario"
    f = Fields(s, f"scenario[{name}]")
    f.skip(*_BOOK, "_cekura_kind", "tags")
    f.get("name", to="case.name")
    notes: List[str] = []
    folder = as_text(f.get("folder_path", to="case.name (prefix)"))
    title = f"{folder.strip('/')}/{name}" if folder else name
    pid = as_text(f.get("personality", to="case.persona"))
    pname = as_text(f.get("personality_name", to="case.persona"))
    lang = as_text(f.get("scenario_language", to="case.persona"))
    p = personalities.get(pid)
    if p is not None:
        persona = _personality_text(p)
    else:
        persona = pname or (f"Cekura personality {pid}" if pid else "")
        if pid and not pname:
            notes.append(f"personality {pid} is not in the input; edit the persona")
    if lang:
        sep = " " if persona.endswith(".") else ". " if persona else ""
        persona = extend_persona(persona, f"{sep}language: {lang}.", [("language", lang)])
    stype = as_text(f.get("scenario_type")).lower()
    goal = as_text(f.get("instructions", to="case.goal"))
    first = as_text(f.get("first_message", to="case.script"))
    if first:
        goal = (goal + f"\nOpen the call with: \"{first}\"").strip()
    if stype == "conditional_actions" or s.get("conditional_actions"):
        f.note_unmapped("conditional_actions", s.get("conditional_actions"),
                        "conditional caller actions: hotato's caller follows the goal text; "
                        "for an exact branch script use a scenario.v1 file")
    criteria = as_lines(f.get("expected_outcome_prompt", to="case.success_criteria"))
    mids = f.get("metrics") or []
    mnames = f.get("metric_names") or []
    if mids or mnames:
        ids = [as_text(m) for m in mids] if isinstance(mids, list) else as_lines(mids)
        names = as_lines(mnames)
        known = [m for m in ids if m in metrics_by_id] if ids else [
            n for n in names if n in metrics_by_id.values()]
        missing = [m for m in (ids or names) if m not in known]
        if known:
            f.mapped.append({"field": f"{f.path}.metrics", "to": "rubrics.json (by name)"})
        if missing:
            f.unmapped.append({
                "field": f"{f.path}.metrics",
                "value": {"missing": missing, "metric_names": names} if names else missing,
                "reason": "a metric id with no definition in the input cannot be judged: save "
                          "`cekura metrics list --format json` next to the scenarios file, "
                          "then import that folder"})
    variables = f.get("dynamic_variable_values", to="case.variables")
    variables = variables if isinstance(variables, dict) else {}
    tags = s.get("tags") or []
    if tags:
        notes.append(f"tags: {', '.join(as_text(t) for t in tags)}")
    for k, why in (("max_duration", "a call-length cap in seconds; a scenario's length "
                    "is its caller script"),
                   ("tool_ids", "tools given to Cekura's testing agent"),
                   ("phone_number", "telephony routing for Cekura's run"),
                   ("inbound_phone_number", "telephony routing for Cekura's run"),
                   ("test_profile_data", "caller identity data; copy what the agent must "
                    "verify into the case variables"),
                   ("generated_mock_tool_entries", "mocked tool results: stub the tools in "
                    "the agent build hotato tests")):
        if f.has(k) and s.get(k) not in (None, "", [], {}):
            f.note_unmapped(k, s[k], why)
    result.add_case(source_id=as_text(s.get("id")) or name, name=title, persona=persona,
                    goal=goal, success_criteria=criteria, script=[first], variables=variables,
                    fields=f, notes=notes)


def _metric(m: Dict[str, Any], result: Result, taken: set) -> None:
    name = as_text(m.get("name")) or as_text(m.get("slug")) or "metric"
    f = Fields(m, f"metric[{name}]")
    f.skip(*_BOOK, "_cekura_kind", "agents", "tags", "dependencies", "dependents")
    f.get("name", to="rubrics[].id")
    mtype = as_text(f.get("type")).lower()
    trig = as_text(f.get("trigger_type")).lower()
    if mtype == "custom_code" or (m.get("custom_code") and not m.get("prompt")):
        result.unmapped_top.append({
            "field": f.path, "value": m,
            "reason": "Python metric: port it to a hotato custom metric plugin "
                      "(`hotato judge run --metrics`); the code is kept here"})
        return
    prompt = as_text(f.get("prompt", to="rubrics[].criterion"))
    desc = as_text(f.get("description", to="rubrics[].criterion"))
    criterion = prompt or desc
    if prompt and desc and desc not in prompt:
        criterion = f"{desc}: {prompt}"
    if not criterion:
        result.unmapped_top.append({"field": f.path, "value": m,
                                    "reason": f"{mtype or 'predefined'} metric with no prompt "
                                              "or description to judge with"})
        return
    etype = as_text(f.get("eval_type", to="rubrics[].criterion")).lower()
    enum_values = f.get("enum_values", to="rubrics[].criterion")
    if etype and etype != "binary":
        if enum_values:
            criterion += f" (values: {as_text(enum_values)})"
        result.warnings.append(f"metric {name}: a {etype} metric was written as a pass/fail "
                               "rubric; edit its criterion to state the pass bar")
    if (trig and trig != "llm_judge") or as_text(m.get("evaluation_trigger")) == "custom":
        for k in ("evaluation_trigger", "evaluation_trigger_prompt",
                  "evaluation_trigger_custom_code"):
            if f.has(k) and m.get(k) not in (None, ""):
                f.note_unmapped(k, m[k], "a condition for when the metric applies; hotato "
                                "runs every rubric it is given")
    f.skip("evaluation_trigger", "function_name")
    for k in ("audio_enabled", "observability_enabled", "simulation_enabled",
              "sampling_enabled", "sample_rate", "alert_type", "kb_file_ids"):
        if f.has(k) and m.get(k) not in (None, "", [], False):
            f.note_unmapped(k, m[k], "Cekura run setting")
        f.skip(k)
    rid = unique_id(slug(name), taken)
    mapped, unmapped = f.finish()
    result.add_rubric(judge_rubric(rid, criterion), as_text(m.get("id")) or name,
                      mapped, unmapped)


def convert(raw: Any, result: Result) -> None:
    docs = _flatten(raw)
    by: Dict[str, List[Dict[str, Any]]] = {}
    for d in docs:
        by.setdefault(_kind(d), []).append(d)
    personalities = {as_text(p.get("id")): p for p in by.get("personality", [])}
    metrics_by_id = {as_text(m.get("id")): as_text(m.get("name")) for m in by.get("metric", [])}
    for s in by.get("scenario", []):
        _scenario(s, personalities, metrics_by_id, result)
    unread = sum(1 for c in result.cases for u in c["unmapped"]
                 if u["field"].endswith("].metrics"))
    if unread:
        result.warnings.append(
            f"{unread} scenario(s) use metrics that are not in the input, so those checks were not "
            "written. Save `cekura metrics list --format json` next to the scenarios file and "
            "import that folder")
    taken: set = set()
    for m in by.get("metric", []):
        _metric(m, result, taken)
    if not by.get("scenario") and not by.get("metric"):
        raise ImportInputError("no Cekura scenarios or metrics found")

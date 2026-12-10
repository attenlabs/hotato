"""Vapi to hotato.

Vapi documents no export file, so the input is the JSON its API returns
(saved with curl, or fetched by ``--api``). Objects recognised, from the API
spec (https://api.vapi.ai/api-json) and https://docs.vapi.ai/observability/simulations-overview:

* simulation scenario: ``name``, ``instructions`` (the tester's goal),
  ``evaluations[]`` ({structuredOutput | structuredOutputId | metric,
  comparator, value, required}), ``toolMocks``, ``latencyExpectations``,
  ``hooks``, ``targetOverrides``, ``transcriptReplay``, ``path``;
* simulation personality: ``name``, ``assistant`` (the tester's model,
  voice, first message);
* simulation: ``scenarioId`` + ``personalityId``; simulation suite:
  ``name`` + ``simulationIds``;
* chat eval (``type: chat.mockConversation``): ``messages[]`` with user
  turns and assistant turns carrying a ``judgePlan`` (``exact``, ``regex``,
  ``ai``) and optional ``toolCalls``;
* test-suite tests (the earlier Test Suites API, ``/test-suite/{id}/test``):
  ``type``, ``name``, ``script``, ``scorers[]`` ({type: ai, rubric}),
  ``numAttempts``.

API: ``https://api.vapi.ai`` with ``Authorization: Bearer``; ``GET
/eval/simulation/scenario``, ``/eval/simulation/personality``,
``/eval/simulation``, ``/eval/simulation/suite``, ``/eval`` and (if the
account still has it) ``/test-suite`` + ``/test-suite/{id}/test``.

Mapping: a simulation (scenario x personality) is one case: the personality's
system prompt is the persona, the scenario's instructions the goal, each
evaluation a success criterion. A scenario no simulation uses is a case with a
generic persona. A chat eval is a case whose goal lists the user turns in
order; exact and regex judge plans also become ``assert.v1`` phrase checks,
AI judge plans success criteria, tool calls expected tool calls. A test-suite
test is a case (script = goal, rubric = criteria, numAttempts = repeat).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

from ._common import (
    Fields,
    ImportInputError,
    Result,
    as_lines,
    as_text,
    iter_files,
    list_items,
    load_structured,
    persona_text,
    phrase_assertion,
    slug,
    unique_id,
)

TITLE = "Vapi"
BASE_URL = "https://api.vapi.ai"
ENV_KEYS = ("VAPI_API_KEY",)
FILE_HINT = "Vapi API JSON (scenarios, personalities, simulations, evals, test-suite tests)"
_BOOK = ("id", "orgId", "createdAt", "updatedAt", "testSuiteId")


def read_file(path: str) -> List[Any]:
    return [load_structured(p) for p in iter_files(path, (".json", ".yaml", ".yml"))]


def _get_all(http, url: str, key: str) -> List[Any]:
    out: List[Any] = []
    for page in range(1, 201):
        data = http.get_json(f"{url}?{urlencode({'page': str(page), 'limit': '100'})}",
                             {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        items = list_items(data)
        out.extend(items)
        meta = data.get("metadata") if isinstance(data, dict) else None
        if not isinstance(meta, dict) or not items:
            break
        more = meta.get("hasNextPage")
        total = meta.get("totalPages")
        if more is False or (isinstance(total, int) and page >= total) or (
                more is None and total is None):
            break
    return out


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> List[Any]:
    from ..capture import _HTTPStatusError

    docs: List[Any] = []
    for kind, path in (("scenario", "/eval/simulation/scenario"),
                       ("personality", "/eval/simulation/personality"),
                       ("simulation", "/eval/simulation"),
                       ("suite", "/eval/simulation/suite"),
                       ("eval", "/eval")):
        for item in _get_all(http, base_url + path, key):
            if isinstance(item, dict):
                docs.append(dict(item, _vapi_kind=kind))
    try:
        suites = _get_all(http, base_url + "/test-suite", key)
    except _HTTPStatusError as exc:
        if getattr(exc, "code", None) not in (404, 410):
            raise
        suites = []
    for s in suites:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        if ids and as_text(s.get("id")) not in ids:
            continue
        for t in _get_all(http, f"{base_url}/test-suite/{quote(as_text(s['id']), safe='')}/test",
                          key):
            if isinstance(t, dict):
                docs.append(dict(t, _vapi_kind="test", _suite=as_text(s.get("name"))))
    if ids:
        docs = _filter(docs, set(ids))
    return docs


def _filter(docs: List[Dict[str, Any]], ids: set) -> List[Dict[str, Any]]:
    """Keep the suites / simulations / evals / tests named by --id, plus the
    scenarios and personalities those simulations need."""
    sims = {as_text(d.get("id")): d for d in docs if d.get("_vapi_kind") == "simulation"}
    keep_sims = set()
    for d in docs:
        if d.get("_vapi_kind") == "suite" and as_text(d.get("id")) in ids:
            keep_sims.update(as_text(x) for x in d.get("simulationIds") or [])
    keep_sims.update(i for i in ids if i in sims)
    need = set()
    for sid in keep_sims:
        s = sims.get(sid) or {}
        need.update({as_text(s.get("scenarioId")), as_text(s.get("personalityId"))})
    out = []
    for d in docs:
        k, did = d.get("_vapi_kind"), as_text(d.get("id"))
        if (k == "simulation" and did in keep_sims) or (k in ("scenario", "personality")
                                                        and (did in need or did in ids)) \
                or (k in ("eval", "suite") and did in ids) or (k == "test"):
            out.append(d)
    return out


def _kind(d: Dict[str, Any]) -> Optional[str]:
    k = d.get("_vapi_kind")
    if k:
        return k
    if d.get("type") == "chat.mockConversation" or "messages" in d and "type" in d:
        return "eval"
    if "scenarioId" in d and "personalityId" in d:
        return "simulation"
    if "simulationIds" in d:
        return "suite"
    if "instructions" in d:
        return "scenario"
    if "assistant" in d and "name" in d:
        return "personality"
    if "script" in d or "scorers" in d:
        return "test"
    return None


def _flatten(raw: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for doc in raw if isinstance(raw, list) else [raw]:
        if isinstance(doc, list):
            out.extend(_flatten(doc))
        elif isinstance(doc, dict):
            items = list_items(doc, ("results",))
            if items and "results" in doc:
                out.extend(_flatten(items))
            else:
                out.append(doc)
    return out


def _personality_text(p: Dict[str, Any], f: Fields, notes: List[str]) -> Tuple[str, str]:
    name = as_text(f.get("name", to="case.persona"))
    assistant = f.child("assistant")
    model = assistant.child("model")
    msgs = model.get("messages") or []
    system = " ".join(as_text(m.get("content")) for m in msgs
                      if isinstance(m, dict) and m.get("role") == "system")
    if system:
        model.mapped.append({"field": f"{model.path}.messages", "to": "case.persona"})
    first = as_text(assistant.get("firstMessage", to="case.goal"))
    for k in ("provider", "model", "temperature", "maxTokens"):
        model.skip(k)
    for k in ("voice", "transcriber"):
        if assistant.has(k):
            assistant.note_unmapped(k, assistant.obj[k],
                                    "the tester's voice stack; hotato's caller uses its own")
    f.absorb(model)
    f.absorb(assistant)
    if first:
        notes.append(f"the personality's first message is kept in the goal: {first!r}")
    return persona_text(name, system, []), first


def _evaluation_line(e: Dict[str, Any], ef: Fields) -> Optional[str]:
    if e.get("metric"):
        ef.note_unmapped("metric", e, "word-error-rate needs the audio; hotato scores "
                         "timing from the recording, not WER")
        ef.skip("comparator", "value", "required", "path")
        return None
    comp = as_text(ef.get("comparator", to="case.success_criteria"))
    val = ef.get("value", to="case.success_criteria")
    ef.get("required", to="case.success_criteria")
    ef.skip("path")
    so = e.get("structuredOutput")
    if isinstance(so, dict):
        sf = ef.child("structuredOutput")
        name = as_text(sf.get("name", to="case.success_criteria"))
        desc = as_text(sf.get("description", to="case.success_criteria"))
        schema = sf.get("schema", to="case.success_criteria")
        stype = as_text(sf.get("type", to="case.success_criteria"))
        regex = as_text(sf.get("regex", to="case.success_criteria"))
        for k in ("model", "conditions"):
            if sf.has(k):
                sf.note_unmapped(k, sf.obj[k], "Vapi's extraction model settings")
        ef.absorb(sf)
        what = desc or name or "the extracted value"
        if stype == "regex" and regex:
            what = f"{what} (extracted by the regex /{regex}/)"
        if isinstance(schema, dict) and schema.get("type") == "boolean" and comp in ("=", "==") \
                and isinstance(val, bool):
            return f"{what}: {'yes' if val else 'no'}"
        return f"{what} {comp} {as_text(val)}".strip()
    if e.get("structuredOutputId"):
        sid = as_text(ef.get("structuredOutputId", to="case.success_criteria"))
        return f"Vapi structured output {sid} {comp} {as_text(val)} (its definition is in Vapi)"
    return None


def _scenario_case(sc: Dict[str, Any], persona: str, first: str, name: str,
                   result: Result, pfields: Optional[Fields], notes: List[str],
                   source_id: str) -> None:
    f = Fields(sc, f"scenario[{as_text(sc.get('name')) or as_text(sc.get('id'))}]")
    f.skip(*_BOOK, "_vapi_kind", "path")
    f.get("name", to="case.name")
    goal = as_text(f.get("instructions", to="case.goal"))
    if first:
        goal = f"{goal}\nOpen the call with: \"{first}\"".strip()
    criteria: List[str] = []
    evals = f.get("evaluations") or []
    for i, e in enumerate(evals if isinstance(evals, list) else []):
        if not isinstance(e, dict):
            continue
        ef = Fields(e, f"{f.path}.evaluations[{i}]")
        line = _evaluation_line(e, ef)
        if line:
            criteria.append(line)
        f.absorb(ef)
    for k, why in (("toolMocks", "mocked tool results: point hotato at an agent build "
                    "with its tools stubbed"),
                   ("latencyExpectations", "latency targets: hotato measures turn latency "
                    "from the recording (hotato check, assert.v1 latency)"),
                   ("hooks", "run webhooks are Vapi orchestration"),
                   ("targetOverrides", "assistant overrides belong to the agent under test"),
                   ("transcriptReplay", "transcript replay: hotato generate --from-call "
                    "replays a recorded call")):
        if f.has(k) and sc.get(k) not in (None, [], {}):
            f.note_unmapped(k, sc[k], why)
    extra = []
    if pfields is not None:
        _, punm = pfields.finish()
        extra = punm
        f.mapped.extend(pfields.mapped)
    result.add_case(source_id=source_id, name=name, persona=persona, goal=goal,
                    success_criteria=criteria, fields=f, extra_unmapped=extra, notes=notes)


def _eval_case(ev: Dict[str, Any], result: Result, taken: set) -> None:
    name = as_text(ev.get("name")) or as_text(ev.get("id")) or "eval"
    f = Fields(ev, f"eval[{name}]")
    f.skip(*_BOOK, "_vapi_kind", "type", "path")
    f.get("name", to="case.name")
    desc = f.get("description")
    says: List[str] = []
    criteria: List[str] = []
    tools: List[Dict[str, Any]] = []
    notes: List[str] = []
    msgs = f.get("messages") or []
    if msgs:
        f.mapped.append({"field": f"{f.path}.messages", "to": "case.goal + checks"})
    base = slug(name)
    for i, m in enumerate(msgs if isinstance(msgs, list) else []):
        if not isinstance(m, dict):
            continue
        mf = Fields(m, f"{f.path}.messages[{i}]")
        role = as_text(mf.get("role"))
        jp = m.get("judgePlan")
        if role == "user":
            content = as_text(mf.get("content", to="case.goal"))
            if content:
                says.append(content)
        elif isinstance(jp, dict):
            jf = mf.child("judgePlan")
            jtype = as_text(jf.get("type"))
            content = as_text(jf.get("content"))
            calls = jf.get("toolCalls") or []
            for c in calls if isinstance(calls, list) else []:
                if isinstance(c, dict) and c.get("name"):
                    args = c.get("arguments")
                    tools.append({"name": as_text(c["name"]),
                                  "arguments": args if isinstance(args, dict) else {}})
            if calls:
                jf.mapped.append({"field": f"{jf.path}.toolCalls", "to": "case.expected_tool_calls"})
            if jtype in ("exact", "regex") and content:
                regex = re.escape(content) if jtype == "exact" else content
                try:
                    re.compile(regex)
                except re.error as exc:
                    jf.note_unmapped("content", content,
                                     f"regex does not compile in Python ({exc})")
                else:
                    aid = unique_id(f"{base}-turn-{i}", taken)
                    result.add_assertion(phrase_assertion(aid, regex=regex, role="agent"))
                    jf.mapped.append({"field": f"{jf.path}.content",
                                      "to": "assertions[] (phrase) + case.success_criteria"})
                    criteria.append(f"After the caller's turn {len(says)}, the agent's reply "
                                    + (f"is exactly: {content}" if jtype == "exact"
                                       else f"matches the regex /{content}/"))
            elif jtype == "ai":
                model = jf.child("model")
                prompt = " ".join(as_text(x.get("content")) for x in model.get("messages") or []
                                  if isinstance(x, dict))
                if prompt:
                    criteria.append(prompt)
                    model.mapped.append({"field": f"{model.path}.messages",
                                         "to": "case.success_criteria"})
                model.skip("provider", "model", "temperature", "maxTokens")
                jf.skip("autoIncludeMessageHistory")
                jf.absorb(model)
            if mf.has("continuePlan"):
                mf.note_unmapped("continuePlan", m["continuePlan"],
                                 "Vapi's mid-conversation override; hotato's caller continues "
                                 "from the agent's real reply")
            mf.absorb(jf)
        else:
            if as_text(m.get("content")) or m.get("toolCalls"):
                mf.note_unmapped("content", m.get("content") or m.get("toolCalls"),
                                 f"a scripted {role or 'unknown'} turn: hotato's caller cannot "
                                 "put words in the agent's mouth")
            mf.skip("toolCalls")
        f.absorb(mf)
    goal = ("Say these lines in order, one per turn:\n"
            + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(says))) if says else ""
    if desc:
        notes.append(f"description: {as_text(desc)}")
    result.add_case(source_id=as_text(ev.get("id")) or name, name=name,
                    persona="A caller following a fixed script.", goal=goal,
                    success_criteria=criteria, expected_tool_calls=tools,
                    max_turns=max(len(says) + 1, 2) if says else None, fields=f, notes=notes)


def _test_case(t: Dict[str, Any], result: Result) -> None:
    name = as_text(t.get("name")) or as_text(t.get("id")) or "test"
    f = Fields(t, f"test[{name}]")
    f.skip(*_BOOK, "_vapi_kind", "_suite")
    f.get("name", to="case.name")
    ttype = as_text(f.get("type"))
    goal = as_text(f.get("script", to="case.goal"))
    criteria: List[str] = []
    for i, s in enumerate(f.get("scorers") or []):
        if isinstance(s, dict) and s.get("rubric"):
            criteria += as_lines(s["rubric"])
            f.mapped.append({"field": f"{f.path}.scorers[{i}].rubric",
                             "to": "case.success_criteria"})
        else:
            f.unmapped.append({"field": f"{f.path}.scorers[{i}]", "value": s,
                               "reason": "scorer type with no hotato equivalent"})
    repeat = f.get("numAttempts", to="case.repeat")
    notes = []
    if ttype and "voice" in ttype:
        notes.append("a Vapi voice test: hotato simulate --chat drives a chat target; "
                     "--audio renders the caller's voice")
    suite = as_text(t.get("_suite"))
    result.add_case(source_id=as_text(t.get("id")) or name,
                    name=f"{suite} / {name}" if suite else name, persona="", goal=goal,
                    success_criteria=criteria, repeat=repeat if isinstance(repeat, int) else None,
                    fields=f, notes=notes)


def convert(raw: Any, result: Result) -> None:
    docs = _flatten(raw)
    by: Dict[str, List[Dict[str, Any]]] = {}
    for d in docs:
        k = _kind(d)
        if k is None:
            result.unmapped_top.append({"field": "json", "value": d,
                                        "reason": "not a Vapi scenario, personality, "
                                                  "simulation, suite, eval or test"})
            continue
        by.setdefault(k, []).append(d)
    scenarios = {as_text(s.get("id")): s for s in by.get("scenario", [])}
    personalities = {as_text(p.get("id")): p for p in by.get("personality", [])}
    used_sc, used_p = set(), set()
    suite_of: Dict[str, str] = {}
    for s in by.get("suite", []):
        for sid in s.get("simulationIds") or []:
            suite_of.setdefault(as_text(sid), as_text(s.get("name")))
        sf = Fields(s, f"suite[{as_text(s.get('name'))}]")
        sf.skip(*_BOOK, "_vapi_kind", "name", "simulationIds", "path")
        for k in ("slackWebhookUrl", "targetAssignments"):
            if sf.has(k):
                sf.note_unmapped(k, s[k], "suite run wiring (where to run and notify)")
        result.unmapped_top.extend(sf.finish()[1])
    for sim in by.get("simulation", []):
        sid, pid = as_text(sim.get("scenarioId")), as_text(sim.get("personalityId"))
        sc = scenarios.get(sid)
        if sc is None:
            result.unmapped_top.append({"field": f"simulation[{as_text(sim.get('id'))}]",
                                        "value": sim,
                                        "reason": f"its scenario {sid} is not in the input"})
            continue
        used_sc.add(sid)
        notes: List[str] = []
        persona, first, pf = "", "", None
        p = personalities.get(pid)
        if p is not None:
            used_p.add(pid)
            pf = Fields(p, f"personality[{as_text(p.get('name')) or pid}]")
            pf.skip(*_BOOK, "_vapi_kind", "path")
            persona, first = _personality_text(p, pf, notes)
        else:
            notes.append(f"personality {pid} is not in the input; edit the persona")
        name = as_text(sim.get("name")) or " x ".join(
            x for x in (as_text(sc.get("name")), as_text((p or {}).get("name"))) if x)
        suite = suite_of.get(as_text(sim.get("id")))
        _scenario_case(sc, persona, first, f"{suite} / {name}" if suite else name, result, pf,
                       notes, as_text(sim.get("id")) or name)
    for sid, sc in scenarios.items():
        if sid in used_sc and sid:
            continue
        _scenario_case(sc, "", "", as_text(sc.get("name")) or sid, result, None,
                       ["no simulation pairs this scenario with a personality; edit the persona"],
                       sid or as_text(sc.get("name")))
    for pid, p in personalities.items():
        if pid not in used_p:
            result.unmapped_top.append({"field": f"personality[{pid}]", "value": p,
                                        "reason": "personality used by no simulation"})
    taken: set = set()
    for ev in by.get("eval", []):
        _eval_case(ev, result, taken)
    for t in by.get("test", []):
        _test_case(t, result)
    if not result.cases:
        raise ImportInputError("no Vapi scenarios, evals or tests found")

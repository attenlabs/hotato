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
account still has it) ``/test-suite`` + ``/test-suite/{id}/test``. Lists are paged with
the spec's ``page`` and ``limit`` (some answer a bare array, some ``{results, metadata}``).
A check named by ``structuredOutputId`` is read from ``GET /structured-output/{id}``, or
from that JSON saved next to the export.

Mapping: a simulation (scenario x personality) is one case: the personality's
system prompt is the persona, the scenario's instructions the goal, each
evaluation a success criterion. The personality's first message is the caller's opening
line; without one the test needs a line from the user. A scenario no simulation
uses is a case with a generic persona. A chat eval is a case whose goal lists the user turns in
order; exact and regex judge plans also become ``assert.v1`` phrase checks,
AI judge plans success criteria, tool calls expected tool calls. A test-suite
test is a case (script = goal, rubric = criteria, numAttempts = repeat).
"""

from __future__ import annotations

import json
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
#: Key prefix for an object with no id; a real id never holds a NUL.
_NO_ID = "\0no-id-"
_BOOK = ("id", "orgId", "createdAt", "updatedAt", "testSuiteId")
#: Fields of a saved structured output that say nothing about the check.
_SO_BOOK = ("id", "orgId", "createdAt", "updatedAt", "assistantIds", "workflowIds",
            "compliancePlan", "_vapi_kind")


def read_file(path: str) -> List[Any]:
    return [load_structured(p) for p in iter_files(path, (".json", ".yaml", ".yml"))]


_LIMIT = 100
_MAX_PAGES = 200


def _get_all(http, url: str, key: str, notes: List[str]) -> List[Any]:
    """Every item of a list endpoint, by the spec's ``page`` and ``limit``
    parameters. The spec answers some lists as a bare array and some as
    ``{results, metadata}``, so the end is read from the metadata when it says,
    and otherwise from the first empty page (a short page is no proof: the server
    may cap ``limit``). A list whose end cannot be confirmed adds a line to
    ``notes``."""
    out: List[Any] = []
    seen: set = set()
    name = url.split("://", 1)[-1].split("/", 1)[-1]
    total_items = None
    for page in range(1, _MAX_PAGES + 1):
        data = http.get_json(f"{url}?{urlencode({'page': str(page), 'limit': str(_LIMIT)})}",
                             {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        items = list_items(data)
        fresh = []
        idents = [(as_text(item.get("id")) if isinstance(item, dict) else "")
                  or json.dumps(item, sort_keys=True) for item in items]
        fresh.extend(item for item, ident in zip(items, idents) if ident not in seen)
        seen.update(idents)
        out.extend(fresh)
        if items and not fresh:
            if page == 2 and len(items) < _LIMIT:
                break  # `page` had no effect, and the one page was not full
            notes.append(f"/{name} may be incomplete: page {page} repeated items already read, "
                         f"so only {len(out)} could be listed; compare that with your dashboard")
            return out
        meta = data.get("metadata") if isinstance(data, dict) else None
        meta = meta if isinstance(meta, dict) else {}
        if isinstance(meta.get("totalItems"), int):
            total_items = meta["totalItems"]
        more, pages = meta.get("hasNextPage"), meta.get("totalPages")
        if not isinstance(more, bool):
            more = page < pages if isinstance(pages, int) else (
                total_items is None or len(out) < total_items)
        if not items or not more:
            break
    else:
        notes.append(f"/{name} may be incomplete: stopped after {_MAX_PAGES} pages "
                     f"({len(out)} items)")
        return out
    if total_items is not None and total_items > len(out):
        notes.append(f"/{name} may be incomplete: Vapi counts {total_items} items and "
                     f"{len(out)} were listed")
    return out


def _definitions(http, base_url: str, key: str, docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``GET /structured-output/{id}`` for each structured output a scenario
    names by id. One that cannot be read stays an id, listed as not mapped."""
    from ..capture import _HTTPStatusError

    wanted = []
    for d in docs:
        evals = d.get("evaluations") if d.get("_vapi_kind") == "scenario" else None
        for e in evals if isinstance(evals, list) else []:
            sid = as_text(e.get("structuredOutputId")) if isinstance(e, dict) else ""
            if sid and sid not in wanted:
                wanted.append(sid)
    found = []
    for sid in wanted:
        try:
            so = http.get_json(f"{base_url}/structured-output/{quote(sid, safe='')}",
                               {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        except _HTTPStatusError as exc:
            if getattr(exc, "code", None) not in (403, 404, 410):
                raise
            continue
        if isinstance(so, dict):
            found.append(dict(so, id=as_text(so.get("id")) or sid, _vapi_kind="structured"))
    return found


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> List[Any]:
    from ..capture import _HTTPStatusError

    docs: List[Any] = []
    notes: List[str] = []
    for kind, path in (("scenario", "/eval/simulation/scenario"),
                       ("personality", "/eval/simulation/personality"),
                       ("simulation", "/eval/simulation"),
                       ("suite", "/eval/simulation/suite"),
                       ("eval", "/eval")):
        items = _get_all(http, base_url + path, key, notes)
        docs += [dict(i, _vapi_kind=kind) for i in items if isinstance(i, dict)]
        odd = sum(not isinstance(i, dict) for i in items)
        if odd:
            notes.append(f"{odd} item(s) listed by {path} are not objects and were skipped")
    try:
        suites = _get_all(http, base_url + "/test-suite", key, notes)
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
                          key, notes):
            if isinstance(t, dict):
                docs.append(dict(t, _vapi_kind="test", _suite=as_text(s.get("name"))))
    if ids:
        docs = _filter(docs, set(ids))
    docs += _definitions(http, base_url, key, docs)
    return docs + [{"_vapi_kind": "note", "text": n} for n in notes]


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
    if "instructions" in d or "evaluations" in d:
        return "scenario"
    if "assistant" in d and "name" in d:
        return "personality"
    if "schema" in d and "name" in d:
        return "structured"
    if "script" in d or "scorers" in d:
        return "test"
    return None


def _flatten(raw: Any, odd: List[Any]) -> List[Dict[str, Any]]:
    """Every object in the input; an item that is not one goes to ``odd``."""
    out: List[Dict[str, Any]] = []
    for doc in raw if isinstance(raw, list) else [raw]:
        if isinstance(doc, list):
            out.extend(_flatten(doc, odd))
        elif isinstance(doc, dict):
            items = list_items(doc, ("results",))
            if items and "results" in doc:
                out.extend(_flatten(items, odd))
            else:
                out.append(doc)
        else:
            odd.append(doc)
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
    first = as_text(assistant.get("firstMessage", to="case.script"))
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


def _evaluation_line(e: Dict[str, Any], ef: Fields,
                     definitions: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """The evaluation as a sentence a judge can decide, or ``None`` when it says
    nothing to judge (it is then listed as not mapped)."""
    sid = as_text(e.get("structuredOutputId"))
    if sid and not isinstance(e.get("structuredOutput"), dict):
        definition = definitions.get(sid)
        if definition is None:
            ef.note_unmapped("structuredOutputId", e,
                             "Vapi keeps this check's definition, and an id cannot be judged: "
                             "save GET /structured-output/{id} as a .json file next to this "
                             "export and import that folder, or use --api, which reads it")
            ef.skip("comparator", "value", "required", "path")
            return None
        ef.get("structuredOutputId", to="case.success_criteria")
        e = dict(e, structuredOutput={k: v for k, v in definition.items()
                                      if k not in _SO_BOOK})
        ef.obj = dict(ef.obj, structuredOutput=e["structuredOutput"])
    if e.get("metric"):
        ef.note_unmapped("metric", e, "word-error-rate needs the audio; hotato scores "
                         "timing from the recording, not WER")
        ef.skip("comparator", "value", "required", "path")
        return None
    comp = as_text(ef.get("comparator", to="case.success_criteria"))
    val = ef.get("value", to="case.success_criteria")
    if as_text(e.get("required")).lower() == "false":
        ef.note_unmapped("required", e["required"], "an optional check in Vapi; hotato's criteria all "
                         "count, so remove the criterion if it should not")
    ef.skip("required", "path")
    leaf = as_text(e.get("path"))
    so = e.get("structuredOutput")
    if isinstance(so, dict):
        sf = ef.child("structuredOutput")
        name = as_text(sf.get("name", to="case.success_criteria"))
        desc = as_text(sf.get("description", to="case.success_criteria"))
        schema = sf.get("schema")
        stype = as_text(sf.get("type"))
        regex = as_text(sf.get("regex", to="case.success_criteria" if stype == "regex" else None))
        for k in ("model", "conditions"):
            if sf.has(k):
                sf.note_unmapped(k, sf.obj[k], "Vapi's extraction model settings")
        ef.absorb(sf)
        what = desc or name or "the extracted value"
        if leaf:
            what += f" ({leaf})"
            for part in leaf.split("."):
                schema = ((schema.get("properties") or {}).get(part) or {}
                          if isinstance(schema, dict) else {})
        if stype == "regex" and regex:
            what = f"{what} (extracted by the regex /{regex}/)"
        full = so.get("schema")
        if (full and not isinstance(full, dict)) or (leaf and full and not schema) \
                or (isinstance(schema, dict) and set(schema) - {"type"}):
            ef.note_unmapped("structuredOutput.schema", so["schema"],
                             "the extraction schema; the criterion keeps the name, comparator "
                             "and value")
        if isinstance(schema, dict) and schema.get("type") == "boolean" and comp in ("=", "==") \
                and isinstance(val, bool):
            return f"{what}: {'yes' if val else 'no'}"
        return f"{what} {comp} {as_text(val)}".strip()
    return None


def _scenario_case(sc: Dict[str, Any], persona: str, first: str, name: str,
                   result: Result, pfields: Optional[Fields], notes: List[str],
                   source_id: str, definitions: Dict[str, Dict[str, Any]]) -> None:
    f = Fields(sc, f"scenario[{as_text(sc.get('name')) or as_text(sc.get('id'))}]")
    f.skip(*_BOOK, "_vapi_kind", "path")
    own = as_text(sc.get("name"))
    if own and own not in name:
        f.skip("name")
        notes.append(f"the Vapi scenario is named {own!r}; the test has the simulation's name")
    else:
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
        line = _evaluation_line(e, ef, definitions)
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
                    success_criteria=criteria, script=[first], fields=f, extra_unmapped=extra,
                    notes=notes)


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
        f.skip("messages")  # each turn below reports where it landed
    base = slug(name)
    for i, m in enumerate(msgs if isinstance(msgs, list) else []):
        if not isinstance(m, dict):
            continue
        mf = Fields(m, f"{f.path}.messages[{i}]")
        role = as_text(mf.get("role"))
        jp = m.get("judgePlan")
        if role == "user":
            content = as_text(mf.get("content", to="case.script"))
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
                    success_criteria=criteria, expected_tool_calls=tools, script=says,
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


def _by_id(items: List[Dict[str, Any]], what: str, result: Result) -> Dict[str, Dict[str, Any]]:
    """Objects by id. One with no id keeps its own place, under a key no id can
    equal, so it is never lost to another; two that differ under one id are named."""
    out: Dict[str, Dict[str, Any]] = {}
    for i, item in enumerate(items):
        key = as_text(item.get("id")) or f"{_NO_ID}{i}"
        if key in out and out[key] != item:
            result.warnings.append(f"two different {what} objects share the id {key}; "
                                   "the last one was used")
        out[key] = item
    return out


def convert(raw: Any, result: Result) -> None:
    odd: List[Any] = []
    docs = _flatten(raw, odd)
    if odd:
        result.warnings.append(f"{len(odd)} item(s) in the input are not objects and were skipped")
    result.warnings += [d["text"] for d in docs if d.get("_vapi_kind") == "note"]
    docs = [d for d in docs if d.get("_vapi_kind") != "note"]
    by: Dict[str, List[Dict[str, Any]]] = {}
    for d in docs:
        k = _kind(d)
        if k is None:
            result.unmapped_top.append({"field": "json", "value": d,
                                        "reason": "not a Vapi scenario, personality, "
                                                  "simulation, suite, eval or test"})
            continue
        by.setdefault(k, []).append(d)
    scenarios = _by_id(by.get("scenario", []), "scenario", result)
    personalities = _by_id(by.get("personality", []), "personality", result)
    definitions = _by_id(by.get("structured", []), "structured output", result)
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
                       notes, as_text(sim.get("id")) or name, definitions)
    for sid, sc in scenarios.items():
        if sid in used_sc:
            continue
        sid = "" if sid.startswith(_NO_ID) else sid
        _scenario_case(sc, "", "", as_text(sc.get("name")) or sid, result, None,
                       ["no simulation pairs this scenario with a personality; edit the persona"],
                       sid or as_text(sc.get("name")), definitions)
    for pid, p in personalities.items():
        if pid not in used_p:
            label = as_text(p.get("name")) if pid.startswith(_NO_ID) else pid
            result.unmapped_top.append({"field": f"personality[{label}]", "value": p,
                                        "reason": "personality used by no simulation"})
    taken: set = set()
    for ev in by.get("eval", []):
        _eval_case(ev, result, taken)
    for t in by.get("test", []):
        _test_case(t, result)
    unread = sorted({as_text(e.get("structuredOutputId")) for sc in scenarios.values()
                     for e in (sc["evaluations"] if isinstance(sc.get("evaluations"), list) else [])
                     if isinstance(e, dict) and e.get("structuredOutputId")
                     and not isinstance(e.get("structuredOutput"), dict)} - set(definitions))
    if unread:
        result.warnings.append(
            f"{len(unread)} check(s) are only an id of a structured output kept in Vapi, so they "
            "were not written as criteria. Save GET https://api.vapi.ai/structured-output/{id} as "
            "a .json file next to the export and import that folder, or use --api. Ids: "
            + ", ".join(unread[:5]) + (f" and {len(unread) - 5} more" if len(unread) > 5 else ""))
    if not result.cases:
        raise ImportInputError("no Vapi scenarios, evals or tests found")

"""ElevenLabs agent tests to hotato.

ElevenLabs documents no export file; the input is the test JSON its API
returns (https://elevenlabs.io/docs/eleven-agents/api-reference/tests/get),
saved to disk or fetched by ``--api``. A test has ``type`` ``llm``, ``tool``
or ``simulation``, a ``name``, ``chat_history`` (``role`` user/agent,
``message``) and ``dynamic_variables``; then per type:

* ``llm``: ``success_condition``, ``success_examples[]`` and
  ``failure_examples[]`` (``{response, type}``);
* ``tool``: ``tool_call_parameters`` {``referenced_tool`` {id, type},
  ``parameters[]`` {path, eval {type anything|exact|regex|llm}},
  ``verify_absence``};
* ``simulation``: ``simulation_scenario``, ``simulation_max_turns``,
  ``success_conditions[]``, tool mocks and model choices.

API: ``GET https://api.elevenlabs.io/v1/convai/agent-testing`` (cursor
pagination: ``{tests, has_more, next_cursor}``) and
``GET /v1/convai/agent-testing/{test_id}``, header ``xi-api-key``.

Mapping: one case per test. User turns from ``chat_history`` become the goal
(said in order); the success condition(s) become success criteria; an llm
test's examples also become a judge rubric with pass / fail examples; a tool
test's tool becomes an expected tool call (exact parameter values as its
arguments) or, with ``verify_absence``, a forbidden behaviour.
"""

from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import quote, urlencode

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
    slug,
    unique_id,
)

TITLE = "ElevenLabs"
BASE_URL = "https://api.elevenlabs.io"
ENV_KEYS = ("ELEVENLABS_API_KEY", "XI_API_KEY")
FILE_HINT = "agent test JSON from GET /v1/convai/agent-testing/{test_id}"
_BOOK = ("id", "created_at_unix_secs", "last_updated_at_unix_secs", "access_info",
         "entity_type", "folder_parent_id", "folder_path", "children_count",
         "parent_folder_id", "conversation_initiation_source", "environment",
         "from_conversation_metadata")


def read_file(path: str) -> List[Any]:
    return [load_structured(p) for p in iter_files(path, (".json",))]


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> List[Any]:
    headers = {"xi-api-key": key, "Accept": "application/json"}
    test_ids = list(ids)
    if not test_ids:
        cursor = None
        for _ in range(500):
            params = {"page_size": "100"}
            if cursor:
                params["cursor"] = cursor
            data = http.get_json(f"{base_url}/v1/convai/agent-testing?{urlencode(params)}",
                                 headers)
            for t in list_items(data, ("tests",)):
                if isinstance(t, dict) and t.get("id") and t.get("entity_type", "test") == "test":
                    test_ids.append(as_text(t["id"]))
            cursor = data.get("next_cursor") if isinstance(data, dict) and data.get("has_more") \
                else None
            if not cursor:
                break
    return [http.get_json(f"{base_url}/v1/convai/agent-testing/{quote(t, safe='')}", headers)
            for t in test_ids]


def _tests(raw: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for doc in raw if isinstance(raw, list) else [raw]:
        if isinstance(doc, list):
            out.extend(_tests(doc))
        elif isinstance(doc, dict):
            if isinstance(doc.get("tests"), list):
                out.extend(t for t in doc["tests"] if isinstance(t, dict))
            else:
                out.append(doc)
    return out


def _history(f: Fields, notes: List[str]) -> List[str]:
    says: List[str] = []
    hist = f.get("chat_history") or []
    agent_turns = []
    for i, turn in enumerate(hist if isinstance(hist, list) else []):
        if not isinstance(turn, dict):
            continue
        role = as_text(turn.get("role"))
        msg = as_text(turn.get("message"))
        if role == "user" and msg:
            says.append(msg)
        elif msg or turn.get("tool_calls") or turn.get("tool_results"):
            agent_turns.append({"field": f"{f.path}.chat_history[{i}]", "value": turn,
                                "reason": "a recorded agent turn: hotato's caller cannot put "
                                          "words in the agent's mouth; the agent answers live"})
    if says:
        f.mapped.append({"field": f"{f.path}.chat_history", "to": "case.script (user turns)"})
    f.unmapped.extend(agent_turns)
    return says


def _say_goal(says: List[str]) -> str:
    if not says:
        return ""
    if len(says) == 1:
        return f"Say: \"{says[0]}\""
    return ("Say these lines in order, one per turn:\n"
            + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(says)))


def _convert_one(t: Dict[str, Any], result: Result, taken: set) -> None:
    name = as_text(t.get("name")) or as_text(t.get("id")) or "test"
    f = Fields(t, f"test[{name}]")
    f.skip(*_BOOK)
    if t.get("entity_type") == "folder":
        result.ignored.append(f"folder {name}")
        return
    f.get("name", to="case.name")
    ttype = as_text(f.get("type")).lower()
    notes: List[str] = []
    says = _history(f, notes)
    variables = f.get("dynamic_variables", to="case.variables")
    variables = variables if isinstance(variables, dict) else {}
    criteria: List[str] = []
    forbidden: List[str] = []
    tools: List[Dict[str, Any]] = []
    persona = ""
    goal = _say_goal(says)
    max_turns = None

    if ttype == "simulation" or t.get("simulation_scenario"):
        scenario = as_text(f.get("simulation_scenario", to="case.goal"))
        goal = (scenario + ("\n" + goal if goal else "")).strip()
        persona = "The caller described in the goal."
        conds = f.get("success_conditions", to="case.success_criteria")
        criteria += as_lines(conds)
        mt = f.get("simulation_max_turns", to="case.max_turns")
        max_turns = mt if isinstance(mt, int) and not isinstance(mt, bool) else None
        for k, why in (("tool_mock_config", "tool mocking: point hotato at an agent build "
                        "with its tools stubbed"),
                       ("tool_mock_overrides", "tool mocking: stub the tools in the agent "
                        "build hotato tests"),
                       ("evaluation_model", "hotato's judge is chosen with --judge-provider"),
                       ("simulated_user_model", "hotato's caller model is chosen with "
                        "--judge-provider"),
                       ("simulation_environment", "ElevenLabs runtime setting")):
            if f.has(k) and t.get(k) not in (None, "", {}, []):
                f.note_unmapped(k, t[k], why)
    if as_text(t.get("success_condition")):
        criteria.append(as_text(f.get("success_condition", to="case.success_criteria")))
    succ = f.get("success_examples") or []
    fail = f.get("failure_examples") or []
    if ttype == "llm" and criteria and (succ or fail):
        ex = {}
        if succ:
            ex["pass"] = as_text(succ[0].get("response") if isinstance(succ[0], dict) else succ[0])
        if fail:
            ex["fail"] = as_text(fail[0].get("response") if isinstance(fail[0], dict) else fail[0])
        rid = unique_id(slug(name), taken)
        rub_unmapped = []
        for label, items in (("success_examples", succ[1:]), ("failure_examples", fail[1:])):
            for j, item in enumerate(items, start=1):
                rub_unmapped.append({"field": f"{f.path}.{label}[{j}]", "value": item,
                                     "reason": "a rubric carries one pass and one fail example"})
        result.add_rubric(judge_rubric(rid, criteria[-1], examples=ex), as_text(t.get("id")) or name,
                          [{"field": f"{f.path}.success_condition", "to": "rubrics[].criterion"},
                           {"field": f"{f.path}.success_examples", "to": "rubrics[].examples.pass"},
                           {"field": f"{f.path}.failure_examples", "to": "rubrics[].examples.fail"}],
                          rub_unmapped)
    elif succ or fail:
        for label, items in (("success_examples", succ), ("failure_examples", fail)):
            if items:
                f.note_unmapped(label, items, "examples need a success condition to attach to")

    if ttype == "tool" or t.get("tool_call_parameters"):
        tf = f.child("tool_call_parameters")
        ref = tf.get("referenced_tool") or {}
        tool_id = as_text(ref.get("id")) if isinstance(ref, dict) else as_text(ref)
        if tool_id:
            tf.mapped.append({"field": f"{tf.path}.referenced_tool",
                              "to": "case.expected_tool_calls[].name"})
            notes.append(f"the tool is named by its ElevenLabs id {tool_id!r}; rename it to the "
                         "tool name your agent reports")
        args: Dict[str, Any] = {}
        params = tf.get("parameters") or []
        for i, p in enumerate(params if isinstance(params, list) else []):
            if not isinstance(p, dict):
                continue
            path = as_text(p.get("path"))
            ev = p.get("eval") or {}
            etype = as_text(ev.get("type"))
            if etype == "exact":
                args[path] = ev.get("expected_value")
                tf.mapped.append({"field": f"{tf.path}.parameters[{i}]",
                                  "to": "case.expected_tool_calls[].arguments"})
            elif etype == "regex":
                criteria.append(f"The {tool_id or 'tool'} call's {path} matches the regex "
                                f"/{as_text(ev.get('pattern'))}/")
                tf.mapped.append({"field": f"{tf.path}.parameters[{i}]",
                                  "to": "case.success_criteria"})
            elif etype == "llm":
                criteria.append(f"The {tool_id or 'tool'} call's {path}: "
                                f"{as_text(ev.get('description'))}")
                tf.mapped.append({"field": f"{tf.path}.parameters[{i}]",
                                  "to": "case.success_criteria"})
            elif etype == "anything":
                tf.mapped.append({"field": f"{tf.path}.parameters[{i}]",
                                  "to": "case.expected_tool_calls (any value)"})
            else:
                tf.unmapped.append({"field": f"{tf.path}.parameters[{i}]", "value": p,
                                    "reason": "parameter check type with no hotato equivalent"})
        absent = tf.get("verify_absence")
        if tool_id and absent is True:
            tf.mapped.append({"field": f"{tf.path}.verify_absence", "to": "case.forbidden"})
            forbidden.append(f"calls the {tool_id} tool")
        elif tool_id:
            tools.append({"name": tool_id, "arguments": args})
        for k, why in (("workflow_node_transition", "workflow routing check: no hotato "
                        "equivalent"), ("guardrail_trigger", "guardrail check: no hotato "
                                        "equivalent")):
            if tf.has(k) and tf.obj.get(k) not in (None, {}, ""):
                tf.note_unmapped(k, tf.obj[k], why)
        f.absorb(tf)
        f.skip("check_any_tool_matches")
        if t.get("check_any_tool_matches"):
            notes.append("check_any_tool_matches: any matching call passes (hotato checks the "
                         "expected call is among the calls made)")
    result.add_case(source_id=as_text(t.get("id")) or name, name=name, persona=persona,
                    goal=goal, success_criteria=criteria, forbidden=forbidden,
                    expected_tool_calls=tools, script=says, max_turns=max_turns, variables=variables,
                    fields=f, notes=notes)


def convert(raw: Any, result: Result) -> None:
    tests = _tests(raw)
    if not tests:
        raise ImportInputError("no ElevenLabs agent tests found")
    summaries = [t for t in tests if "type" in t and not any(
        k in t for k in ("chat_history", "success_condition", "success_conditions",
                         "simulation_scenario", "tool_call_parameters"))]
    if summaries and len(summaries) == len(tests):
        result.warnings.append("these look like list summaries (no test body); fetch each "
                               "test with GET /v1/convai/agent-testing/{id} or use --api")
    taken: set = set()
    for t in tests:
        _convert_one(t, result, taken)

"""Roark ("Config as Code") to hotato.

Source format (https://docs.roark.ai/documentation/config-as-code/overview,
schema https://roark.ai/roark-config.schema.json): a directory of YAML files,
one resource per file (or ``---``-separated), each with a ``kind``. Resources
refer to each other by ``name``; long text may be ``file://<path>`` relative
to the config root.

* ``kind: persona`` -- language, accent, gender, age, baseEmotion, speechPace,
  speechClarity, backgroundNoise, interruption, responseTiming,
  backstoryPrompt, ...
* ``kind: flow`` (a customer flow, the test) -- ``type: improv`` with a
  ``happyPath`` {persona, environment, prompt, expectations, openingLine} and
  ``edgeCases[]``, or ``type: scripted`` with a ``graph`` of turn nodes.
* ``kind: metric`` -- ``calculationType`` LLM_JUDGE (default; ``prompt``),
  HTTP_REQUEST or THRESHOLD.
* ``kind: simulationPlan`` -- flows, metrics, iterations, schedule.

API (https://docs.roark.ai/api-reference/openapi.documented.json):
``https://api.roark.ai/v1`` with ``Authorization: Bearer``; ``GET /persona``,
``/customer-flow``, ``/metric/definitions``, ``/simulation/plan`` return
``{data: [...], pagination: {hasMore, nextCursor}}`` (cursor in ``after``).

Mapping: one case per improv happy path and per edge case; a scripted flow
becomes one case whose goal lists the customer's turns in order and whose
success criteria include each expected agent turn. Flow and edge-case
expectations are success criteria. The persona resource becomes the case's
persona text. LLM-judge metrics become judge rubrics. A plan's
``iterations`` sets ``repeat`` on the cases it runs.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from ._common import (
    Described,
    Fields,
    Result,
    as_lines,
    as_text,
    extend_persona,
    iter_files,
    judge_rubric,
    list_items,
    load_structured,
    persona_text,
    read_input_text,
    slug,
    unique_id,
)

TITLE = "Roark"
BASE_URL = "https://api.roark.ai"
ENV_KEYS = ("ROARK_API_BEARER_TOKEN", "ROARK_API_KEY")
FILE_HINT = "the Roark config directory (roark/), or one YAML file"

_PERSONA_TRAITS = (
    ("language", "language"), ("secondaryLanguage", "second language"),
    ("understoodLanguages", "also understands"), ("accent", "accent"),
    ("gender", "gender"), ("age", "age"), ("baseEmotion", "emotion"),
    ("speechPace", "speech pace"), ("speechClarity", "speech clarity"),
    ("hasDisfluencies", "disfluencies"), ("intentClarity", "intent clarity"),
    ("confirmationStyle", "confirmation style"),
    ("memoryReliability", "memory reliability"), ("responseTiming", "response timing"),
    ("interruption", "interruptions"), ("backgroundNoise", "background noise"),
)
_PERSONA_UNMAPPED = {
    "idleMessages": "idle prompts are a voice-runtime behaviour hotato's chat caller "
                    "does not model",
    "idleTimeoutSeconds": "idle prompts are a voice-runtime behaviour",
    "idleMessageMaxSpokenCount": "idle prompts are a voice-runtime behaviour",
    "idleMessageResetCountOnUserSpeechEnabled": "idle prompts are a voice-runtime behaviour",
}
#: Said word for word. A CUSTOMER_TURN only describes what the customer says
#: (the API spec's flow-step schema), so it is never spoken as written.
_VERBATIM_NODES = ("CUSTOMER_VERBATIM_TURN", "CUSTOMER_FIRST_MESSAGE")
_CUSTOMER_NODES = _VERBATIM_NODES + ("CUSTOMER_TURN",)
_AGENT_NODES = ("AGENT_TURN",)


class _Root:
    def __init__(self, base: Optional[str]):
        self.base = base

    def text(self, value: Any, notes: List[str]) -> str:
        """``file://x.md`` -> that file's text (relative to the config root)."""
        s = as_text(value)
        if not s.startswith("file://"):
            return s
        rel = s[len("file://"):]
        if self.base is None:
            notes.append(f"{s} is a file reference the API cannot resolve")
            return s
        path = os.path.normpath(os.path.join(self.base, rel))
        if os.path.commonpath([os.path.abspath(path), os.path.abspath(self.base)]) \
                != os.path.abspath(self.base):
            notes.append(f"{s} points outside the config directory; not read")
            return s
        try:
            return read_input_text(path).strip()
        except (OSError, ValueError):
            notes.append(f"{s} could not be read; the reference was kept as text")
            return s


def read_file(path: str) -> Dict[str, Any]:
    docs: List[Tuple[str, Any]] = []
    for p in iter_files(path, (".yaml", ".yml", ".json")):
        doc = load_structured(p)
        for d in doc if isinstance(doc, list) else [doc]:
            docs.append((p, d))
    base = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    # file:// references are relative to the config root: the directory that
    # holds prompts/ next to the resource folders.
    root = base
    if not os.path.isdir(os.path.join(root, "prompts")):
        parent = os.path.dirname(os.path.abspath(root))
        if os.path.isdir(os.path.join(parent, "prompts")):
            root = parent
    return {"base": root, "resources": docs}


def _paged(http, url: str, key: str, limit: int = 50) -> List[Any]:
    out: List[Any] = []
    after = None
    for _ in range(200):
        params = {"limit": str(limit)}
        if after:
            params["after"] = after
        data = http.get_json(f"{url}?{urlencode(params)}",
                             {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        out.extend(list_items(data))
        pag = data.get("pagination") if isinstance(data, dict) else None
        after = pag.get("nextCursor") if isinstance(pag, dict) and pag.get("hasMore") else None
        if not after:
            break
    return out


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> Dict[str, Any]:
    resources: List[Tuple[str, Any]] = []
    for kind, path in (("persona", "/v1/persona"), ("flow", "/v1/customer-flow"),
                       ("metric", "/v1/metric/definitions"),
                       ("simulationPlan", "/v1/simulation/plan")):
        items = _paged(http, base_url + path, key, 500 if kind == "metric" else 50)
        for item in items:
            if isinstance(item, dict):
                item = dict(item)
                item.setdefault("kind", kind)
                resources.append((base_url + path, item))
    if ids:
        wanted = set(ids)
        resources = [(s, r) for s, r in resources
                     if r.get("kind") != "flow" or as_text(r.get("id")) in wanted
                     or as_text(r.get("name")) in wanted]
    return {"base": None, "resources": resources}


def _persona(name: Any, personas: Dict[str, Dict[str, Any]], root: _Root,
             notes: List[str], extra: List[Dict[str, Any]], used: set) -> str:
    key = as_text(name)
    if not key:
        return ""
    p = personas.get(key)
    if p is None:
        notes.append(f"persona {key!r} is not in the import; edit the persona text")
        return f"Roark persona {key}"
    used.add(key)
    f = Fields(p, f"persona[{key}]")
    f.skip("kind", "name", "id", "createdAt", "updatedAt", "projectId")
    display = as_text(f.get("displayName", to="case.persona"))
    desc = f.get("description", to="case.persona")
    backstory = root.text(f.get("backstoryPrompt", to="case.persona"), notes)
    traits = [(label, f.get(k, to="case.persona")) for k, label in _PERSONA_TRAITS]
    props = f.get("properties", to="case.persona")
    if isinstance(props, dict):
        traits += [(str(k), v) for k, v in props.items()]
    for k, why in _PERSONA_UNMAPPED.items():
        if f.has(k) and f.obj.get(k) not in (None, "", []):
            f.note_unmapped(k, f.obj[k], why)
    text = persona_text(display or key, " ".join(x for x in (as_text(desc), backstory) if x),
                        traits)
    _, unm = f.finish()
    extra.extend(unm)
    return text


def _goal(prompt: str, opening: str) -> str:
    if opening:
        return (prompt + ("\n" if prompt else "") + f"Open the call with: \"{opening}\"").strip()
    return prompt


def convert(raw: Dict[str, Any], result: Result) -> None:
    root = _Root(raw.get("base"))
    by_kind: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for src, doc in raw.get("resources", []):
        if not isinstance(doc, dict):
            continue
        kind = as_text(doc.get("kind"))
        if not kind:
            result.unmapped_top.append({"field": src, "value": doc,
                                        "reason": "document has no kind"})
            continue
        by_kind.setdefault(kind, []).append((src, doc))
    personas = {as_text(d.get("name")): d for _, d in by_kind.get("persona", [])}
    used_personas: set = set()
    metric_names = {as_text(d.get(k)) for _, d in by_kind.get("metric", [])
                    for k in ("name", "slug", "id")} - {""}

    # plans: iterations per flow
    repeat_for: Dict[str, int] = {}
    for src, plan in by_kind.get("simulationPlan", []):
        f = Fields(plan, f"simulationPlan[{as_text(plan.get('name'))}]")
        f.skip("kind", "name", "id", "description", "createdAt", "updatedAt")
        iters = f.get("iterations", to="case.repeat")
        flows = f.get("flows") or []
        metrics = f.get("metrics") or []
        for m in metrics if isinstance(metrics, list) else []:
            if isinstance(m, dict):
                if m.get("minPassRate") is not None:
                    result.unmapped_top.append({
                        "field": f"{f.path}.metrics[{as_text(m.get('metric'))}].minPassRate",
                        "value": m["minPassRate"],
                        "reason": "hotato reports pass_rate per criterion; gate on it in CI"})
        names = [as_text(m.get("metric")) if isinstance(m, dict) else as_text(m)
                 for m in (metrics if isinstance(metrics, list) else [])]
        missing = [n for n in names if n not in metric_names]
        if len(missing) < len(names):
            f.mapped.append({"field": f"{f.path}.metrics", "to": "rubrics.json (by name)"})
        if missing:
            result.unmapped_top.append({
                "field": f"{f.path}.metrics", "value": missing,
                "reason": "no definition in the input (a Roark built-in, or a file left out): add "
                          "its `kind: metric` file, or judge the call with a hotato pack "
                          "(`hotato judge packs`)"})
        for fl in flows if isinstance(flows, list) else []:
            fname = as_text(fl.get("flow")) if isinstance(fl, dict) else as_text(fl)
            if isinstance(iters, int) and not isinstance(iters, bool):
                repeat_for[fname] = max(repeat_for.get(fname, 1), iters)
            if isinstance(fl, dict):
                for k in ("personaOverride", "system"):
                    if fl.get(k) not in (None, "", False):
                        result.unmapped_top.append({"field": f"{f.path}.flows[{fname}].{k}",
                                                    "value": fl[k],
                                                    "reason": "plan-level override with no "
                                                              "hotato equivalent"})
        if flows:
            f.mapped.append({"field": f"{f.path}.flows", "to": "case.repeat (per flow)"})
        result.unmapped_top.extend(f.finish()[1])

    for src, flow in by_kind.get("flow", []):
        _flow(flow, personas, root, result, used_personas, repeat_for)

    taken: set = set()
    for src, m in by_kind.get("metric", []):
        _metric(m, result, taken)

    for name, p in personas.items():
        if name not in used_personas:
            result.unmapped_top.append({"field": f"persona[{name}]", "value": p,
                                        "reason": "persona used by no flow in the import"})
    for kind, items in sorted(by_kind.items()):
        if kind in ("persona", "flow", "metric", "simulationPlan"):
            continue
        for src, doc in items:
            result.unmapped_top.append({
                "field": f"{kind}[{as_text(doc.get('name'))}]", "value": doc,
                "reason": f"kind {kind} configures Roark itself, not a test"})


def _first_path(graph: List[Any]) -> Tuple[List[Tuple[str, Dict[str, Any]]],
                                           List[Tuple[str, Dict[str, Any]]]]:
    """The script's steps in order, and the branches not taken, each with its
    place in the graph. A step goes on into its ``steps`` (more than one is a
    branch: the first is followed) or rejoins the step ``mergeIntoNodeIds``
    names (the flow-step schema in the Roark API spec)."""
    by_ref: Dict[str, Tuple[str, Dict[str, Any]]] = {}

    def index(nodes: Any, where: str) -> None:
        for i, n in enumerate(nodes if isinstance(nodes, list) else []):
            if isinstance(n, dict):
                for k in ("ref", "nodeId"):
                    if as_text(n.get(k)):
                        by_ref.setdefault(as_text(n[k]), (f"{where}[{i}]", n))
                index(n.get("steps"), f"{where}[{i}].steps")

    index(graph, "")
    path: List[Tuple[str, Dict[str, Any]]] = []
    other: List[Tuple[str, Dict[str, Any]]] = []
    seen: set = set()
    for i, top in enumerate(graph):
        at: Optional[Tuple[str, Dict[str, Any]]] = (f"[{i}]", top) if isinstance(top, dict) else None
        while at is not None and at[0] not in seen:
            where, node = at
            seen.add(where)
            path.append(at)
            steps = [(f"{where}.steps[{j}]", s) for j, s in enumerate(node.get("steps") or [])
                     if isinstance(s, dict)]
            other.extend(steps[1:])
            merges = node.get("mergeIntoNodeIds") or []
            at = steps[0] if steps else by_ref.get(as_text(merges[0])) if merges else None
    # a step the path rejoined is on the path, not a branch left out
    return path, [(w, n) for w, n in other if w not in seen]


def _flow(flow: Dict[str, Any], personas, root: _Root, result: Result, used: set,
          repeat_for: Dict[str, int]) -> None:
    name = as_text(flow.get("name")) or "flow"
    f = Fields(flow, f"flow[{name}]")
    f.skip("kind", "id", "agents", "createdAt", "updatedAt", "projectId")
    f.get("name", to="case.name")
    folder = as_text(f.get("folder", to="case.name (prefix)"))
    title = f"{folder}/{name}" if folder else name
    ftype = as_text(f.get("type")).lower()
    flow_exp = as_lines(f.get("expectations", to="case.success_criteria"))
    repeat = repeat_for.get(name) or repeat_for.get(as_text(flow.get("id")))
    for k in ("holdMode", "holdInstructions", "holdMaxSeconds"):
        if f.has(k):
            f.note_unmapped(k, flow[k], "hold behaviour is a voice-runtime setting")

    if ftype == "scripted" or f.has("graph"):
        notes: List[str] = []
        extra: List[Dict[str, Any]] = []
        graph = f.get("graph") or []
        says: List[str] = []
        agent_says: List[str] = []
        path, other = _first_path(graph if isinstance(graph, list) else [])
        for where, node in other:
            extra.append({"field": f"{f.path}.graph{where}", "value": node,
                          "reason": "another branch of the script: the test follows the first "
                                    "one; add this one as `branches` in the scenario file "
                                    "(docs/SIMULATE.md)"})
        for where, node in path:
            ntype = as_text(node.get("type")).upper()
            content = root.text(node.get("content"), notes)
            if ntype in _CUSTOMER_NODES and content:
                says.append(content if ntype in _VERBATIM_NODES else Described(content))
            elif ntype in _AGENT_NODES and content:
                agent_says.append(content)
            else:
                extra.append({"field": f"{f.path}.graph{where}",
                              "value": {k: v for k, v in node.items() if k != "steps"},
                              "reason": f"{ntype or 'untyped'} node: hotato's chat caller "
                                        "plays text turns only"})
        if graph:
            f.mapped.append({"field": f"{f.path}.graph", "to": "case.script + case.success_criteria"})
        for k in ("branchingMode", "adherence", "offScript"):
            if f.has(k):
                f.note_unmapped(k, flow[k], "script-following mode has no hotato equivalent")
        head = ("Take these turns in order:\n" if any(isinstance(s, Described) for s in says)
                else "Say these lines in order, one per turn:\n")
        goal = (head + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(says))) if says else ""
        criteria = flow_exp + [f"The agent covers: {a}" for a in agent_says]
        result.add_case(source_id=as_text(flow.get("id")) or name, name=title,
                        persona="A caller following a fixed script.", goal=goal,
                        success_criteria=criteria, script=says, repeat=repeat, fields=f,
                        extra_unmapped=extra, notes=notes)
        return

    happy = f.child("happyPath") if f.has("happyPath") else None
    edge_list = f.get("edgeCases") or []
    if edge_list:
        f.mapped.append({"field": f"{f.path}.edgeCases", "to": "one case each"})
    base_persona_name = None
    if happy is not None:
        notes, extra = [], []
        base_persona_name = happy.get("persona", to="case.persona")
        persona = _persona(base_persona_name, personas, root, notes, extra, used)
        env = as_text(happy.get("environment", to="case.persona"))
        if env:
            persona = extend_persona(persona, f" Environment: {env}.", [("environment", env)])
        prompt = root.text(happy.get("prompt", to="case.goal"), notes)
        opening = root.text(happy.get("openingLine", to="case.script"), notes)
        exp = as_lines(happy.get("expectations", to="case.success_criteria"))
        for k in ("holdMode", "holdInstructions", "holdMaxSeconds"):
            if happy.has(k):
                happy.note_unmapped(k, happy.obj[k], "hold behaviour is a voice-runtime setting")
        f.absorb(happy)
        result.add_case(source_id=as_text(flow.get("id")) or name, name=title,
                        persona=persona, goal=_goal(prompt, opening),
                        success_criteria=flow_exp + exp, script=[opening], repeat=repeat,
                        fields=f,
                        extra_unmapped=extra, notes=notes)
    else:
        result.unmapped_top.extend(f.finish()[1])
    for ei, edge in enumerate(edge_list if isinstance(edge_list, list) else []):
        ef = Fields(edge, f"flow[{name}].edgeCases[{ei}]")
        notes, extra = [], []
        ename = as_text(ef.get("name", to="case.name")) or f"edge case {ei + 1}"
        pname = ef.get("persona", to="case.persona") or base_persona_name
        persona = _persona(pname, personas, root, notes, extra, used)
        env = as_text(ef.get("environment", to="case.persona"))
        if env:
            persona = extend_persona(persona, f" Environment: {env}.", [("environment", env)])
        prompt = root.text(ef.get("prompt", to="case.goal"), notes)
        opening = root.text(ef.get("openingLine", to="case.script"), notes)
        exp = as_lines(ef.get("expectations", to="case.success_criteria"))
        include = ef.get("includeFlowExpectations", to="case.success_criteria")
        criteria = (flow_exp if include is not False else []) + exp
        for k in ("holdMode", "holdInstructions", "holdMaxSeconds"):
            if ef.has(k):
                ef.note_unmapped(k, edge[k], "hold behaviour is a voice-runtime setting")
        result.add_case(source_id=f"{as_text(flow.get('id')) or name}#{ename}",
                        name=f"{title} / {ename}", persona=persona,
                        goal=_goal(prompt, opening), success_criteria=criteria,
                        script=[opening],
                        repeat=repeat, fields=ef, extra_unmapped=extra, notes=notes)


def _metric(m: Dict[str, Any], result: Result, taken: set) -> None:
    name = as_text(m.get("name")) or as_text(m.get("slug")) or "metric"
    f = Fields(m, f"metric[{name}]")
    f.skip("kind", "id", "createdAt", "updatedAt", "projectId", "slug")
    calc = as_text(f.get("calculationType")).upper() or "LLM_JUDGE"
    if calc != "LLM_JUDGE":
        result.unmapped_top.append({
            "field": f.path, "value": m,
            "reason": f"{calc} metric: hotato has no {calc.lower().replace('_', ' ')} "
                      "scorer; HTTP checks map to a hotato custom metric plugin "
                      "(`hotato judge run --metrics`), thresholds to assert.v1 kinds"})
        return
    f.get("name", to="rubrics[].id")
    prompt = as_text(f.get("prompt", to="rubrics[].criterion"))
    if not prompt:
        result.unmapped_top.append({"field": f.path, "value": m,
                                    "reason": "LLM-judge metric with no prompt"})
        return
    display = as_text(f.get("displayName", to="rubrics[].criterion"))
    mtype = as_text(f.get("type", to="rubrics[].criterion")).upper()
    tl, fl = f.get("trueLabel", to="rubrics[].criterion"), f.get("falseLabel", to="rubrics[].criterion")
    criterion = prompt.replace("{{transcript}}", "the transcript").replace(
        "{{world_context}}", "the call context")
    if display:
        criterion = f"{display}: {criterion}"
    if tl or fl:
        criterion += f" (PASS = {as_text(tl) or 'true'}, FAIL = {as_text(fl) or 'false'})"
    if mtype and mtype != "BOOLEAN":
        for k in ("scaleMin", "scaleMax", "scaleLabels", "options", "maxSelections"):
            if f.has(k):
                f.note_unmapped(k, m[k], f"{mtype} scale: hotato rubrics are pass/fail")
        result.warnings.append(f"metric {name}: a {mtype} metric was written as a "
                               "pass/fail rubric; edit its criterion to state the pass bar")
    for k in ("scope", "participantRole", "contexts", "gradesShortCalls",
              "applicabilityCondition"):
        if f.has(k):
            f.note_unmapped(k, m[k], "judge scoping option with no rubric equivalent")
    rid = unique_id(slug(name), taken)
    mapped, unmapped = f.finish()
    result.add_rubric(judge_rubric(rid, criterion), name, mapped, unmapped)

"""Bluejay ("Bluejay as Code") to hotato.

Source format (https://docs.getbluejay.ai/bluejay-as-code/overview): one YAML
document with top-level lists ``agents``, ``simulations``, ``personas``,
``digital_humans`` and ``custom_metrics``; every entity carries a
``bluejay_as_code_id``. A digital human is the test: ``human_name``,
``description`` (who is calling and why), ``success_criteria``, the personas
it is played with (``persona_ids``) and the simulations it belongs to.

API (same page): ``GET https://api.getbluejay.ai/v1/bluejay-as-code/{root_type}/{root_id}``
with ``X-API-Key`` returns that YAML for a simulation, agent, digital human or
custom metric. There is no documented list call, so ``--api`` needs ``--id``
(``simulation:<id>`` by default type, or ``agent:<id>`` and so on).

Mapping: one hotato case per (digital human, persona) pair. Persona name,
role description, language, accent and gender become the case persona; the
digital human's description is the goal (it describes the caller, so the test
needs an opening line) and its success criteria the case's success criteria. Custom metrics become judge rubrics (``prompt`` is the
criterion). Agents are the system under test, not tests: their prompts are
listed as not mapped.
"""

from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import quote

from ._common import (
    Fields,
    ImportInputError,
    Result,
    as_lines,
    as_text,
    iter_files,
    judge_rubric,
    load_structured,
    parse_yaml_text,
    persona_text,
    slug,
    unique_id,
)

TITLE = "Bluejay"
BASE_URL = "https://api.getbluejay.ai"
ENV_KEYS = ("BLUEJAY_API_KEY",)
FILE_HINT = "a Bluejay as Code YAML file, or a directory of them"
#: The root types as Bluejay's page spells them; an underscore is accepted too.
_ROOT_TYPES = ("simulation", "agent", "digital-human", "custom-metric")
_LISTS = ("agents", "simulations", "personas", "digital_humans", "custom_metrics")


def read_file(path: str) -> List[Any]:
    return [load_structured(p) for p in iter_files(path, (".yaml", ".yml", ".json"))]


def fetch(key: str, ids: List[str], http, *, base_url: str = BASE_URL) -> List[Any]:
    if not ids:
        raise ImportInputError(
            "Bluejay documents no list call for Bluejay as Code; pass --id "
            "<simulation id> (or agent:<id>, digital-human:<id>, custom-metric:<id>)")
    docs = []
    for ident in ids:
        root_type, _, root_id = ident.partition(":") if ":" in ident else ("simulation", "", ident)
        root_type = root_type.replace("_", "-")
        if root_type not in _ROOT_TYPES or not root_id:
            raise ImportInputError(f"--id {ident!r}: use <id> or <type>:<id> with type one "
                                   f"of {', '.join(_ROOT_TYPES)}")
        url = (f"{base_url}/v1/bluejay-as-code/{root_type}/"
               f"{quote(root_id, safe='')}")
        text = http.get_text(url, {"X-API-Key": key, "Accept": "application/yaml"})
        docs.append(parse_yaml_text(text, url))
    return docs


def _bundles(raw: Any) -> List[Dict[str, Any]]:
    out = []
    for doc in raw if isinstance(raw, list) else [raw]:
        if isinstance(doc, list):
            out.extend(_bundles(doc))
        elif isinstance(doc, dict):
            out.append(doc)
    return out


def _merge(bundles: List[Dict[str, Any]], result: Result) -> Dict[str, List[Dict[str, Any]]]:
    """Several pulls can repeat an entity; keep the first by its as-code id."""
    merged: Dict[str, List[Dict[str, Any]]] = {k: [] for k in _LISTS}
    seen: Dict[str, set] = {k: set() for k in _LISTS}
    for bi, b in enumerate(bundles):
        for key, val in b.items():
            if key not in _LISTS:
                result.unmapped_top.append({"field": f"bundle[{bi}].{key}", "value": val,
                                            "reason": "unknown top-level key"})
                continue
            for item in val if isinstance(val, list) else []:
                if not isinstance(item, dict):
                    continue
                bid = as_text(item.get("bluejay_as_code_id")) or f"{key}-{len(merged[key])}"
                if bid in seen[key]:
                    continue
                seen[key].add(bid)
                merged[key].append(item)
    return merged


_PERSONA_TRAITS = (("language", "language"), ("accent", "accent"), ("gender", "gender"))


def convert(raw: Any, result: Result) -> None:
    data = _merge(_bundles(raw), result)
    if not any(data.values()):
        raise ImportInputError("no Bluejay as Code entities (agents, simulations, personas, "
                               "digital_humans, custom_metrics) found")
    personas = {as_text(p.get("bluejay_as_code_id")): p for p in data["personas"]}
    used_personas: set = set()
    sims = {as_text(s.get("bluejay_as_code_id")): s for s in data["simulations"]}
    sim_fields: Dict[str, Fields] = {}
    for i, s in enumerate(data["simulations"]):
        f = Fields(s, f"simulations[{i}]")
        f.skip("bluejay_as_code_id")
        f.get("name", to="case.name (prefix)")
        sim_fields[as_text(s.get("bluejay_as_code_id"))] = f

    for i, dh in enumerate(data["digital_humans"]):
        f = Fields(dh, f"digital_humans[{i}]")
        f.skip("bluejay_as_code_id")
        name = as_text(f.get("human_name", to="case.name")) or f"digital human {i + 1}"
        goal = as_text(f.get("description", to="case.goal"))
        criteria = as_lines(f.get("success_criteria", to="case.success_criteria"))
        sim_ids = f.get("simulations") or []
        sim_names = [as_text(sims[s].get("name")) for s in sim_ids if s in sims]
        if sim_ids:
            f.mapped.append({"field": f"{f.path}.simulations", "to": "case.name (prefix)"})
        prefix = (" / ".join(n for n in sim_names if n) + " / ") if sim_names else ""
        pids = f.get("persona_ids") or []
        if pids:
            f.mapped.append({"field": f"{f.path}.persona_ids", "to": "case.persona"})
        targets = pids if isinstance(pids, list) and pids else [None]
        for pid in targets:
            notes: List[str] = []
            extra: List[Dict[str, Any]] = []
            persona = ""
            pname = ""
            if pid is not None:
                p = personas.get(as_text(pid))
                if p is None:
                    persona = f"Bluejay persona {pid}"
                    notes.append(f"persona {pid} is not in the export (a workspace persona); "
                                 "edit the persona text")
                else:
                    used_personas.add(as_text(pid))
                    pf = Fields(p, f"personas[{as_text(pid)}]")
                    pf.skip("bluejay_as_code_id")
                    pname = as_text(pf.get("name", to="case.persona"))
                    desc = pf.get("role_description", to="case.persona")
                    traits = [(label, pf.get(key, to="case.persona"))
                              for key, label in _PERSONA_TRAITS]
                    persona = persona_text(pname, desc, traits)
                    _, punm = pf.finish()
                    extra.extend(punm)
                    for m in pf.mapped:
                        if m not in f.mapped:
                            f.mapped.append(m)
            case_name = prefix + name + (f" ({pname})" if pname and len(targets) > 1 else "")
            result.add_case(
                source_id=as_text(dh.get("bluejay_as_code_id")) or f"digital_humans[{i}]",
                name=case_name, persona=persona, goal=goal, success_criteria=criteria,
                fields=f if pid == targets[-1] else None, extra_unmapped=extra, notes=notes)

    for pid, p in personas.items():
        if pid not in used_personas:
            result.unmapped_top.append({
                "field": f"personas[{pid}]", "value": p,
                "reason": "persona used by no digital human in the export, so no test "
                          "carries it"})

    taken: set = set()
    for i, m in enumerate(data["custom_metrics"]):
        f = Fields(m, f"custom_metrics[{i}]")
        f.skip("bluejay_as_code_id")
        name = as_text(f.get("name", to="rubrics[].id"))
        prompt = as_text(f.get("prompt", to="rubrics[].criterion"))
        if not prompt:
            _, unm = f.finish()
            result.unmapped_top.append({"field": f.path, "value": m,
                                        "reason": "custom metric with no prompt"})
            continue
        rid = unique_id(slug(name or f"metric-{i + 1}"), taken)
        mapped, unmapped = f.finish()
        result.add_rubric(judge_rubric(rid, prompt), as_text(m.get("bluejay_as_code_id")),
                          mapped, unmapped)

    for i, a in enumerate(data["agents"]):
        f = Fields(a, f"agents[{i}]")
        f.skip("bluejay_as_code_id", "simulations", "name")
        if a.get("system_prompt"):
            f.note_unmapped("system_prompt", a["system_prompt"],
                            "the agent under test, not a test; point `hotato simulate "
                            "--chat URL` at the running agent")
        result.unmapped_top.extend(f.finish()[1])
    for f in sim_fields.values():
        result.unmapped_top.extend(f.finish()[1])

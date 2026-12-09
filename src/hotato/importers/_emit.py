"""Write one import as the files today's commands run.

Each imported test becomes:

* ``scenarios/NNN-<name>.scenario.json``: a ``hotato.scenario.v1`` scripted
  caller (``hotato simulate``; ``--chat URL`` drives your agent with it). The
  caller's lines come from the source's scripted turns, or its goal as the
  opening line. ``{{name}}`` placeholders become scenario variables.
  Expected tool calls become the scenario's ``agent_mock`` (the mock agent the
  offline ``hotato suite run`` plays).
* ``tests/NNN-<name>.test.json``: a ``hotato.conversation-test.v1`` that
  points at the scenario, with expected tool calls as deterministic
  ``tool_call`` checks and success criteria / forbidden behaviours as
  model-judged rubrics (``hotato suite run suite.json``).
* ``checks/NNN-<name>.rubrics.json``: the same rubrics as a rubrics file, to
  score a live transcript (``hotato judge run --rubrics``).
* ``personas/<name>.json``: a ``hotato persona build`` file when the source
  persona names an accent, language, emotion, pace, interruption style or
  background noise hotato can render (``hotato simulate --persona``).

Vendor-level checks go to ``assertions.json`` (``hotato judge assert``) and
``rubrics.json`` (``hotato judge run``). A test with no success condition is
written under ``incomplete/`` with the reason. ``import-report.json`` lists
every mapped field, every unmapped field with its value and reason, and the
files each test became. Every file is validated with hotato's own validators
before it is written. Unmapped values that hold a credential or a webhook URL
(a Slack incoming webhook, an API key, a bearer token) are masked in the
report, because hotato-tests/ is a folder people commit.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from ._common import ImportInputError, PersonaText, Result, as_text, slug, unique_id

REPORT_KIND = "hotato.import-report"
REPORT_VERSION = 1
AGENT_ID = "agent-under-test"

_SAY_MANY = "Say these lines in order, one per turn:\n"
_SAY_ONE = re.compile(r'^Say: "(.*)"$', re.S)
_NUMBERED = re.compile(r"^\d+\.\s+")
_REPLAY = "Replay the caller's side of this conversation, turn by turn:\n"
_CALLER_TURN = re.compile(r"^\s*(?:user|caller|customer|human)\s*:\s*(.+)$", re.I | re.M)
_OPENER = re.compile(r'(?:^|\n)Open the call with: "(.*)"$', re.S)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOUBLE_REF = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
_SINGLE_REF = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: What each intermediate case field became, for the report's "to" column.
_RETARGET = (
    ("case.success_criteria", "test rubric lane + checks/*.rubrics.json"),
    ("case.expected_tool_calls", "test tool_call checks + scenario agent_mock.tools"),
    ("case.forbidden", "test rubric lane (never) + checks/*.rubrics.json"),
    ("case.variables", "scenario variables + test caller.facts"),
    ("case.persona", "test caller.persona + personas/*.json"),
    ("case.repeat", "scenario variation_matrix.repetitions + test repetitions"),
    ("case.goal", "scenario caller.script + test caller.goal"),
    ("case.name", "test and scenario name"),
)


# =========================================================================
# Caller script
# =========================================================================

def caller_lines(goal: str) -> Tuple[List[str], bool]:
    """The scripted caller's lines from a case goal, and whether the source
    scripted them (``False``: the goal is a description, said as the opener).
    Scripted turns, a replayed transcript's caller turns, a single line to say
    and an opening line are the source's own words."""
    if goal.startswith(_SAY_MANY):
        lines = [_NUMBERED.sub("", ln).strip() for ln in goal[len(_SAY_MANY):].split("\n")]
        lines = [ln for ln in lines if ln]
        if lines:
            return lines, True
    if goal.startswith(_REPLAY):
        lines = [m.group(1).strip() for m in _CALLER_TURN.finditer(goal[len(_REPLAY):])]
        lines = [ln for ln in lines if ln]
        if lines:
            return lines, True
    m = _SAY_ONE.match(goal.strip())
    if m and m.group(1).strip():
        return [m.group(1).strip()], True
    m = _OPENER.search(goal.strip())
    if m and m.group(1).strip():
        return [m.group(1).strip()], True
    return [goal.strip()], False


def _template(text: str, values: Dict[str, str], used: Dict[str, str]) -> str:
    """``{{name}}`` -> a scenario ``{name}`` variable (or the literal value when
    the name is not an identifier); any other ``{word}`` is not a variable here,
    so it is written as ``(word)`` and the scenario never refuses it."""
    held: List[str] = []

    def hold(m: "re.Match[str]") -> str:
        name = m.group(1)
        value = values.get(name, f"<{name}>")
        if _IDENT.match(name):
            used[name] = value
            held.append("{" + name + "}")
        else:
            held.append(value)
        return f"\x00{len(held) - 1}\x00"

    out = _DOUBLE_REF.sub(hold, text)
    out = _SINGLE_REF.sub(lambda m: "(" + m.group(1) + ")", out)
    return re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], out)


# =========================================================================
# Personas
# =========================================================================

_ACCENTS = {
    "british": "british", "gb": "british", "uk": "british", "en-gb": "british",
    "english uk": "british", "american": "american", "us": "american", "usa": "american",
    "en-us": "american", "general american": "general-american", "scottish": "scottish",
    "northern english": "northern-english", "received pronunciation": "received-pronunciation",
    "rp": "received-pronunciation", "french": "french-accented-english",
    "spanish": "spanish-accented-english",
}
_LANGUAGES = {
    "es": "es-ES", "spanish": "es-ES", "fr": "fr-FR", "french": "fr-FR", "it": "it-IT",
    "italian": "it-IT", "ja": "ja-JP", "japanese": "ja-JP", "pt": "pt-BR",
    "portuguese": "pt-BR", "zh": "zh-CN", "chinese": "zh-CN", "mandarin": "zh-CN",
    "hi": "hi-IN", "hindi": "hi-IN",
}
_BACKGROUNDS = (
    (("coffee", "cafe", "restaurant", "bar"), "cafe"),
    (("call cent", "call-cent", "contact cent"), "call-centre"),
    (("office",), "office"),
    (("street", "traffic", "outdoor", "city"), "street"),
    (("car", "vehicle", "driving"), "car"),
    (("crowd", "party", "airport", "station", "mall"), "crowd"),
    (("wind",), "wind"),
    (("quiet", "silent", "none", "no noise"), "quiet"),
)


def _norm(value: Any) -> str:
    return re.sub(r"[\s_]+", " ", as_text(value).strip().lower())


def persona_spec(persona: PersonaText) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """``build_persona`` keyword arguments from a source persona's labelled
    traits, the traits used, and the traits kept as text only."""
    from ..sim import persona as P

    kwargs: Dict[str, Any] = {}
    used: List[str] = []
    text_only: List[str] = []
    for label, value in persona.traits:
        key, val = label.lower(), _norm(value)
        hit = None
        if key == "accent":
            hit = _ACCENTS.get(val) or (val.replace(" ", "-") if val.replace(" ", "-")
                                        in P.accents() else None)
            if hit:
                kwargs["accent"] = hit
        elif key == "language":
            locale = next((loc for loc in P.languages() if loc.lower() == val), None)
            hit = locale or _LANGUAGES.get(val) or _LANGUAGES.get(val.split("-")[0])
            if hit and not hit.startswith("en"):
                kwargs["language"] = hit
            elif val.startswith("en") or val == "english":
                hit = "default"  # English is the default voice; nothing to set
        elif key == "emotion":
            hit = next((e for e in P.EMOTIONS if e in val), None)
            if hit:
                kwargs["emotion"] = hit
        elif key in ("speech pace", "pace", "speed"):
            if any(w in val for w in ("fast", "quick", "rapid")):
                hit, kwargs["rate"] = "fast", 1.2
            elif "slow" in val:
                hit, kwargs["rate"] = "slow", 0.85
        elif key in ("interruptions", "interruption"):
            if isinstance(value, bool):
                hit = "occasional" if value else "none"
            elif any(w in val for w in ("frequent", "often", "high", "always")):
                hit = "frequent"
            elif any(w in val for w in ("occasional", "sometimes", "medium", "low", "true")):
                hit = "occasional"
            elif any(w in val for w in ("none", "never", "false")):
                hit = "none"
            if hit:
                kwargs["interruption"] = hit
        elif key in ("background noise", "environment", "background"):
            hit = next((bg for words, bg in _BACKGROUNDS if any(w in val for w in words)), None)
            if hit:
                kwargs["background"] = hit
        (used if hit else text_only).append(f"{label}: {as_text(value)}")
    return kwargs, used, text_only


# =========================================================================
# Building the documents
# =========================================================================

def _rubric_items(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = []
    for i, text in enumerate(case.get("success_criteria") or [], start=1):
        items.append({"id": f"criterion-{i}", "kind": "judge_rubric", "criterion": text,
                      "dimension": "outcome", "evidence": ["transcript"]})
    for i, text in enumerate(case.get("forbidden") or [], start=1):
        items.append({"id": f"never-{i}", "kind": "judge_rubric",
                      "criterion": ("The agent never does this: " + text.rstrip(".")
                                    + ". Pass when it does not; fail when it does."),
                      "dimension": "policy", "evidence": ["transcript"]})
    return items


def _tool_calls(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for item in case.get("expected_tool_calls") or []:
        if isinstance(item, str):
            out.append({"name": item, "arguments": {}})
        else:
            out.append({"name": item["name"], "arguments": dict(item.get("arguments") or {})})
    return out


def build_documents(case: Dict[str, Any], stem: str, notes: List[str]
                    ) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """The scenario, conversation-test and rubric objects for one case."""
    variables = {k: str(v) for k, v in (case.get("variables") or {}).items()}
    lines, scripted = caller_lines(case["goal"])
    if not scripted:
        notes.append("the source describes the caller's goal, not its words: the scripted "
                     "caller says the goal as its opening line; edit caller.script")
    used: Dict[str, str] = {}
    script = [{"say": _template(ln, variables, used)} for ln in lines]
    unsaid = sorted(k for k in variables if k not in used)
    if unsaid:
        notes.append("variables the caller never says are kept as the test's caller.facts, "
                     "not scenario facts (a scenario fact must be stated by the caller): "
                     + ", ".join(unsaid))
    tools = _tool_calls(case)
    repeat = case.get("repeat") or 1

    scenario: Dict[str, Any] = {
        "kind": "hotato.scenario", "version": 1, "id": stem, "seed": 0,
        "goal": {"type": "imported", "target": case["goal"]},
        "facts": {},
        "caller": {"script": script, "behavior": {"backchannels": {"probability": 0.0}}},
    }
    if used:
        scenario["variables"] = {k: [v] for k, v in used.items()}
    if repeat > 1:
        scenario["variation_matrix"] = {"repetitions": repeat}
    if tools:
        scenario["agent_mock"] = {"tools": [
            {"name": t["name"], "arguments": t["arguments"], "result": {}} for t in tools]}

    deterministic = []
    taken: set = set()
    for t in tools:
        aid = unique_id("tool-" + slug(t["name"], "call"), taken)
        item: Dict[str, Any] = {"id": aid, "kind": "tool_call", "name": t["name"],
                                "dimension": "outcome"}
        if t["arguments"]:
            item["args_subset"] = t["arguments"]
        deterministic.append(item)
    rubrics = _rubric_items(case)
    test: Dict[str, Any] = {
        "kind": "hotato.conversation-test", "version": 1, "id": stem, "agent": AGENT_ID,
        "scenario": f"../scenarios/{stem}.scenario.json",
        "caller": {"persona": case["persona"], "goal": case["goal"], "facts": variables},
        "assertions": {"deterministic": deterministic, "rubric": rubrics},
        "repetitions": repeat,
        "success": {"required": ["all_deterministic_assertions_pass", "no_rubric_failure"]},
    }
    return scenario, test, rubrics


def validate_documents(scenario: Dict[str, Any], test: Dict[str, Any],
                       rubrics: List[Dict[str, Any]]) -> None:
    """Run hotato's own validators; a ``ValueError`` means the case is incomplete."""
    from .. import conversation_test as CT
    from .. import scenario as SCN
    from ..assert_ import validate_assertions_doc
    from ..rubric import validate_rubric_object

    SCN.validate_scenario_doc(_copy(scenario))
    CT.validate_conversation_test_doc(_copy(test))
    if test["assertions"]["deterministic"]:
        validate_assertions_doc(_copy({"version": 1,
                                       "assertions": test["assertions"]["deterministic"]}))
    for r in rubrics:
        validate_rubric_object(_copy(r))


def _copy(doc: Any) -> Any:
    return json.loads(json.dumps(doc))


# =========================================================================
# Writing
# =========================================================================

_SUBDIRS = ("scenarios", "tests", "checks", "personas", "incomplete")
_OWNED = re.compile(r"^[a-z0-9][a-z0-9-]*(\.scenario|\.test|\.rubrics)?\.json$")
_OWNED_TOP = ("assertions.json", "rubrics.json", "suite.json", "import-report.json")


def _prepare_out(out_dir: str, force: bool) -> None:
    if os.path.isdir(out_dir) and os.listdir(out_dir):
        if not force:
            raise ImportInputError(f"{out_dir} already holds files; pass --force to "
                                   "overwrite, or pick another --out")
        for sub in _SUBDIRS:
            d = os.path.join(out_dir, sub)
            if os.path.isdir(d):
                for name in os.listdir(d):
                    if _OWNED.match(name) and os.path.isfile(os.path.join(d, name)):
                        os.remove(os.path.join(d, name))
        for name in _OWNED_TOP:
            p = os.path.join(out_dir, name)
            if os.path.isfile(p):
                os.remove(p)
    os.makedirs(out_dir, exist_ok=True)


def _write(path: str, doc: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _retarget(to: str) -> str:
    for prefix, new in _RETARGET:
        if to.startswith(prefix):
            return new + to[len(prefix):]
    return to


def _split_mapped(entry: Dict[str, Any]) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]]]:
    """The case's mapped rows in today's file terms; a field that only fed a
    turn cap moves to unmapped (a scenario's turns are its script)."""
    mapped, unmapped = [], list(entry["unmapped"])
    for m in entry["mapped"]:
        if m["to"].startswith("case.max_turns"):
            unmapped.append({"field": m["field"], "value": entry["case"].get("max_turns"),
                             "reason": "a scenario's turn count is its caller script; "
                                       "scenario.v1 has no turn cap"})
        else:
            mapped.append({"field": m["field"], "to": _retarget(m["to"])})
    return mapped, unmapped


def _persona_file(entry: Dict[str, Any], out_dir: str, written: Dict[str, str],
                  taken: set, notes: List[str]) -> Optional[str]:
    from ..sim import persona as P

    src = entry.get("persona")
    if not isinstance(src, PersonaText) or not src.traits:
        return None
    kwargs, used, text_only = persona_spec(src)
    if not kwargs:
        notes.append("no persona trait has a hotato voice setting; the persona stays as "
                     "text in the test's caller.persona")
        return None
    name = slug(src.persona_name or entry["case"]["name"], "caller")
    doc = P.build_persona(name, **kwargs)
    key = json.dumps(doc, sort_keys=True)
    if key not in written:
        path = os.path.join(out_dir, "personas", unique_id(name, taken) + ".json")
        _write(path, doc)
        written[key] = path
    if text_only:
        notes.append("persona traits kept as text only: " + "; ".join(text_only))
    return written[key]


def validate_and_write(result: Result, out_dir: str, *, force: bool = False) -> Dict[str, Any]:
    """Validate every object with hotato's own validators, write the files,
    and return the report document (also written as import-report.json)."""
    from .. import sim_test
    from ..assert_ import validate_assertions_doc
    from ..rubric import validate_rubric_object

    _prepare_out(out_dir, force)
    report_cases = []
    names_taken: set = set()
    persona_paths: Dict[str, str] = {}
    persona_names: set = set()
    suite_tests: List[str] = []
    n_ok = n_incomplete = 0
    for idx, entry in enumerate(result.cases, start=1):
        case = entry["case"]
        base = slug(case["name"])
        stem = f"{idx:03d}-{unique_id(base, names_taken)}"
        notes = list(entry["notes"])
        mapped, unmapped = _split_mapped(entry)
        row: Dict[str, Any] = {"source_id": entry["source_id"], "name": case["name"],
                               "mapped": mapped, "unmapped": unmapped, "notes": notes}
        try:
            sim_test.parse_case(_copy(case), stem, default_name=base)
            scenario, test, rubrics = build_documents(case, stem, notes)
            validate_documents(scenario, test, rubrics)
        except ValueError as exc:
            reason = str(exc).split(": ", 1)[-1]
            path = os.path.join(out_dir, "incomplete", stem + ".json")
            _write(path, {"reason": reason, "draft_case": case})
            row.update(status="incomplete", reason=reason, files={"incomplete": path})
            n_incomplete += 1
            report_cases.append(row)
            continue
        files: Dict[str, Optional[str]] = {
            "scenario": os.path.join(out_dir, "scenarios", stem + ".scenario.json"),
            "test": os.path.join(out_dir, "tests", stem + ".test.json"),
        }
        _write(files["scenario"], scenario)
        _write(files["test"], test)
        if rubrics:
            files["rubrics"] = os.path.join(out_dir, "checks", stem + ".rubrics.json")
            _write(files["rubrics"], {"version": 1, "rubrics": rubrics})
        persona = _persona_file(entry, out_dir, persona_paths, persona_names, notes)
        if persona:
            files["persona"] = persona
        suite_tests.append(f"tests/{stem}.test.json")
        row.update(status="written", files=files)
        n_ok += 1
        report_cases.append(row)

    suite_path = None
    if suite_tests:
        suite_path = os.path.join(out_dir, "suite.json")
        _write(suite_path, {"kind": "hotato.suite", "version": 1,
                            "suite_id": f"{result.vendor}-import",
                            "name": f"Tests imported from {result.vendor}",
                            "tests": suite_tests})

    assertions_path = None
    if result.assertions:
        doc = {"version": 1, "assertions": result.assertions}
        validate_assertions_doc(_copy(doc))
        assertions_path = os.path.join(out_dir, "assertions.json")
        _write(assertions_path, doc)

    rubrics_path = None
    report_rubrics = []
    if result.rubrics:
        objs = []
        for r in result.rubrics:
            validate_rubric_object(_copy(r["rubric"]))
            objs.append(r["rubric"])
            report_rubrics.append({"source_id": r["source_id"], "id": r["rubric"]["id"],
                                   "mapped": r["mapped"], "unmapped": r["unmapped"]})
        rubrics_path = os.path.join(out_dir, "rubrics.json")
        _write(rubrics_path, {"version": 1, "rubrics": objs})

    unmapped_fields: Dict[str, int] = {}
    for row in report_cases + report_rubrics:
        for u in row["unmapped"]:
            key = _norm_field(u["field"])
            unmapped_fields[key] = unmapped_fields.get(key, 0) + 1
    for u in result.unmapped_top:
        key = _norm_field(u["field"])
        unmapped_fields[key] = unmapped_fields.get(key, 0) + 1
    mapped_fields: Dict[str, str] = {}
    for row in report_cases + report_rubrics:
        for m in row["mapped"]:
            mapped_fields.setdefault(_norm_field(m["field"]), m["to"])

    report = {
        "kind": REPORT_KIND, "version": REPORT_VERSION,
        "vendor": result.vendor, "source": result.source, "out": out_dir,
        "summary": {
            "tests": len(result.cases), "tests_written": n_ok,
            "tests_incomplete": n_incomplete,
            "personas": len(persona_paths),
            "assertions": len(result.assertions), "rubrics": len(result.rubrics),
            "fields_mapped": len(mapped_fields),
            "fields_unmapped": len(unmapped_fields),
        },
        "mapped_fields": dict(sorted(mapped_fields.items())),
        "unmapped_fields": dict(sorted(unmapped_fields.items())),
        "ignored_fields": sorted(set(result.ignored)),
        "cases": report_cases,
        "rubrics": report_rubrics,
        "unmapped": result.unmapped_top,
        "warnings": result.warnings,
        "files": {"suite": suite_path, "scenarios": os.path.join(out_dir, "scenarios"),
                  "tests": os.path.join(out_dir, "tests"),
                  "personas": sorted(persona_paths.values()),
                  "assertions": assertions_path, "rubrics": rubrics_path},
    }
    report["unmapped"] = _redact_report_values(report["unmapped"])
    report["cases"] = _redact_report_values(report["cases"])
    report_path = os.path.join(out_dir, "import-report.json")
    _write(report_path, report)
    report["files"]["report"] = report_path
    return report


SECRET_MASK = "REDACTED (credential or webhook; see the source export)"
_SECRET_WORDS = ("webhook", "secret", "password", "passwd", "apikey", "token", "credential",
                 "authorization", "bearer", "cookie", "signingkey", "privatekey", "accesskey")
_SECRET_VALUE = re.compile(
    r"(?i)^(sk-|sk_|pk_|rk_|ghp_|gho_|ghs_|github_pat_|xox[abpors]-|AKIA|eyJ[A-Za-z0-9_-]{10,}\.)"
    r"|hooks\.slack\.com/|discord(app)?\.com/api/webhooks/|outlook\.office\.com/webhook"
    r"|[?&](key|api_key|apikey|token|access_token|secret|sig|signature)=[^&\s]+"
    r"|^\s*bearer\s+\S+")


def _names_secret(name: str) -> bool:
    flat = re.sub(r"[^a-z0-9]", "", name.lower())
    return any(w in flat for w in _SECRET_WORDS) or bool(re.search(r"(?i)(^|[^a-z])(api)?key$", name))


def _mask_all(value: Any) -> Any:
    if isinstance(value, str):
        return SECRET_MASK if value else value
    if isinstance(value, list):
        return [_mask_all(v) for v in value]
    if isinstance(value, dict):
        return {k: _mask_all(v) for k, v in value.items()}
    return value


def _redact_report_values(value: Any, name: str = "") -> Any:
    """Mask strings under a field whose name names a credential or webhook, and
    any string that looks like one wherever it sits. An unmapped entry
    {"field": "suite[].slackWebhookUrl", "value": ...} is judged by its field."""
    if name and _names_secret(name):
        return _mask_all(value)
    if isinstance(value, str):
        return SECRET_MASK if _SECRET_VALUE.search(value) else value
    if isinstance(value, list):
        return [_redact_report_values(v, name) for v in value]
    if isinstance(value, dict):
        field = value.get("field") if isinstance(value.get("field"), str) else ""
        out = {}
        for k, v in value.items():
            if k == "field":
                out[k] = v
            elif k == "value" and field:
                out[k] = _redact_report_values(v, field.rsplit(".", 1)[-1])
            else:
                out[k] = _redact_report_values(v, k)
        return out
    return value


def _norm_field(path: str) -> str:
    """``flow[rebook].happyPath.persona`` -> ``flow[].happyPath.persona``: the
    summary counts a field once across every test that has it."""
    return re.sub(r"\[[^\]]*\]", "[]", path)


def render_summary(report: Dict[str, Any]) -> str:
    s = report["summary"]
    out = report["out"]
    files = report["files"]
    lines = [f"imported {s['tests']} test(s) from {report['vendor']} ({report['source']})"]
    if s["tests_written"]:
        lines.append(f"  {s['tests_written']} scenario(s) in {os.path.join(out, 'scenarios')}/ "
                     f"and test(s) in {os.path.join(out, 'tests')}/, listed in {files['suite']}")
    if s["tests_incomplete"]:
        lines.append(f"  {s['tests_incomplete']} incomplete (no success condition in the "
                     f"source): {os.path.join(out, 'incomplete')}/")
    if s["personas"]:
        lines.append(f"  {s['personas']} persona file(s) in {os.path.join(out, 'personas')}/")
    if s["assertions"]:
        lines.append(f"  {s['assertions']} deterministic check(s) in {files['assertions']}")
    if s["rubrics"]:
        lines.append(f"  {s['rubrics']} judge rubric(s) in {files['rubrics']}")
    lines.append(f"mapped {s['fields_mapped']} source field(s):")
    for field, to in report["mapped_fields"].items():
        lines.append(f"  {field} -> {to}")
    if report["unmapped_fields"]:
        lines.append(f"NOT mapped ({s['fields_unmapped']} source field(s); values in "
                     "import-report.json):")
        for field, count in report["unmapped_fields"].items():
            lines.append(f"  {field} ({count}x)")
    else:
        lines.append("every source field was mapped or is bookkeeping (ids, timestamps)")
    for w in report["warnings"]:
        lines.append(f"note: {w}")
    lines.append(f"report: {os.path.join(out, 'import-report.json')}")
    if s["tests_written"]:
        first = next(c for c in report["cases"] if c["status"] == "written")["files"]
        lines.append("next:")
        lines.append(f"  hotato suite run {files['suite']} --agent my-agent --no-registry")
        lines.append(f"  hotato simulate {first['scenario']} --chat http://127.0.0.1:8080/chat "
                     "--out sim")
        if first.get("rubrics"):
            lines.append(f"  hotato judge run --rubrics {first['rubrics']} "
                         "--transcript sim/chat-transcript.json")
    elif files["rubrics"]:
        lines.append(f"next: hotato judge run --rubrics {files['rubrics']} --transcript CALL.json")
    return "\n".join(lines) + "\n"

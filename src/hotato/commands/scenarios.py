"""``hotato scenario``, ``hotato generate`` and ``hotato suite``: write scenario
suites (from a prompt, a sentence, call transcripts or a CSV/JSONL table) and run
a suite of conversation-tests offline.

The engines are ``scenario_gen``, ``prompt2tests``, ``scenario_llm`` and
``suite_run``; this module only parses arguments and prints. Imports at the top
stay standard library, so ``hotato --help`` stays fast.
"""

from __future__ import annotations

import argparse
import os
import sys

from .._advice import quote_path
from . import Command

_EXIT = (
    "Exit codes: 0 done / no check failed; 1 a test failed (suite run); "
    "2 unusable input, no check scored (suite run), or no local model reachable when one is "
    "needed."
)


def _fmt(p) -> None:
    p.add_argument("--format", default="text", choices=["text", "json"],
                   help="output format (default text)")


def _record(kind: str, label: str, payload: dict, ok: bool) -> None:
    """Write one run and its result to the shared local store. A store that
    cannot be opened or written warns on stderr and never changes the exit code."""
    try:
        from .. import store
        with store.open_store() as db:
            run = db.start_run(kind, label=label)
            db.add_result(run, None, payload, kind=kind, ok=ok)
            db.finish_run(run, "done" if ok else "failed")
    except Exception as exc:  # sqlite3.Error, OSError, ValueError: never fail the command
        print(f"warning: could not record the {kind} run in the results store: {exc}",
              file=sys.stderr)


def _record_suite(suite, mode: str, paths) -> None:
    _record("generate", mode, {
        "mode": mode, "source": suite.get("source"), "model": suite.get("model"),
        "scenarios": [i["case"]["name"] for i in suite["scenarios"]],
        "evaluators": [e["key"] for e in suite["evaluators"]], "paths": paths}, True)


# --- scenario -----------------------------------------------------------------

def _scenario_configure(p: argparse.ArgumentParser) -> None:
    sub = p.add_subparsers(dest="scenario_command", required=True,
                           metavar="init|generate|validate")
    si = sub.add_parser("init", help="write a starter conversation-test.yaml")
    si.add_argument("name", nargs="?", default="example-scenario",
                    help="the scenario id (default example-scenario)")
    si.add_argument("--agent", default="my-agent-v1", metavar="ID",
                    help="agent_id under test to seed the file with")
    si.add_argument("--out", default="conversation-test.yaml", metavar="PATH")
    si.add_argument("--force", action="store_true", help="overwrite an existing --out file")
    _fmt(si)
    si.set_defaults(_run=_scenario_init)

    sg = sub.add_parser(
        "generate",
        help="generate a scenario.v1 suite from a system prompt, product docs or caller "
             "transcripts (offline, deterministic)")
    sg.add_argument("--prompt", default=None, metavar="FILE",
                    help="the agent's system prompt, as a text file")
    sg.add_argument("--doc", action="append", default=None, metavar="FILE",
                    help="a product doc to read capabilities from; repeatable")
    sg.add_argument("--from-calls", default=None, metavar="DIR",
                    help="a directory of caller transcripts: one replay scenario per "
                         "distinct caller goal")
    sg.add_argument("--out", required=True, metavar="DIR")
    sg.add_argument("--stack", default=None, metavar="NAME",
                    help="record this voice stack on each scenario's environment")
    sg.add_argument("--max", type=int, default=None, metavar="N",
                    help="write at most N scenarios")
    _fmt(sg)
    sg.set_defaults(_run=_scenario_generate)

    sv = sub.add_parser("validate", help="validate one conversation-test or scenario.v1 "
                                         "file, or a directory of them")
    sv.add_argument("path", metavar="PATH")
    _fmt(sv)
    sv.set_defaults(_run=_scenario_validate)


def _scenario_run(args) -> int:
    return args._run(args)


def _scenario_init(args) -> int:
    from .. import cli
    from .. import conversation_test as CT
    from .. import errors as _errors

    name = args.name or "example-scenario"
    text = CT.build_scenario_starter(name, agent=args.agent)
    if os.path.exists(args.out) and not args.force:
        raise ValueError(f"{args.out!r} already exists; pass --force to overwrite it, or "
                         "choose a new --out")
    cli._atomic_write_text(args.out, text)
    if args.format == "json":
        print(_errors.safe_json_dumps({
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "scenario-init", "path": args.out, "scenario_id": name,
            "agent": args.agent}, indent=2))
    else:
        print(f"wrote a starter conversation-test file: {args.out}")
        print(f"next: edit it, then hotato scenario validate {quote_path(args.out)}")
    return 0


def _scenario_generate(args) -> int:
    from .. import errors as _errors
    from .. import scenario_gen as _gen

    if not args.prompt and not args.doc and not args.from_calls:
        raise ValueError("give at least one input: --prompt FILE, --doc FILE "
                         "(repeatable) or --from-calls DIR")
    text = None
    if args.prompt:
        with _errors.open_regular(args.prompt, "r", encoding="utf-8") as fh:
            text = fh.read()
    docs = _gen.read_docs(args.doc or [])
    calls = _gen.read_calls_dir(args.from_calls) if args.from_calls else []
    suite = _gen.generate_suite(text, stack=args.stack, max_scenarios=args.max,
                                docs=docs, calls=calls, prompt_name=args.prompt)
    paths = _gen.write_suite(suite, args.out)
    if args.format == "json":
        scenarios = []
        for p, (_, doc) in zip(paths, suite["scenarios"]):
            gf = doc["generated_from"]
            row = {"path": p, "id": doc["id"], "capability": gf.get("capability"),
                   "failure_mode": gf.get("failure_mode"), "seed": doc["seed"]}
            if gf.get("origin") == "replay":
                row.update({"origin": "replay", "source_file": gf["source_file"],
                            "source_line": None, "goal": gf["goal"]})
            else:
                row.update({"source_file": gf.get("capability_source_file"),
                            "source_line": gf.get("capability_source_line")})
            scenarios.append(row)
        print(_errors.safe_json_dumps({
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "scenario-generate", "out": args.out,
            "prompt_sha256": suite["prompt_sha256"], "inputs_sha256": suite["inputs_sha256"],
            "inputs": suite["inputs"], "capabilities": suite["capabilities"],
            "capability_sources": suite["capability_sources"],
            "required_data": suite["required_data"], "constraints": suite["refusals"],
            "failure_modes": suite["failure_modes"], "scenarios": scenarios,
            "calls": suite["calls"],
            "duplicates_dropped": [
                {"file": c["file"], "duplicate_of": c["duplicate_of"], "goal": c["goal"]}
                for c in suite["calls"] if not c["kept"]],
            "note": "deterministic offline generation; a starting point to edit, never a "
                    "complete suite"}, indent=2))
    else:
        print(_gen.render_text_summary(suite, args.out), end="")
    return 0


def _read_head(path: str, limit: int = 4096) -> str:
    from .. import errors as _errors
    try:
        with _errors.open_regular(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


# Files `hotato generate` writes next to the scenarios: not scenarios themselves.
_SIDECARS = frozenset({"evaluators.json", "prompt-tests.json"})


def _scenario_files(path: str):
    """The scenario files of a folder: its own *.yaml/*.yml/*.json and, when it
    is a `hotato generate --out` folder, its ``scenarios/`` subfolder; generate's
    sidecar outputs (evaluators.json, prompt-tests.json) are skipped."""
    def own(d):
        return [os.path.join(d, f) for f in os.listdir(d)
                if f.endswith((".yaml", ".yml", ".json")) and f not in _SIDECARS
                and os.path.isfile(os.path.join(d, f))]
    files = own(path)
    sub = os.path.join(path, "scenarios")
    if os.path.isdir(sub):
        files += own(sub)
    return sorted(files)


def _validate_case_file(path: str):
    """The case (a `hotato test run` case, as `hotato generate` writes) or None
    when the file is not one."""
    from .. import errors as _errors
    from .. import sim_test as _st
    try:
        if not _st.looks_like_case_path(path):
            return None
        with _errors.open_regular(path, "r", encoding="utf-8") as fh:
            doc = _st._parse_text(fh.read(), path)
        return _st.parse_case(doc, path, default_name=os.path.splitext(os.path.basename(path))[0])
    except (ValueError, OSError) as exc:
        return str(exc)


def _scenario_validate(args) -> int:
    from .. import conversation_test as CT
    from .. import errors as _errors
    from .. import scenario as _scn
    from .. import sim_test as _st

    path = args.path
    if os.path.isdir(path):
        files = _scenario_files(path)
        if not files:
            raise ValueError(f"{path!r} contains no conversation-test files "
                             "(*.yaml / *.yml / *.json)")
    else:
        files = [path]
    results, all_ok = [], True
    for f in files:
        try:
            doc = CT.load_conversation_test_file(f)
            results.append({"path": f, "ok": True, "kind": CT.KIND, "id": doc["id"],
                            "agent": doc["agent"]})
        except (ValueError, OSError) as exc:
            try:
                doc = _scn.load_scenario_file(f)
            except (ValueError, OSError) as scn_exc:
                case = _validate_case_file(f)
                if isinstance(case, dict):
                    results.append({"path": f, "ok": True, "kind": _st.CASE_KIND,
                                    "id": case["name"], "agent": None})
                    continue
                all_ok = False
                claims = _scn.KIND in _read_head(f)
                results.append({"path": f, "ok": False,
                                "error": str(scn_exc if claims else (case or exc))})
            else:
                results.append({"path": f, "ok": True, "kind": _scn.KIND, "id": doc["id"],
                                "agent": None})
    if args.format == "json":
        print(_errors.safe_json_dumps({
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "scenario-validate", "ok": all_ok, "results": results}, indent=2))
    else:
        for r in results:
            if r["ok"] and r.get("agent"):
                print(f"OK    {r['path']}  (id={r['id']}, agent={r['agent']})")
            elif r["ok"]:
                print(f"OK    {r['path']}  (id={r['id']}, kind={r['kind']})")
            else:
                print(f"BAD   {r['path']}  -- {r['error']}")
        print(f"{sum(1 for r in results if r['ok'])}/{len(results)} valid")
    return 0 if all_ok else 2


# --- generate -----------------------------------------------------------------

def _generate_configure(p: argparse.ArgumentParser) -> None:
    p.add_argument("--from-prompt", default=None, metavar="FILE|-",
                   help="the agent's system prompt (- reads stdin)")
    p.add_argument("--from-call", default=None, metavar="FILE|-",
                   help="a failed call's transcript: JSON turns or {segments}, or "
                        "'Role: text' lines")
    p.add_argument("--describe", default=None, metavar="SENTENCE",
                   help="the test in one sentence; a local model writes the scenario")
    p.add_argument("--from-dataset", default=None, metavar="FILE",
                   help="a .csv or .jsonl file: one scenario per row")
    p.add_argument("--tools", default=None, metavar="FILE",
                   help="the agent's tools: JSON (names or function specs) or one "
                        "'name: description' a line")
    p.add_argument("--knowledge", action="append", default=None, metavar="FILE",
                   help="a knowledge snippet file (repeatable)")
    p.add_argument("--max", type=int, default=20, metavar="N",
                   help="at most N scenarios, 1 to 200 (default 20)")
    p.add_argument("--name", default=None, metavar="NAME",
                   help="the replay case's name (default: from the opener)")
    p.add_argument("--call-id", default=None, metavar="ID",
                   help="the source call's id, kept on the replay case")
    p.add_argument("--out", default="hotato-tests", metavar="DIR",
                   help="output directory (default: hotato-tests)")
    p.add_argument("--force", action="store_true", help="overwrite files already in --out")
    p.add_argument("--llm", action="store_true",
                   help="with --from-prompt: a local model writes the scenarios (Ollama or "
                        "llama.cpp; see HOTATO_LLM_URL); default is the offline template "
                        "expansion. --describe always uses the local model")
    _fmt(p)


def _read_text_arg(path: str) -> str:
    from .. import errors as _errors
    if path == "-":
        return sys.stdin.read()
    with _errors.open_regular(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _generate_run(args) -> int:
    from .. import errors as _errors
    from .. import prompt2tests as P
    from .. import scenario_llm as SL

    modes = [bool(x) for x in (args.from_prompt, args.from_call, args.describe,
                               args.from_dataset)]
    if sum(modes) != 1:
        raise ValueError("give exactly one of --from-prompt FILE|-, --from-call FILE, "
                         "--describe SENTENCE or --from-dataset FILE")
    if args.from_call:
        doc = P.parse_transcript_text(_read_text_arg(args.from_call))
        replay = P.replay_call(doc, name=args.name, source_id=args.call_id)
        paths = P.write_replay(replay, args.out, force=args.force)
        _record("generate", "from-call", {
            "mode": "from-call", "paths": paths, "scenario_id": replay["scenario"]["id"],
            "masked": replay["masked"]}, True)
        if args.format == "json":
            print(_errors.safe_json_dumps({
                "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                "kind": "generate-replay", "origin": "replay", "paths": paths,
                "case": replay["case"], "scenario_id": replay["scenario"]["id"],
                "masked": replay["masked"]}, indent=2))
        else:
            masked = ", ".join(f"{k} {v}" for k, v in replay["masked"].items()) or "nothing"
            print(f"wrote {paths[0]} (case) and {paths[1]} (timed scenario.v1, "
                  f"origin=replay)\nmasked: {masked}\nreview the masked turns and criteria")
        return 0
    tools = P.parse_tools(_read_text_arg(args.tools)) if args.tools else []
    if args.describe or args.from_dataset:
        if args.describe:
            suite = SL.describe(args.describe, llm=SL.LocalChat(), tools=tools)
        else:
            suite = SL.from_dataset(args.from_dataset, tools=tools)
        paths = P.write_suite(suite, args.out, force=args.force)
        _record_suite(suite, "describe" if args.describe else "from-dataset", paths)
        if args.format == "json":
            print(_errors.safe_json_dumps(dict(
                suite, tool=_errors.TOOL, schema_version=_errors.SCHEMA_VERSION,
                paths=paths), indent=2))
        else:
            print(SL.render_summary(suite, args.out), end="")
        return 0
    llm = SL.LocalChat() if args.llm else None
    knowledge = P.parse_knowledge(_read_text_arg(p) for p in args.knowledge or [])
    suite = P.generate(_read_text_arg(args.from_prompt), tools=tools,
                       knowledge=knowledge, llm=llm, max_cases=args.max)
    paths = P.write_suite(suite, args.out, force=args.force)
    _record_suite(suite, "from-prompt", paths)
    if args.format == "json":
        print(_errors.safe_json_dumps(dict(
            suite, tool=_errors.TOOL, schema_version=_errors.SCHEMA_VERSION,
            paths=paths), indent=2))
    else:
        out = P.render_text_summary(suite, args.out).splitlines()
        print("\n".join(ln for ln in out if not ln.startswith("next:")))
    return 0


# --- suite --------------------------------------------------------------------

def _suite_configure(p: argparse.ArgumentParser) -> None:
    sub = p.add_subparsers(dest="suite_command", required=True, metavar="run")
    r = sub.add_parser(
        "run", help="run a suite.yaml of conversation-tests (scenario-driven tests execute "
                    "offline through the deterministic simulator)")
    r.add_argument("suite_file", metavar="suite.yaml", help="the suite.v1 file to run")
    r.add_argument("--agent", default=None, metavar="ID",
                   help="required: a name for your agent, written on the report as a label; "
                        "suite run is offline and never contacts an agent")
    r.add_argument("--release", default=None, metavar="ID",
                   help="release id to record the runs under (default '<agent>@<suite_id>')")
    r.add_argument("--parallel", type=int, default=None, metavar="N",
                   help="max worker threads for each scenario's matrix")
    r.add_argument("--out", default=None, metavar="DIR",
                   help="write the artifacts + suite-report.md / .html / suite-run.json here")
    r.add_argument("--junit", default=None, metavar="PATH", help="also write a JUnit XML report")
    r.add_argument("--workspace", "-w", default="default", metavar="ID",
                   help="fleet-registry workspace to record into")
    r.add_argument("--registry", default=None, metavar="PATH",
                   help="registry home directory (default ~/.hotato/fleet)")
    r.add_argument("--no-registry", action="store_true",
                   help="do not record into the fleet registry (report only)")
    _fmt(r)
    r.set_defaults(_run=_suite_run)


def _suite_run(args) -> int:
    from .. import cli
    from .. import errors as _errors
    from .. import suite_run as SR

    if not args.agent:
        raise ValueError(
            "suite run needs --agent ID: any name for your agent, written on the report as a "
            f"label, for example: hotato suite run {quote_path(args.suite_file)} --agent my-agent. It does "
            "not contact the agent: the suite plays offline against each scenario's mock agent. "
            "To test a running agent: hotato simulate SCENARIO --chat URL; to check a call you "
            "recorded: hotato check CALL.wav")
    suite_doc, base_dir = SR.load_suite_file(args.suite_file)
    reg = None
    if not args.no_registry:
        from ..fleet.registry import DEFAULT_HOME, Registry
        reg = Registry(args.registry or DEFAULT_HOME)
    try:
        result = SR.run_suite(suite_doc, base_dir, agent_id=args.agent, release_id=args.release,
                              workspace=args.workspace, registry=reg, out_dir=args.out,
                              max_workers=args.parallel)
    finally:
        if reg is not None:
            reg.close()
    report_paths = []
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        for fname, text in (("suite-report.md", SR.render_report_md(result)),
                            ("suite-report.html", SR.render_report_html(result)),
                            ("suite-run.json", _errors.safe_json_dumps(result, indent=2) + "\n")):
            path = os.path.join(args.out, fname)
            cli._atomic_write_text(path, text)
            report_paths.append(path)
    if args.junit:
        cli._atomic_write_text(args.junit, SR.render_report_junit(result))
        print(f"wrote {args.junit}", file=sys.stderr)
    _record("suite", result.get("suite_id") or args.suite_file, result,
            result["exit_code"] == 0)
    if args.format == "json":
        print(_errors.safe_json_dumps({"tool": _errors.TOOL,
                                       "schema_version": _errors.SCHEMA_VERSION, **result},
                                      indent=2))
    else:
        print(SR.render_summary_text(result), end="")
        for pth in report_paths:
            print(f"wrote {pth}", file=sys.stderr)
    return result["exit_code"]


COMMANDS = [
    Command(
        name="scenario",
        exit_codes=((0, "created or validated scenarios"),
                    (2, "bad input or generation failed")),
        help="write a starter conversation-test, generate a scenario suite from a prompt or "
             "transcripts, or validate test files",
        configure=_scenario_configure, run=_scenario_run, epilog=_EXIT),
    Command(
        name="generate",
        exit_codes=((0, "generated scenarios"),
                    (2, "bad input or generation failed")),
        help="write test scenarios from a system prompt, one sentence, a CSV/JSONL table or a "
             "failed call",
        configure=_generate_configure, run=_generate_run,
        epilog=("Examples:\n"
                "  hotato generate --from-prompt agent-prompt.txt --out ./tests\n"
                "  hotato generate --describe \"the caller interrupts while the agent reads "
                "back the refund amount\" --out ./tests\n"
                "  hotato generate --from-dataset cases.csv --out ./tests\n"
                "  hotato generate --from-call failed-call.json --out ./tests\n\n" + _EXIT)),
    Command(
        name="suite",
        exit_codes=((0, "scored without failure"),
                    (1, "a test failed"),
                    (2, "unusable input, withheld verdict or no checks scored")),
        help="run a suite.v1 of conversation-tests offline against mock agents and write a "
             "per-dimension report",
        configure=_suite_configure, run=_scenario_run, epilog=_EXIT),
]

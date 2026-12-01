"""``hotato optimize``: the parser entry and the command."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from typing import Callable

from .. import sim_test as _st
from ..errors import open_regular as _open_regular
from . import prompt_search as _ps
from . import report as _report
from . import targets as _targets
from . import turn_search as _ts
from .audit import AuditLog

EXIT_CODES = {
    "optimize": (
        (0, "every search that ran found a candidate that improves at least "
            "one failing case and regresses none, or every case already "
            "passed"),
        (1, "no candidate improved a failing case without regressing another "
            "within the budget (the current prompt or settings stay best)"),
        (2, "usage error or unusable input: no search requested, unreadable "
            "prompt, cases or contracts, an unusable or off-box model without "
            "--judge-egress-opt-in, a budget below one scoring of the current "
            "prompt, or a stack whose interruption settings the offline model "
            "cannot rank"),
    ),
}


def register(sub, epilog_factory: Callable[[str], str]) -> None:
    op = sub.add_parser(
        "optimize",
        help="improve an agent from its failing cases: reflective prompt edits "
             "kept on a Pareto set, plus a turn-taking settings search",
        description=(
            "Take failing cases and the agent's prompt, propose targeted prompt "
            "edits with a reflection model, score every candidate through the "
            "test-run scenario runner, and keep the candidates that lead on at "
            "least one case (a Pareto set). Stops on the rollout budget and "
            "prints the best prompt's diff with before/after pass rates per "
            "case. With --contracts or --turn-cases it also searches the "
            "platform's interruption settings (fix-plan steps and bounds), "
            "ranked by the offline interruption-gate model. Nothing is applied "
            "to any agent; every candidate is in the audit log. See "
            "docs/OPTIMIZE.md."),
        epilog=epilog_factory("optimize") + "\n\nExamples:\n"
        "  hotato optimize --prompt agent-prompt.txt --cases cases/ --target llm\n"
        "  hotato optimize --prompt agent-prompt.txt --cases cases/ --target offline\n"
        "  hotato optimize --contracts contracts/ --stack vapi --settings inspect.json",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    g = op.add_argument_group("prompt search")
    g.add_argument("--prompt", metavar="FILE", default=None,
                   help="the agent's current system prompt (a text file)")
    g.add_argument("--cases", metavar="PATH", default=None,
                   help="test-run case files (one file or a directory), or a "
                        "hotato.testrun.v1 result to rebuild them from")
    g.add_argument("--target", default="llm", metavar="TARGET",
                   help=f"where a candidate prompt runs: {_targets.TARGET_HELP} "
                        "(default llm)")
    g.add_argument("--budget", type=int, default=_ps.DEFAULT_BUDGET, metavar="N",
                   help=f"rollout budget: simulated conversations in total "
                        f"(default {_ps.DEFAULT_BUDGET})")
    g.add_argument("--minibatch", type=int, default=_ps.DEFAULT_MINIBATCH, metavar="N",
                   help="cases a new candidate is first scored on before it "
                        f"earns a full scoring (default {_ps.DEFAULT_MINIBATCH})")
    g.add_argument("--max-proposals", type=int, default=_ps.DEFAULT_MAX_PROPOSALS,
                   metavar="N", help="reflection calls at most (default "
                                     f"{_ps.DEFAULT_MAX_PROPOSALS})")
    g.add_argument("--repeat", type=int, default=None, metavar="N",
                   help="runs per case per candidate (default: each case's own repeat)")
    m = op.add_argument_group("models (bring your own key)")
    m.add_argument("--judge-provider", default=None,
                   choices=["ollama", "openai", "hosted", "anthropic", "gemini"],
                   help="provider for the simulated caller, the judge, the "
                        "reflection step and --target llm (default "
                        "$HOTATO_JUDGE_PROVIDER, else local ollama)")
    m.add_argument("--judge-model", default=None, metavar="ID",
                   help="caller and judge model (default $HOTATO_JUDGE_MODEL or "
                        "the provider default)")
    m.add_argument("--judge-endpoint", default=None, metavar="URL",
                   help="provider base URL (default $HOTATO_JUDGE_ENDPOINT)")
    m.add_argument("--reflection-model", default=None, metavar="ID",
                   help="model that proposes the prompt edits (default: the judge model)")
    m.add_argument("--agent-model", default=None, metavar="ID",
                   help="model that plays the agent for --target llm "
                        "(default: the judge model)")
    m.add_argument("--judge-egress-opt-in", action="store_true",
                   help="allow an off-box model provider; the conversations "
                        "and prompts are sent there")
    m.add_argument("--egress-opt-in", action="store_true",
                   help="allow a non-local chat:URL target")
    t = op.add_argument_group("turn-taking search")
    t.add_argument("--contracts", metavar="DIR", default=None,
                   help="pinned contract bundles to use as turn-taking cases")
    t.add_argument("--turn-cases", metavar="FILE", default=None,
                   help=f"a {_ts.TURN_CASES_SCHEMA} file of turn-taking cases")
    t.add_argument("--stack", default=None, choices=["vapi", "livekit", "pipecat",
                                                     "retell", "twilio"],
                   help="the platform whose settings are searched (default: "
                        "the stack the cases name)")
    t.add_argument("--settings", metavar="FILE", default=None,
                   help="the agent's current turn-taking config (`hotato "
                        "inspect --format json` output or a flat JSON object)")
    t.add_argument("--turn-budget", type=int, default=_ts.DEFAULT_BUDGET, metavar="N",
                   help=f"settings evaluated at most (default {_ts.DEFAULT_BUDGET})")
    op.add_argument("--seed", type=int, default=0, metavar="N",
                    help="seed for parent choice, minibatches and ordering (default 0)")
    op.add_argument("--out", default=os.path.join(".hotato", "optimize"), metavar="DIR",
                    help="where optimize.json, audit.jsonl, best-prompt.txt, "
                         "prompt.diff and best-settings.json go "
                         "(default .hotato/optimize)")
    op.add_argument("--format", choices=["text", "json"], default="text")
    op.set_defaults(func=_cmd_optimize)


def _read_text(path: str) -> str:
    with _open_regular(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _cmd_optimize(args) -> int:
    want_prompt = bool(args.prompt or args.cases)
    want_turn = bool(args.contracts or args.turn_cases)
    if not (want_prompt or want_turn):
        raise ValueError("nothing to optimize: pass --prompt FILE --cases PATH for "
                         "the prompt search, and/or --contracts DIR (or "
                         "--turn-cases FILE) for the turn-taking search")
    if want_prompt and not (args.prompt and args.cases):
        raise ValueError("the prompt search needs both --prompt FILE and --cases PATH")
    if args.contracts and args.turn_cases:
        raise ValueError("pass --contracts or --turn-cases, not both")

    # Validate every input before any model call.
    prompt_text = cases = factory = None
    llm = reflector = None
    if want_prompt:
        prompt_text = _read_text(args.prompt)
        cases = _ps.load_prompt_cases(args.cases)
        common = dict(provider=args.judge_provider, base_url=args.judge_endpoint,
                      egress_opt_in=args.judge_egress_opt_in)
        llm = _st.make_llm(model=args.judge_model, **common)
        reflector = (_st.make_llm(model=args.reflection_model, **common)
                     if args.reflection_model else llm)
        agent_llm = None
        if args.target == "llm":
            agent_llm = (_st.make_llm(model=args.agent_model, **common)
                         if args.agent_model else llm)
        factory = _targets.make_target_factory(args.target, agent_llm=agent_llm,
                                               egress_opt_in=args.egress_opt_in)
    turn_cases = stack = None
    settings: dict = {}
    if want_turn:
        if args.contracts:
            turn_cases, stack = _ts.cases_from_contracts(args.contracts)
        else:
            turn_cases, stack, settings = _ts.load_turn_cases(args.turn_cases)
        if args.settings:
            settings = {**settings, **_ts.load_settings(args.settings)}
        stack = args.stack or stack

    run_id = (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
              + "-" + secrets.token_hex(3))
    started = _report.now_iso()
    os.makedirs(args.out, exist_ok=True)
    audit_path = os.path.join(args.out, "audit.jsonl")
    audit = AuditLog(audit_path)
    audit.write("start", run_id=run_id, seed=args.seed,
                prompt_file=args.prompt, cases=args.cases, target=args.target,
                contracts=args.contracts, turn_cases=args.turn_cases, stack=stack)
    quiet = args.format == "json"

    def progress(msg: str) -> None:
        if not quiet:
            print(f"  .. {msg}", file=sys.stderr)

    try:
        prompt_res = turn_res = None
        if want_turn:
            turn_res = _ts.run_turn_search(cases=turn_cases, stack=stack,
                                           settings=settings, budget=args.turn_budget,
                                           seed=args.seed, audit=audit)
        if want_prompt:
            llm.preflight()
            prompt_res = _ps.run_prompt_search(
                prompt=prompt_text, cases=cases, target_factory=factory,
                caller_llm=llm, judge_llm=llm, reflection_llm=reflector,
                budget=args.budget, minibatch=args.minibatch,
                max_proposals=args.max_proposals, repeat=args.repeat,
                seed=args.seed, audit=audit, target_label=args.target,
                progress=progress)
    finally:
        audit.close()
    doc = _report.build_document(run_id=run_id, seed=args.seed, started_at=started,
                                 prompt=prompt_res, turn_taking=turn_res,
                                 files={"audit_log": audit_path})
    _report.write_outputs(doc, args.out)
    if quiet:
        print(json.dumps(doc, indent=2, sort_keys=True))
    else:
        print(_report.render_text(doc), end="")
    return doc["exit_code"]

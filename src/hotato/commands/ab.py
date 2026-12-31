"""``hotato ab`` (spelled ``hotato prove --ab``): the same pinned calls replayed
against two agent versions, pass-rate difference with a confidence interval."""

from hotato.commands import Command


def configure(p):
    from hotato.noise_scenes import parse_arg

    p.add_argument("--contracts", required=True, metavar="DIR",
                   help="the pinned contracts (the suite both agents run)")
    p.add_argument("--agent-a", required=True, metavar="TARGET",
                   help="agent version A (baseline): cmd:<command>, ws://..., vapi:<id> or elevenlabs:<id> as for --replay-agent")
    p.add_argument("--agent-b", required=True, metavar="TARGET",
                   help="agent version B (candidate)")
    p.add_argument("--variants", type=int, default=0, metavar="N",
                   help="also replay N caller-timing variants of each pinned call "
                        "against both agents (more trials, a tighter interval)")
    p.add_argument("--variants-seed", type=int, default=None, metavar="SEED")
    p.add_argument("--noise", default=None, metavar="SCENES", type=parse_arg,
                   help="with --variants: layer named acoustic scenes on the variants, "
                        "comma separated, used in turn: babble, tv, wind, speakerphone_echo")
    p.add_argument("--confidence", type=float, default=0.95, metavar="LEVEL",
                   help="interval level (default 0.95)")
    p.add_argument("--out", default=None, metavar="DIR",
                   help="where ab.json, ab.md and the replayed recordings go "
                        "(default .hotato/ab/)")
    p.add_argument("--handoff", default=None, metavar="FILE.html",
                   help="also write a before/after page you can send: verdicts and timings, "
                        "with no audio, transcript, agent command, call id or path "
                        "(A is before, B is after)")
    p.add_argument("--replay-pace", default=None, choices=["lockstep", "realtime"])
    p.add_argument("--replay-allow-remote", action="store_true")
    p.add_argument("--replay-max-calls", default=None, type=int, metavar="N",
                   help="a vapi: or elevenlabs: agent places one billed call per "
                        "contract and variant; refuse a run that would place "
                        "more than N, both agents together (default 20)")
    p.add_argument("--fail-on-worse", action="store_true",
                   help="exit 1 when B is worse and the interval excludes zero")
    p.add_argument("--format", choices=("text", "json"), default="text")


def run(args) -> int:
    import json
    import os
    import sys

    from hotato import ab, ab_handoff

    if args.handoff is not None:
        ab_handoff.check_path(args.handoff)
    out = args.out or os.path.join(".hotato", "ab")
    res = ab.run_ab(args.contracts, args.agent_a, args.agent_b,
                    variants=args.variants, seed=args.variants_seed, noise=args.noise,
                    confidence=args.confidence, out_dir=out,
                    pace=args.replay_pace, allow_remote=args.replay_allow_remote,
                    max_calls=args.replay_max_calls)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "ab.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
        f.write("\n")
    with open(os.path.join(out, "ab.md"), "w", encoding="utf-8") as f:
        f.write(ab.render_md(res))
    _record("ab", res, res["verdict"] in ("b_better", "no_difference_detected"))
    if args.format == "json":
        print(json.dumps(res, indent=2))
    else:
        print(ab.render_text(res), end="")
    if args.handoff is not None:
        from hotato.cli import _atomic_write_text
        ab_handoff.write(res, args.handoff, _atomic_write_text)
        print(f"wrote {args.handoff}: before and after, no audio", file=sys.stderr)
    if args.fail_on_worse and res["verdict"] == "b_worse":
        return 1
    # Missing results that could change the answer cannot clear a build. Without
    # the gate, a crashed agent (no recording returned) keeps its exit 0.
    if res["verdict"] in ("not_judged", "no_trials") and (
            res.get("not_judged") or (args.fail_on_worse and res["excluded"])):
        return 2
    return 0


def _record(kind, res, ok):
    """Keep the run in the shared results store; a store problem never fails the command."""
    try:
        from hotato import store
        with store.open_store() as db:
            run = db.start_run(kind)
            db.add_result(run, None, res, kind=kind, ok=ok)
            db.finish_run(run)
    except Exception as exc:  # noqa: BLE001
        import sys
        print(f"note: results store not written ({exc})", file=sys.stderr)


COMMAND = Command(
    name="ab",
    exit_codes=((0, "compared (not a gate by default)"),
                (1, "B is worse with --fail-on-worse"),
                (2, "unusable input, recordings not judged that could change the answer, or with --fail-on-worse an agent that did not complete its calls")),
    help="A/B two agent versions on the same pinned calls: pass-rate difference with an interval",
    configure=configure,
    run=run,
    description=("Replay the same pinned calls (and optionally the same caller "
                 "variants) against two agent versions and report the pass-rate "
                 "difference with a confidence interval. Also reachable as "
                 "`hotato prove --ab ...`."),
    epilog=(
            "Exit codes:\n"
            "  0 = compared. Without --fail-on-worse, 0 only means the comparison ran;\n"
            "      read the verdict.\n"
            "  1 = B is worse with --fail-on-worse.\n"
            "  2 = unusable input, unjudged recordings could change the answer, or,\n"
            "      with --fail-on-worse, an agent did not complete its calls.\n\n"
            "Example:\n  hotato prove --ab --contracts contracts "
            "--agent-a 'cmd:python agent.py --v1' --agent-b 'cmd:python agent.py --v2' --variants 10"),
)

"""``hotato improve``: an agent-driven loop that proposes a setting or prompt
change, runs the pinned-call suite, keeps the better, and writes a patch."""

from hotato.commands import Command


def configure(p):
    from hotato.noise_scenes import parse_arg

    p.add_argument("--contracts", required=True, metavar="DIR",
                   help="the pinned contracts the suite replays")
    p.add_argument("--config", required=True, metavar="FILE",
                   help="the agent's prompt or settings file to tune (never modified)")
    p.add_argument("--agent", required=True, metavar="TARGET",
                   help="cmd:<command> that starts your agent; write {config} for the "
                        "candidate path (also in $HOTATO_AGENT_CONFIG)")
    p.add_argument("--proposer", default="llm", metavar="SPEC",
                   help="who proposes changes: cmd:<command> (a coding agent), llm "
                        "(local model, default), or sweep:KEY=a,b,c for a JSON config")
    p.add_argument("--rounds", type=int, default=5, metavar="N")
    p.add_argument("--variants", type=int, default=0, metavar="N",
                   help="caller-timing variants of each pinned call per run")
    p.add_argument("--variants-seed", type=int, default=None, metavar="SEED")
    p.add_argument("--noise", default=None, metavar="SCENES", type=parse_arg,
                   help="with --variants: layer named acoustic scenes on the variants, "
                        "comma separated, used in turn: babble, tv, wind, speakerphone_echo")
    p.add_argument("--out", default=None, metavar="DIR",
                   help="improve.json, improve.patch, best-<config> (default .hotato/improve/)")
    p.add_argument("--replay-pace", default=None, choices=["lockstep", "realtime"])
    p.add_argument("--format", choices=("text", "json"), default="text")


def run(args) -> int:
    import json
    import os

    from hotato import improve

    res = improve.run_improve(
        args.contracts, args.config, args.agent, improve.make_proposer(args.proposer),
        rounds=args.rounds, variants=args.variants, seed=args.variants_seed, noise=args.noise,
        out_dir=args.out or os.path.join(".hotato", "improve"), pace=args.replay_pace)
    _record("improve", res, res["improved"])
    if args.format == "json":
        print(json.dumps(res, indent=2))
    else:
        print(improve.render_text(res), end="")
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
    name="improve",
    exit_codes=((0, "loop completed, whether or not it improved"),
                (2, "unusable input or unavailable model")),
    help="tune one agent setting or prompt against the pinned calls; writes a patch, never the vendor",
    configure=configure,
    run=run,
    extra="improve",
    description=("Each round a proposer (your coding agent via cmd:, the local "
                 "model, or a value sweep) suggests a changed config; the suite "
                 "runs against it; the better one is kept. Writes improve.patch "
                 "and the best file; your config and your vendor are never written."),
    epilog=(
            "Exit codes: 0 = the loop ran (see improve.json for whether it improved), 2 = unusable input or no local model.\n\n"
            "Example:\n  hotato improve --contracts contracts --config agent.json "
            "--agent 'cmd:python agent.py --config {config}' --proposer 'sweep:vad.hangover_ms=100,200,300'"),
)

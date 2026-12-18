"""``hotato release compare``: a per-dimension diff of two releases in the registry."""

from hotato.commands import Command


def configure(p):
    sub = p.add_subparsers(dest="release_command", required=True, metavar="compare")
    c = sub.add_parser(
        "compare", epilog="Exit codes: 0 = compared (an empty side is reported, not an error), 2 = unusable input.", help="compare a baseline release to a candidate release",
        description=("Compare two releases (baseline first) from the fleet registry: "
                     "per-dimension counts and deltas (never one blended score), new "
                     "failures, fixed-since, and every per-scenario status change."))
    c.add_argument("release_a", metavar="BASELINE")
    c.add_argument("release_b", metavar="CANDIDATE")
    c.add_argument("--workspace", "-w", default="default", metavar="ID")
    c.add_argument("--registry", default=None, metavar="PATH",
                   help="registry home directory (default ~/.hotato/fleet)")
    c.add_argument("--format", choices=("text", "json"), default="text")


def run(args) -> int:
    import json

    from hotato import release_compare as rc

    cmp = rc.compare_releases(args.release_a, args.release_b,
                              registry_home=args.registry, workspace=args.workspace)
    _record("release", cmp, True)
    if args.format == "json":
        print(json.dumps({"tool": "hotato", **cmp}, indent=2))
    else:
        print(rc.render_text(cmp), end="")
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
    name="release",
    exit_codes=((0, "compared, even with an empty side"),
                (2, "unusable input or registry")),
    help="compare two releases from the registry per dimension (hotato release compare)",
    configure=configure,
    run=run,
    listed=False,
    epilog="Exit codes: 0 = compared (an empty side is reported, not an error), 2 = unusable input.",
)

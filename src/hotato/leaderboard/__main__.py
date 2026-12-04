"""``python -m hotato.leaderboard``: run the turn-taking leaderboard offline.

    python -m hotato.leaderboard example-targets            # starter targets.json
    python -m hotato.leaderboard battery --out battery/     # scenarios + stimuli
    python -m hotato.leaderboard run --targets targets.json --out leaderboard/
    python -m hotato.leaderboard page leaderboard/results.json --out fragment.html

``run`` writes ``results.json``, ``leaderboard.html`` (the fragment), the
battery it ran, and every captured recording under ``captures/``.

Exit codes: 0 written; 2 usage error or unusable input.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

from ..errors import open_regular as _open_regular
from . import battery as _battery
from . import harness as _harness
from . import page as _page
from . import targets as _targets

EXIT_CODES = {
    "leaderboard": (
        (0, "written"),
        (2, "usage error or unusable input"),
    ),
}


def register(sub, epilog_factory) -> None:
    """``hotato leaderboard ...``: the same commands as ``python -m hotato.leaderboard``."""
    lp = sub.add_parser(
        "leaderboard",
        help="run the turn-taking leaderboard battery against voice agents and "
             "write results plus a static leaderboard page",
        description="Subcommands: example-targets, battery, run, page. "
                    "See docs/LEADERBOARD-METHOD.md.",
        epilog=epilog_factory("leaderboard"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False)
    # add_help=False so `leaderboard page --help` reaches the inner parser; but a
    # REMAINDER positional never takes a leading option, so `leaderboard --help`
    # and `-h` need a help action of their own or argparse refuses them as
    # unrecognized. It prints the inner parser's help, the same as bare
    # `hotato leaderboard`.
    lp.add_argument("-h", "--help", action=_InnerHelp)
    lp.add_argument("leaderboard_args", nargs=argparse.REMAINDER)
    lp.set_defaults(func=lambda a: main(a.leaderboard_args or ["--help"]))


class _InnerHelp(argparse._HelpAction):
    """``hotato leaderboard -h/--help``: the subcommand listing, exit 0."""

    def __call__(self, parser, namespace, values, option_string=None):
        _parser().print_help()
        parser.exit()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hotato leaderboard",
        description="Run the turn-taking battery against configured targets and "
                    "write a results file and a static leaderboard fragment.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("example-targets", help="print a starter targets file (two simulated agents)")

    b = sub.add_parser("battery", help="print the battery, or write its scenarios and caller stimuli")
    b.add_argument("--out", help="directory for battery.json, <scenario>/scenario.json and <scenario>/caller.wav")

    r = sub.add_parser("run", help="run the battery against every target")
    r.add_argument("--targets", required=True, help="targets file (hotato.leaderboard.targets.v1)")
    r.add_argument("--out", required=True, help="output directory")
    r.add_argument("--repeats", type=int, default=_harness.DEFAULT_REPEATS,
                   help=f"calls per scenario per target (default {_harness.DEFAULT_REPEATS})")
    r.add_argument("--run-date", help="run date stamped on every number, YYYY-MM-DD (default: today, UTC)")
    r.add_argument("--scenario", action="append", dest="scenarios",
                   help="run only this scenario id (repeatable)")
    r.add_argument("--method-href", default="LEADERBOARD-METHOD.md",
                   help="link target for the method page in the fragment")
    r.add_argument("--quiet", action="store_true", help="no per-call progress lines")

    pg = sub.add_parser("page", help="render a results file as the HTML fragment")
    pg.add_argument("results", help="results.json written by run")
    pg.add_argument("--out", help="write the fragment here (default: stdout)")
    pg.add_argument("--method-href", default="LEADERBOARD-METHOD.md")
    return p


def _write_text(path: Optional[str], text: str) -> None:
    if path is None:
        sys.stdout.write(text)
        return
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "example-targets":
            _write_text(None, json.dumps(_targets.example_targets(), indent=2) + "\n")
            return 0
        if args.cmd == "battery":
            if args.out:
                for path in _harness.write_battery(args.out):
                    print(path)
            else:
                _write_text(None, json.dumps(_battery.battery(), indent=2, sort_keys=True) + "\n")
            return 0
        if args.cmd == "run":
            targets = _targets.load_targets(args.targets)

            def progress(tid, sid, rep, status):
                if not args.quiet:
                    print(f"  {tid} {sid} r{rep:02d} {status}", file=sys.stderr)

            results = _harness.run(targets, args.out, repeats=args.repeats,
                                   run_date=args.run_date, scenarios=args.scenarios,
                                   progress=progress)
            frag = _page.render_fragment(results, method_href=args.method_href)
            _write_text(os.path.join(args.out, "leaderboard.html"), frag)
            print(os.path.join(args.out, "results.json"))
            print(os.path.join(args.out, "leaderboard.html"))
            return 0
        if args.cmd == "page":
            with _open_regular(args.results, "r", encoding="utf-8") as fh:
                results = json.load(fh)
            _write_text(args.out, _page.render_fragment(results, method_href=args.method_href))
            return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"hotato leaderboard: {exc}", file=sys.stderr)
        return 2
    return 2  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

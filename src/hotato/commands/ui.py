"""``hotato ui``: the console on this machine (SQLite, one command, no Docker).

Registered through the command seam; the console itself is hotato.localui
(imported when the command runs, never here)."""

import argparse

from hotato.commands import Command

EXIT_CODES = ("Exit codes: 0 = the console ran and shut down cleanly, or every report was "
              "imported or synced; 1 = at least one report could not be imported; 2 = the "
              "[ui] extra is not installed, the port is taken, the workspace directory is "
              "unusable, or there was nothing to import.")

_EXAMPLES = (
    "Examples:\n"
    "  hotato ui                          open the console on your results\n"
    "  hotato ui --demo                   fill it with the bundled demo calls\n"
    "  hotato ui --watch ./calls-out      also import reports from another folder\n"
    "  hotato ui import hotato-output/    import reports once, without the server\n"
    "  hotato ui sync-store               copy the calls the CLI kept in the results store\n"
    "Needs: pip install 'hotato[ui]'. See docs/LOCAL-UI.md."
)


def configure(parser):
    from hotato.localui import DEFAULT_PORT
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"listen port (default {DEFAULT_PORT})")
    parser.add_argument("--dir", default=None, metavar="DIR",
                        help="workspace directory (default ~/.hotato/console)")
    parser.add_argument("--host", default=None, metavar="ADDR",
                        help="bind address (default 127.0.0.1; any other address serves the "
                             "console to your network and prints a warning)")
    parser.add_argument("--no-open", action="store_true",
                        help="do not open a browser (also skipped when stdout is not a "
                             "terminal, in CI, or when $HOTATO_NO_BROWSER is set)")
    parser.add_argument("--demo", action="store_true",
                        help="fill the demo workspace (bundled recordings, test runs, alerts)")
    parser.add_argument("--watch", action="append", default=[], metavar="PATH",
                        help="another folder whose reports become calls (repeatable; "
                             "./hotato-output is always watched)")
    parser.add_argument("--no-store", action="store_true",
                        help="do not copy the calls in the local results store "
                             "($HOTATO_STORE, default ~/.hotato/hotato.db) into the console")
    sub = parser.add_subparsers(dest="ui_command", metavar="{import,sync-store}")
    imp = sub.add_parser("import", help="import reports into the console once",
                         description="Import every hotato check / autopsy envelope "
                                     "(autopsy-<id>.json) and hotato.monitorevent.v1 file under "
                                     "PATH as calls. A report already imported is updated in "
                                     "place (one call per report id).")
    imp.add_argument("path", metavar="PATH", help="a report file or a folder of them")
    imp.add_argument("--dir", default=argparse.SUPPRESS, metavar="DIR", help="workspace directory")
    imp.add_argument("--format", choices=("text", "json"), default="text",
                     help="json prints one result object (default text)")
    syn = sub.add_parser("sync-store", help="copy the results store's calls into the console once",
                         description="Copy the calls, verdicts and alerts the CLI kept in the "
                                     "local results store into the console workspace.")
    syn.add_argument("--dir", default=argparse.SUPPRESS, metavar="DIR", help="workspace directory")
    syn.add_argument("--format", choices=("text", "json"), default="text",
                     help="json prints one result object (default text)")


def run(args) -> int:
    from hotato import localui
    sub = getattr(args, "ui_command", None)
    root = localui._root(args)
    if sub in ("import", "sync-store"):
        from hotato.cloud_cli import json_envelope
        fn = ((lambda **kw: localui.import_once(root, args.path, **kw)) if sub == "import"
              else (lambda **kw: localui.sync_store_once(root, **kw)))
        if getattr(args, "format", "text") == "json":
            summary: dict = {}
            return json_envelope("ui " + sub, lambda: fn(summary=summary), summary)
        return fn()
    return localui.serve(root, host=args.host, port=args.port, open_browser=not args.no_open,
                         demo=args.demo, watch=args.watch, store=not args.no_store)


COMMAND = Command(
    name="ui",
    exit_codes=((0, "completed"),
                (1, "report rejected on import"),
                (2, "unusable input or configuration")),
    help="open the console: your calls, call pages with audio, trends and the review queue",
    description="Open the console on this machine. It lists your calls, shows a page per call "
                "with the recording and transcript, and has trends, the review queue, workspaces and roles, "
                "redaction and the audit log. One command, a SQLite file, no Docker, no "
                "account; nothing leaves the machine.",
    epilog=EXIT_CODES + "\n\n" + _EXAMPLES,
    configure=configure,
    run=run,
    extra="ui",
    requires=("fastapi", "sqlalchemy", "jinja2", "uvicorn", "argon2", "cryptography", "multipart"),
)

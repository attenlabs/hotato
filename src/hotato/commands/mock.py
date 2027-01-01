"""``hotato mock``: a local mock server for the tools your voice agent calls.

``hotato mock init`` writes a starter spec, ``hotato mock serve SPEC`` runs the
server and logs every call, ``hotato mock calls LOG`` summarises the log.
"""

from __future__ import annotations

import json

from hotato.commands import Command

from .._advice import quote_path

EXIT_CODES = "Exit codes: 0 = done, 1 = missing --expect-tool or failed assertion, 2 = refused or bad input."


def configure(parser):
    sub = parser.add_subparsers(dest="mock_cmd", metavar="init|serve|calls")
    i = sub.add_parser("init", epilog=EXIT_CODES, help="write a starter tool-mock spec")
    i.add_argument("path", nargs="?", default="toolmock.json")
    i.add_argument("--force", action="store_true")
    i.add_argument("--format", default="text", choices=["text", "json"])
    s = sub.add_parser("serve", epilog=EXIT_CODES, help="run the mock server until interrupted",
                       description="Serve the spec's tools on localhost. Point your agent's tool "
                                   "URLs at it; every call is appended to --log as JSONL.")
    s.add_argument("spec", metavar="SPEC.json")
    s.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    s.add_argument("--port", type=int, default=8099)
    s.add_argument("--log", default="toolmock-calls.jsonl", help="call log (JSONL)")
    s.add_argument("--format", default="text", choices=["text", "json"],
                   help="json prints the startup info and the stop summary as JSON lines")
    s.add_argument("--duration", type=float, default=None, metavar="SEC",
                   help="stop after this many seconds (default: run until Ctrl-C)")
    c = sub.add_parser("calls", epilog=EXIT_CODES, help="summarise a call log")
    c.add_argument("log", metavar="CALLS.jsonl")
    c.add_argument("--expect-tool", action="append", default=[], metavar="NAME",
                   help="exit 1 unless this tool was called at least once (repeatable)")
    c.add_argument("--scenario", metavar="FILE",
                   help="replay one call's recorded requests against scenario assertions and mock_backend")
    c.add_argument("--format", default="text", choices=["text", "json"])


def run(args) -> int:
    import os

    from hotato.sim import toolmock as T

    cmd = args.mock_cmd
    if cmd == "init":
        if os.path.exists(args.path) and not args.force:
            raise ValueError(f"{args.path} exists; pass --force to overwrite")
        with open(args.path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(T.example_spec(), indent=2) + "\n")
        if args.format == "json":
            print(json.dumps({"kind": "mock-init", "path": args.path}))
            return 0
        print(f"wrote {args.path}\nnext: hotato mock serve {quote_path(args.path)}")
        return 0
    if cmd == "serve":
        import threading
        import time

        mock = T.ToolMock(T.load_spec(args.spec), args.log)
        server = T.make_server(mock, args.host, args.port)
        host, port = server.server_address[:2]
        if args.format == "json":
            print(json.dumps({"kind": "mock-serve", "state": "listening", "host": host, "port": port,
                              "tools": [t["name"] for t in mock.spec["tools"]], "log": args.log}),
                  flush=True)
        else:
            print(f"serving {len(mock.spec['tools'])} mocked tool(s) on http://{host}:{port} "
                  f"(log: {args.log}); Ctrl-C to stop", flush=True)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            if args.duration is not None:
                time.sleep(max(0.0, args.duration))
            else:
                while t.is_alive():
                    time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            server.server_close()
            mock.close()
        if args.format == "json":
            print(json.dumps({"kind": "mock-serve", "state": "stopped", "calls": len(mock.calls)}))
        else:
            print(f"stopped after {len(mock.calls)} call(s)")
        return 0
    if cmd == "calls":
        from hotato import assert_ as checks
        from hotato.scenario import load_scenario_file

        scenario = load_scenario_file(args.scenario) if args.scenario else None
        summary = T.summarize(args.log, scenario=scenario)
        missing = [n for n in args.expect_tool if n not in summary["tools"]]
        summary["expected_missing"] = missing
        if args.format == "json":
            print(json.dumps(summary, indent=2))
        else:
            print(f"{summary['calls']} call(s)")
            for name, t in sorted(summary["tools"].items()):
                codes = ", ".join(f"{k}: {v}" for k, v in sorted(t["status"].items()))
                print(f"  {name}: {t['calls']} ({codes})")
            for n in missing:
                print(f"  expected tool never called: {n}")
            if "assertions" in summary:
                print(checks.render_run_text(summary["assertions"]), end="")
        return max(int(bool(missing)), summary.get("assertions", {}).get("exit_code", 0))
    raise ValueError("choose a subcommand: hotato mock init | serve SPEC | calls LOG")


COMMAND = Command(
    name="mock",
    exit_codes=((0, "completed"),
                (1, "expected tool not called"),
                (2, "bad input")),
    help="a local mock server for the tools your agent calls during a simulated call",
    configure=configure,
    run=run,
    epilog=EXIT_CODES,
)

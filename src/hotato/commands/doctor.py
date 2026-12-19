"""``hotato doctor`` (is this machine ready?) and ``hotato models`` (fetch local model weights)."""

import argparse
import json
import sys

from hotato.commands import Command


def _doctor_configure(parser):
    parser.add_argument("--for", dest="for_commands", action="append", default=[], metavar="COMMAND",
                        help="make the checks COMMAND needs binding (repeatable): exit 1 if one "
                             "is missing, e.g. --for judge")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    # 1.x `hotato doctor CALL.wav`: answered with the line saying `check` replaced it
    parser.add_argument("legacy_input", nargs="?", help=argparse.SUPPRESS)


def _doctor_run(args) -> int:
    from hotato import retire, setup_doctor

    if args.legacy_input:
        row = next(r for r in retire.REMOVED if r.old == "doctor")
        print(retire.notice_text(row), file=sys.stderr)
        return 2

    env = setup_doctor.run_checks(args.for_commands)
    print(json.dumps(env, indent=2) if args.format == "json" else setup_doctor.render_text(env))
    return 0 if env["ok"] else 1


def _models_configure(parser):
    sub = parser.add_subparsers(dest="models_cmd", metavar="{list,pull}")
    sub.required = True
    ls = sub.add_parser("list", help="the models your local server has and the weights in the cache")
    ls.add_argument("--format", choices=("text", "json"), default="text")
    pl = sub.add_parser("pull", help="fetch a model: NAME for your local Ollama, kokoro, or whisper:SIZE")
    pl.add_argument("name", help="an Ollama model (qwen2.5:7b), kokoro, or whisper:SIZE "
                                 "(tiny, base, small, medium, large-v3)")
    pl.add_argument("--format", choices=("text", "json"), default="text")


def _models_run(args) -> int:
    from hotato import setup_doctor

    if args.models_cmd == "list":
        out = setup_doctor.list_models()
        if args.format == "json":
            print(json.dumps(out, indent=2))
            return 0
        if out["server"]:
            print("server  %s: %s" % (out["server"], ", ".join(out["server_models"]) or "no models"))
        else:
            print("server  none: %s" % out.get("server_error", ""))
        for m in out["cached"]:
            print("cached  %s  %s" % (m["model"], m["where"]))
        return 0
    out = setup_doctor.pull(args.name)
    if args.format == "json":
        print(json.dumps(out, indent=2))
    else:
        print("pulled %s -> %s" % (out["model"], out["where"]))
        if out.get("offline"):
            print(out["offline"])
    return 0


COMMANDS = [
    Command(
        name="doctor",
        exit_codes=((0, "ready"),
                    (1, "a requirement for --for is missing"),
                    (2, "invalid request")),
        help="check this machine is ready: Python, results store, local model server, "
             "each command's extra, external tools and cached weights",
        configure=_doctor_configure,
        run=_doctor_run,
        epilog="Exit codes: 0 ready, 1 something --for needs is missing, 2 refuse.",
    ),
    Command(
        name="models",
        exit_codes=((0, "listed or pulled models"),
                    (2, "bad input or unavailable model")),
        help="list or pull local model weights (an Ollama model, Kokoro voices, Whisper)",
        configure=_models_configure,
        run=_models_run,
        epilog="A pull downloads only when you run it. Exit codes: 0 done, 2 refuse.",
    ),
]

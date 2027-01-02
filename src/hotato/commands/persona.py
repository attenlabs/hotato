"""``hotato persona``: build the simulated caller's persona (accent, background, line,
interruption style, emotion) and list the choices.

The persona file it writes is applied with ``hotato simulate --persona FILE``.
"""

from __future__ import annotations

import json

from hotato.commands import Command

from .._advice import quote_path

EXIT_CODES = "Exit codes: 0 = done, 2 = an unknown choice or bad input."


def configure(parser):
    sub = parser.add_subparsers(dest="persona_cmd", metavar="build|list")
    b = sub.add_parser("build", epilog=EXIT_CODES, help="write a persona file",
                       description="Compose a persona from plain choices and write it as JSON.")
    b.add_argument("name", help="the persona's name, e.g. angry-commuter")
    b.add_argument("--accent", default=None, help="an accent label (see `hotato persona list`)")
    b.add_argument("--background", default=None,
                   help="background setting: quiet, office, cafe, call-centre, street, car, crowd, "
                        "wind, or file (clips from --noise-dir at simulate time)")
    b.add_argument("--snr-db", type=float, default=None, help="signal-to-noise ratio of the background")
    b.add_argument("--noise-category", default=None, help="(--background file) folder under the noise dir")
    b.add_argument("--line", default=None, help="the phone line: clean, phone, landline, poor")
    b.add_argument("--interruption", default=None, help="none, occasional or frequent")
    b.add_argument("--emotion", default=None,
                   help="delivery: neutral, calm, frustrated, angry, anxious, sad, confused, "
                        "impatient, elderly (a speaking-rate multiplier and a pitch shift)")
    b.add_argument("--rate", type=float, default=None, help="base speaking rate (1.0 = normal)")
    b.add_argument("--engine", default=None, choices=("tone", "piper", "kokoro"),
                   help="voice engine (default: the simulate run's --tts)")
    b.add_argument("--language", default=None,
                   help="the caller's language as a locale (e.g. es-ES, fr-FR, ja-JP; see `persona list`); "
                        "picks a Kokoro voice, so the scenario's scripted lines must be in that language")
    b.add_argument("--dtmf", action="append", default=None, metavar="DIGITS@SEC",
                   help="keypad presses at a time, e.g. 1234#@4.5 (repeatable); rendered as "
                        "ITU-T Q.23 tones with --audio")
    b.add_argument("--ivr-path", default=None, metavar="KEYS",
                   help="an IVR menu path as comma-separated key presses, e.g. 1,3,2")
    b.add_argument("--ivr-at", type=float, default=None, metavar="SEC",
                   help="when the first IVR press happens")
    b.add_argument("--voice", default=None, help="a specific Piper or Kokoro voice id")
    b.add_argument("--out", default=None, metavar="FILE", help="write here (default: print)")
    b.add_argument("--force", action="store_true", help="overwrite --out")
    b.add_argument("--format", default="text", choices=["text", "json"],
                   help="output format (default text); json prints the persona, or with --out "
                        "the path and the persona")
    li = sub.add_parser("list", epilog=EXIT_CODES, help="list the accents, backgrounds, lines, interruption styles "
                                     "and emotions")
    li.add_argument("--format", default="text", choices=["text", "json"])


def _menu():
    from hotato.sim import persona as P

    return {
        "accents": P.accents(),
        "languages": P.languages(),
        "backgrounds": {k: {"kind": v[0], "snr_db": v[1]} for k, v in P.BACKGROUNDS.items()},
        "lines": list(P.LINES),
        "interruptions": list(P.INTERRUPTIONS),
        "emotions": {k: {"rate_multiplier": v[0], "semitones": v[1]} for k, v in P.EMOTIONS.items()},
    }


def run(args) -> int:
    import os

    from hotato.sim import persona as P

    if args.persona_cmd == "list":
        m = _menu()
        if args.format == "json":
            print(json.dumps(m, indent=2))
            return 0
        print("accents:       " + ", ".join(m["accents"]))
        print("languages:     " + ", ".join(m["languages"]))
        print("backgrounds:   " + ", ".join(f"{k} ({v['kind']} {v['snr_db']:g} dB)"
                                            for k, v in m["backgrounds"].items()) + ", file")
        print("lines:         " + ", ".join(m["lines"]))
        print("interruptions: " + ", ".join(m["interruptions"]))
        print("emotions:      " + ", ".join(f"{k} (x{v['rate_multiplier']:g}, {v['semitones']:+g} st)"
                                            for k, v in m["emotions"].items()))
        return 0
    if args.persona_cmd != "build":
        raise ValueError("choose a subcommand: hotato persona build NAME ... | hotato persona list")
    persona = P.build_persona(
        args.name, accent=args.accent, background=args.background, snr_db=args.snr_db,
        noise_category=args.noise_category, line=args.line, interruption=args.interruption,
        emotion=args.emotion, rate=args.rate, engine=args.engine, voice_id=args.voice,
        language=args.language,
        dtmf=args.dtmf, ivr_path=args.ivr_path.split(",") if args.ivr_path else None,
        ivr_at_s=args.ivr_at)
    text = json.dumps(persona, indent=2) + "\n"
    as_json = args.format == "json"
    if not args.out:
        print(text, end="")
        return 0
    if os.path.exists(args.out) and not args.force:
        raise ValueError(f"{args.out} exists; pass --force to overwrite")
    with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    if as_json:
        print(json.dumps({"kind": "persona-build", "path": args.out, "persona": persona}, indent=2))
        return 0
    print(f"wrote persona {persona['name']}: {args.out}")
    print(f"next: hotato simulate SCENARIO --persona {quote_path(args.out)} --audio --out ./sim")
    return 0


COMMAND = Command(
    name="persona",
    exit_codes=((0, "listed choices or built a persona"),
                (2, "unknown choice or bad input")),
    help="build the simulated caller's persona: accent, background, line, interruptions, emotion",
    configure=configure,
    run=run,
    epilog=EXIT_CODES,
)

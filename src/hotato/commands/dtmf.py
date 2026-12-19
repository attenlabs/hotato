"""``hotato dtmf decode``: read the keypad presses out of a call recording, to check
what a simulated caller (or a real one) sent."""

from __future__ import annotations

import json

from hotato.commands import Command


def configure(parser):
    sub = parser.add_subparsers(dest="dtmf_cmd", metavar="decode")
    d = sub.add_parser("decode", help="list the DTMF keys in a WAV file with their times")
    d.add_argument("wav")
    d.add_argument("--expect", default=None, metavar="KEYS",
                   help="exit 1 unless the decoded keys equal these, e.g. 1234#")
    d.add_argument("--format", default="text", choices=["text", "json"])


def run(args) -> int:
    from hotato.sim import dtmf_check

    if args.dtmf_cmd != "decode":
        raise ValueError("choose a subcommand: hotato dtmf decode FILE.wav")
    keys, rate = dtmf_check.decode_wav(args.wav)
    seq = "".join(k for k, _ in keys)
    ok = args.expect is None or seq == args.expect
    if args.format == "json":
        print(json.dumps({"kind": "dtmf-decode", "sample_rate": rate, "keys": seq,
                          "presses": [{"key": k, "at_s": t} for k, t in keys],
                          "expected": args.expect, "match": ok}, indent=2))
    else:
        print(f"keys: {seq or '(none)'}")
        for k, t in keys:
            print(f"  {k} at {t:.2f} s")
        if args.expect is not None:
            print("match" if ok else f"mismatch: expected {args.expect}")
    return 0 if ok else 1


COMMAND = Command(
    name="dtmf", help="read the keypad presses out of a recording",
    exit_codes=((0, "decoded and any expectation matched"),
                (1, "digits did not match --expect"),
                (2, "bad input")),
    configure=configure, run=run,
    epilog="Exit codes: 0 done (and --expect matched), 1 --expect did not match, 2 bad input.",
)

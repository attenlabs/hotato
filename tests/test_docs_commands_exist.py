"""Every `hotato ...` command the docs teach must parse against the real CLI.

A mutation test on 9 Dec 2026 put a made-up `hotato replay --contracts ...
--agent ...` into README shell block 6: make ready, gen-check and the full
suite all passed. This test reads every shell block in README.md,
README.pypi.md and docs/ (docs/retired/ teaches retired commands on purpose)
and checks each `hotato` line against the capability manifest that `hotato
describe` prints: the subcommand exists and every --flag is one it accepts.
It reuses scripts/truth_check.py's parser, so the live-site check and this
offline check judge a command the same way.

KNOWN_DRIFT is a ratchet. It lists the lines that were already wrong when the
test landed (most teach flags `hotato check` no longer accepts). A new wrong
line fails; a listed line that is fixed or removed also fails, so the list only
shrinks. Fix the doc, then delete its entry.
"""

import glob
import importlib.util
import os
import re
import shlex

from hotato import cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FENCE = re.compile(r"^[ \t]*```(?:bash|sh|shell|console)[ \t]*\n(.*?)^[ \t]*```",
                   re.S | re.M)

# (file, full normalised command: whitespace collapsed, line continuations joined)
KNOWN_DRIFT = {
    ('docs/AB.md', "hotato prove --ab --contracts contracts --agent-a 'cmd:python agent.py --config v1.json' --agent-b 'cmd:python agent.py --config v2.json' --variants 10"),
    ('docs/BAD-CALL-TO-CI.md', 'hotato prove --before bad-call.wav --after new-take.wav --onset 42.18 --expect yield'),
    ('docs/CI.md', 'hotato check baseline.wav --onset 3.0 --expect yield --format json --no-fail'),
    ('docs/CI.md', 'hotato check call.wav --onset 3.0 --expect yield --format json --no-fail'),
    ('docs/CI.md', 'hotato check candidate.wav --onset 3.0 --expect yield --format json --no-fail'),
    ('docs/CI.md', 'hotato check your_call.wav --expect yield --format json --no-fail'),
    ('docs/DIARIZE.md', 'hotato check call.wav --trust-only --diarize'),
    ('docs/DIARIZE.md', 'hotato pin --mono call.wav --diarize --onset 3.0 --expect yield --id mono-001 --out contracts'),
    ('docs/EVIDENCE-PACK.md', 'hotato check --demo --all --no-open --format text'),
    ('docs/REPORTS.md', 'hotato check call.wav --embed-audio --out report.html'),
    ('docs/REPORTS.md', 'hotato check call.wav --format csv --out research/'),
    ('docs/REPORTS.md', 'hotato check call.wav --format md --out report.md'),
    ('docs/REPORTS.md', 'hotato check call.wav --onset 3 --expect yield --base base.json --out report.html'),
    ('docs/TRANSCRIBE.md', 'hotato check call.wav --transcribe'),
    ('docs/TRANSCRIBE.md', 'hotato check call.wav --transcribe --format json'),
    ('docs/TRANSCRIBE.md', 'hotato check call.wav --transcribe --transcribe-model small.en --transcribe-device cpu'),
    ('docs/latency-waterfall.md', 'hotato check src/hotato/data/audio/01-hard-interruption.example.wav --otel tests/data/otel/demo-trace.otel.jsonl --format md --out report.md --no-fail'),
}


def _truth_check():
    path = os.path.join(ROOT, "scripts", "truth_check.py")
    spec = importlib.util.spec_from_file_location("hotato_truth_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _doc_files():
    files = ["README.md", "README.pypi.md"]
    # Keys use forward slashes on every OS, so the allow-list and the
    # docs/retired/ skip also match on Windows.
    files += sorted(os.path.relpath(p, ROOT).replace(os.sep, "/") for p in
                    glob.glob(os.path.join(ROOT, "docs", "**", "*.md"), recursive=True))
    return [f for f in files if not f.startswith("docs/retired/")]


def _commands(tc, rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        text = fh.read()
    for m in FENCE.finditer(text):
        block = re.sub(r"\\\n\s*", " ", m.group(1))
        for line in block.splitlines():
            cmd = tc.normalize(line.strip())
            if not cmd:
                continue
            # The first command of a pipeline or chain is the hotato one.
            cmd = " ".join(re.split(r"\s(?:\||&&|;|>|2>)\s?", cmd)[0].split())
            try:
                tokens = shlex.split(cmd)[1:]
            except ValueError:
                continue
            # Printed output ("hotato check: file.wav ...") and placeholders
            # like <yield|hold> are not commands to parse.
            if not tokens or tokens[0].endswith(":") or any("|" in t for t in tokens):
                continue
            yield cmd, tokens


def _problems():
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    found = {}
    for rel in _doc_files():
        for cmd, tokens in _commands(tc, rel):
            name, rest = tc.resolve(tokens, index)
            why = ("no such subcommand" if name is None
                   else "; ".join(tc.parse_problems(name, rest, index)))
            if why:
                found[(rel, cmd)] = f"{rel}: `{cmd}`: {why}"
    return found


def test_docs_teach_only_commands_and_flags_the_cli_accepts():
    found = _problems()
    new = sorted(v for k, v in found.items() if k not in KNOWN_DRIFT)
    assert not new, ("docs teach commands or flags the CLI rejects "
                     "(fix the doc, or the CLI):\n  " + "\n  ".join(new))


def test_a_new_bad_flag_on_an_allow_listed_command_is_caught():
    # Keyed on the full command, so appending a bad flag to a listed line is a
    # new key and cannot hide behind the listed entry's first 60 characters.
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    rel, listed = sorted(KNOWN_DRIFT)[0]
    mutant = listed + " --no-such-flag-xyz"
    assert (rel, mutant) not in KNOWN_DRIFT
    assert mutant[:60] == listed[:60]
    name, rest = tc.resolve(shlex.split(mutant)[1:], index)
    assert "no-such-flag-xyz" in "; ".join(tc.parse_problems(name, rest, index))
    # and the found-key logic treats it as new
    found = {(rel, mutant): "x"}
    assert [k for k in found if k not in KNOWN_DRIFT]


def test_known_drift_list_only_shrinks():
    fixed = sorted(KNOWN_DRIFT - set(_problems()))
    assert not fixed, ("these KNOWN_DRIFT entries no longer occur; delete them "
                       "from the list:\n  " + "\n  ".join(map(str, fixed)))


def test_the_check_catches_a_made_up_command():
    # The 9 Dec mutant, kept as a canary: if this ever passes, the check is blind.
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    for line, bad in [
        ("hotato replay --contracts contracts --agent 'cmd:python a.py'", True),
        ("hotato check call.wav --no-such-flag", True),
        ("hotato check --demo --platform vapi", False),
        ("uvx --from hotato hotato prove --contracts contracts", False),
    ]:
        name, rest = tc.resolve(shlex.split(tc.normalize(line))[1:], index)
        is_bad = name is None or bool(tc.parse_problems(name, rest, index))
        assert is_bad is bad, line

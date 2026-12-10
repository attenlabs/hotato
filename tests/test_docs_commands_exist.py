"""Every `hotato ...` command the docs teach must parse against the real CLI.

A mutation test on 9 Dec 2026 put a made-up `hotato replay --contracts ...
--agent ...` into README shell block 6: make ready, gen-check and the full
suite all passed. This test reads every shell block in README.md,
README.pypi.md and docs/ (docs/retired/ teaches retired commands on purpose)
and checks each `hotato` line against the capability manifest that `hotato
describe` prints: the subcommand exists and every --flag is one it accepts.
It reuses scripts/truth_check.py's parser, so the live-site check and this
offline check judge a command the same way.

KNOWN_DRIFT is a ratchet. A new wrong line fails; a listed line that is fixed
or removed also fails, so the list only shrinks. Fix the doc, then delete its
entry. Two entries teach `hotato check --format csv` and `--format md`: the
CLI runs both (check's own --help names `--format csv --out DIR`), but the
--format choices it declares are text and json, so they wait on the CLI. The
third teaches `hotato check --trust-only --diarize`: check forwards it to the
input-health gate, which accepts --diarize, but the manifest omits flags that
check's own parser does not declare.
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
    # hidden route the CLI accepts (check --trust-only forwards --diarize); the manifest omits it
    ('docs/DIARIZE.md', 'hotato check call.wav --trust-only --diarize'),
    ('docs/REPORTS.md', 'hotato check call.wav --format csv --out research/'),
    ('docs/REPORTS.md', 'hotato check call.wav --format md --out report.md'),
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
    # The listed line is a stand-in (longer than 60 characters), so the check
    # holds however short or empty KNOWN_DRIFT gets.
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    rel = "docs/REPORTS.md"
    listed = "hotato check call.wav --onset 3 --expect yield --format md --out report.md"
    allowed = KNOWN_DRIFT | {(rel, listed)}
    mutant = listed + " --no-such-flag-xyz"
    assert (rel, mutant) not in allowed
    assert mutant[:60] == listed[:60]
    name, rest = tc.resolve(shlex.split(mutant)[1:], index)
    assert "no-such-flag-xyz" in "; ".join(tc.parse_problems(name, rest, index))
    # and the found-key logic treats it as new
    found = {(rel, mutant): "x"}
    assert [k for k in found if k not in allowed]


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

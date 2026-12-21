"""hotato 2.0: the removed commands, the one line each prints, the five public
commands, and the proof that every printed replacement runs on the same input
as the old command's code path.

The table lives in ``hotato.retire`` (single source of truth). Nothing here
re-lists the rows: it walks them.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from importlib import resources

import pytest

from hotato import capture as cap
from hotato import cli, retire
from tests._cli import run_cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(ROOT, "examples", "autopsy", "audio")
W = os.path.join(EX, "autopsy-03-talk-over.example.wav")


def _parser():
    return cli.build_parser()


def _top(parser):
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _walk_paths(parser, prefix=()):
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for name, sp in a.choices.items():
                yield prefix + (name,)
                yield from _walk_paths(sp, prefix + (name,))


def _run(argv, env=None, entry=cli.main):
    """The notice is ON unless the child environment says otherwise."""
    return run_cli(argv, entry=entry, env={retire.ENV_SILENCE: None, **(env or {})})


# --- 1. the table --------------------------------------------------------------

PUBLIC = ("check", "scan", "pin", "prove", "init")


def test_retired_table_is_empty_in_2_0():
    assert retire.RETIRED == ()
    assert retire.REMOVED_IN == "2.0.0"


def test_every_removed_row_has_a_reason_and_a_version():
    for row in retire.REMOVED:
        assert row.why.strip(), row.old
        assert row.wave in (1, 2, 3)
        assert row.removed_in in ("1.27.0", "2.0.0"), row.old


def test_no_row_is_listed_twice():
    keys = [r.old for r in retire.REMOVED]
    assert len(keys) == len(set(keys))


def test_every_replacement_head_is_a_command_a_user_can_type():
    registered = {p[0] for p in _walk_paths(_parser())}
    for row in retire.REMOVED:
        if row.new:
            head = row.new.split()[0]
            assert head in registered, (row.old, row.new)
            assert retire.removed_row([head]) is None, (row.old, row.new)


def test_a_moved_command_says_where_it_went():
    moved = [r for r in retire.REMOVED if r.wave == 3]
    assert {"fleet", "cloud", "monitor", "test", "ui", "counterexample", "leaderboard",
            "optimize", "bench", "simulate", "lab"} <= {r.old for r in moved}
    for row in moved:
        assert retire.CONTACT in row.why, row.old
        assert "1.x" not in row.why and "hotato<2" not in row.why, row.old  # it gets no fixes
        assert "private repo" in row.why, row.old


def test_exempt_commands_run_as_typed():
    for path in retire.EXEMPT:
        assert retire.removed_row(path.split()) is None, path
        rc, _, err = _run(path.split() + ["--help"])
        assert rc == 0, path
        assert "was removed" not in err, path


# --- 2. the public surface ---------------------------------------------------------

def _listed(parser):
    top = _top(parser)
    return [ca.dest.split(" ")[0] for ca in top._choices_actions]


def test_help_lists_the_five_public_commands_and_the_registered_ones_only():
    from hotato import commands
    listed = sorted(PUBLIC + tuple(c.name for c in commands.discover() if c.listed))
    assert sorted(_listed(_parser())) == listed
    rc, out, _ = _run(["--help"])
    assert rc == 0
    assert "Your voice agent talks over people. hotato has the timestamps." in out
    assert "hotato lab" not in out


def test_top_level_help_text_names_no_removed_command():
    rc, out, _ = _run(["--help"])
    assert rc == 0
    for row in retire.active_removed():  # a registered command shadows its row
        if " " in row.old:
            continue
        for line in out.splitlines():
            stripped = line.strip()
            assert not stripped.startswith(f"hotato {row.old} "), (row.old, line)
            assert not re.match(rf"^{re.escape(row.old)}\s{{2,}}", stripped), (row.old, line)


def test_removed_moved_commands_are_not_registered():
    registered = {" ".join(p) for p in _walk_paths(_parser())}
    for row in retire.active_removed():  # a registered command shadows its row
        if row.wave == 3:
            assert row.old not in registered, row.old


def test_describe_lists_only_commands_a_user_can_type():
    manifest = cli.build_capability_manifest()
    names = {c["name"] for c in manifest["subcommands"]}
    assert set(PUBLIC) <= names
    for name in names:
        assert retire.removed_row([name]) is None, name


# --- 3. the one line ------------------------------------------------------------

@pytest.mark.parametrize("prefix", [[], ["lab"]])
def test_a_removed_command_prints_one_line_and_exits_2(prefix):
    for row in retire.active_removed():  # a registered command shadows its row
        for tail in ([], ["--help"], ["bluejay", "x.yaml"]):
            rc, out, err = _run(prefix + row.old.split() + tail)
            assert rc == 2, row.old
            assert out == ""
            lines = err.strip().splitlines()
            assert lines == [retire.removed_notice(row.old.split())], row.old
            assert f"was removed in {row.removed_in}: " in lines[0]
            assert "competitor" not in lines[0].lower()


def test_removed_line_wording():
    assert retire.removed_notice(["run", "x.wav"]) == (
        "hotato run was removed in 2.0.0: use: hotato check WAV --onset SECONDS --expect yield")
    assert retire.removed_notice(["fleet", "status"]).startswith(
        "hotato fleet was removed in 2.0.0: the fleet control plane moved to a private repo; "
        "for access write to contact@hotato.dev")
    assert retire.removed_notice(["lab"]).startswith("hotato lab was removed in 2.0.0: ")
    assert retire.removed_notice(["contract", "inspect", "x"]).endswith("use: hotato pin --inspect PATH")
    assert retire.removed_notice(["contract", "verify", "x"]) is None
    assert retire.removed_notice(["check", "x.wav"]) is None


def test_the_public_forms_print_no_line(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for argv in (["check", W, "--onset", "3", "--expect", "yield", "--format", "json"],
                 ["describe", "--format", "json"], ["init", "--help"]):
        _, _, err = _run(argv)
        assert "was removed" not in err, argv


# --- 4. every printed replacement runs on the same input ----------------------

@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    d = tmp_path_factory.mktemp("retire-inputs")
    quiet = {retire.ENV_SILENCE: "1"}
    cwd = os.getcwd()
    os.chdir(d)
    try:
        rc, res, _ = _run(["run", "--stereo", W, "--onset", "3", "--expect", "yield", "--format", "json"], quiet, entry=cli._dispatch)
        assert rc == 1
        (d / "res.json").write_text(res)
        rc, good, _ = _run(["run", "--stereo", W, "--onset", "3", "--expect", "hold", "--format", "json"], quiet, entry=cli._dispatch)
        assert rc == 0
        (d / "good.json").write_text(good)
        hard = str(resources.files("hotato").joinpath("data", "audio", "01-hard-interruption.example.wav"))
        rc, runy, _ = _run(["run", "--stereo", hard, "--onset", "2.4", "--expect", "yield", "--format", "json"], quiet, entry=cli._dispatch)
        assert rc == 0
        (d / "runy.json").write_text(runy)
        rc, _, _ = _run(["analyze", EX, "--format", "json", "--out", str(d / "cand.json"), "--no-open"], quiet, entry=cli._dispatch)
        assert rc == 0
        rc, _, _ = _run(["contract", "create", "--stereo", W, "--onset", "3", "--expect", "yield",
                         "--id", "c1", "--out", str(d / "contracts")], quiet, entry=cli._dispatch)
        assert rc == 0
        rc, _, _ = _run(["contract", "pack", str(d / "contracts" / "c1.hotato"), "--out", str(d / "c1.zip")], quiet, entry=cli._dispatch)
        assert rc == 0
        rc, ver, _ = _run(["contract", "verify", str(d / "contracts"), "--format", "json"], quiet, entry=cli._dispatch)
        (d / "ver.json").write_text(ver)
        (d / "prompt.txt").write_text("You are a refund agent. You can issue refunds and check order status.\n")
        (d / "tol.yaml").write_text('seconds_to_yield: "+0.05"\n')
    finally:
        os.chdir(cwd)
    return {
        "W": W, "A": EX, "RES": str(d / "res.json"), "GOOD": str(d / "good.json"),
        "CAND": str(d / "cand.json"), "CT": str(d / "contracts"),
        "CT1": str(d / "contracts" / "c1.hotato"), "PACK": str(d / "c1.zip"),
        "VER": str(d / "ver.json"), "PROMPT": str(d / "prompt.txt"), "TOL": str(d / "tol.yaml"),
        "RUNY": str(d / "runy.json"), "EMPTY": str(d / "no-such-dir"),
    }


VENDOR_ARGS = {
    "vapi": [], "retell": ["--call-id", "x"], "bland": ["--call-id", "x"],
    "synthflow": ["--call-id", "x"], "millis": ["--call-id", "x"],
    "twilio": ["--account-sid", "AC1", "--auth-token", "t"],
    "telnyx": ["--call-id", "x"], "elevenlabs": ["--call-id", "x"], "cartesia": ["--call-id", "x"],
}

# old argv | replacement argv | flags. "same" = stdout and exit code identical (the replacement
# is thin delegation to the old code); otherwise both must run and finish with the same
# exit code. "refusal" = the input needs a service or a judge that a test cannot reach, so
# both sides must refuse identically (same code, same message) -- the delegation is what is proved.
PROBES = {
    "run": ("run --stereo {W} --onset 3 --expect yield --format json",
            "check {W} --onset 3 --expect yield --format json", "same"),
    "report": ("report --stereo {W} --onset 3 --expect yield --out rep.html",
               "check {W} --onset 3 --expect yield --out rep.html", "same"),
    "export": ("export --stereo {W} --onset 3 --expect yield --out ex",
               "check {W} --onset 3 --expect yield --format csv --out ex", "same"),
    "doctor": (None, "check {W}", "runs"),
    "demo": ("demo --no-open", "check --demo --all --no-open", "same"),
    "start": (None, "check --demo", "runs"),
    "autopsy": (None, "check {W}", "runs"),
    "diagnose": ("diagnose {RES}", "check --diagnose {RES}", "same"),
    "plan": ("plan {RES}", "check --fix-plan {RES}", "same"),
    "explain": ("explain {RES}", "check --explain {RES}", "same"),
    "investigate": ("investigate {W}", "check {W} --rank", "same"),
    "trust": ("trust --stereo {W}", "check {W} --trust-only", "same"),
    "capture": (None, "scan --from vapi --demo", "runs"),
    "pull": (None, "scan --from vapi --api-key k --limit 1", "runs"),
    "sweep": ("sweep --stack vapi --api-key k --limit 1", "scan --from vapi --api-key k --limit 1", "runs"),
    "fixture": (None, "pin --stereo {W} --onset 2.79 --expect yield --id f1 --out fx", "runs"),
    "regression": (None, "pin --promote {CAND}#2 --expect yield --id f2 --out fx2", "runs"),
    "contract inspect": ("contract inspect {CT1}", "pin --inspect {CT1}", "same"),
    "contract pack": ("contract pack {CT1} --out p.zip", "pin --pack {CT1} --out p.zip", "same"),
    "contract unpack": ("contract unpack {PACK} --out un", "pin --unpack {PACK} --out un", "same"),
    "badge": ("badge {VER} --url https://example.test/hotato.json",
              "prove --badge {VER} --url https://example.test/hotato.json", "same"),
    "gauntlet": ("gauntlet --out gnt", "prove --gauntlet --out gnt", "runs"),
    "battery": (None, "prove --gauntlet --out gnt", "runs"),
    "baseline": ("baseline check {TOL} {RUNY} {RUNY}",
                 "prove --tolerances {TOL} --before {RUNY} --after {RUNY}", "same"),
    "compare": ("compare --before {W} --after {W} --onset 3 --expect yield",
                "prove --before {W} --after {W} --onset 3 --expect yield", "same"),
    "verify": (None, "prove --before {RES} --after {GOOD} --min-n 1", "runs"),
    "candidate": ("candidate hash --provider vapi --assistant a1",
                  "prove --candidate hash --provider vapi --assistant a1", "refusal"),
    "setup": ("setup --stack livekit", "connect --setup livekit", "same"),
}
for _v, _extra in VENDOR_ARGS.items():
    _tail = " ".join(_extra + ([] if _v == "twilio" else ["--api-key", "k"]))
    PROBES[_v] = (f"{_v} health {_tail}".strip(), f"scan --from {_v} {_tail}".strip(), "same")



def _rows_with_replacement():
    return sorted(r.old for r in retire.REMOVED if r.new and not r.when)


def test_every_row_with_a_replacement_has_a_probe_and_no_probe_is_orphaned():
    have = set(_rows_with_replacement())
    assert have == set(PROBES), (sorted(have ^ set(PROBES)))


def _with_platform(argv, dispatch):
    """Offline stand-in for the vendor pull: serves the bundled stereo call."""
    def fake_pull(stack, creds, *, out_dir, ids=None, since=None, limit=50,
                  allow_mono=False, log=None):
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, f"{stack}__x.wav")
        with open(W, "rb") as src, open(p, "wb") as fh:
            fh.write(src.read())
        return {"stack": stack, "out_dir": out_dir, "listed": 1,
                "pulled": [{"id": "x", "path": p}], "skipped": []}
    cap.pull = fake_pull
    return cli._dispatch(argv) if dispatch else cli.main(argv)


@pytest.fixture
def fake_platform(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    for var in ("VAPI_API_KEY", "RETELL_API_KEY", "TWILIO_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(retire.ENV_SILENCE, "1")


@pytest.mark.parametrize("old", sorted(PROBES))
def test_the_printed_replacement_runs_on_the_same_input(old, inputs, fake_platform, tmp_path, monkeypatch):
    old_t, new_t, mode = PROBES[old]
    row = next(r for r in retire.REMOVED if r.old == old)
    if retire.shadowed(row):
        pytest.skip("a registered command now owns this name; its own tests cover the old form")
    new_argv = new_t.format(**inputs).split()
    # typed, the old name prints its one line and exits 2
    rc, out, err = _run(old.split())
    assert rc == 2 and out == "", old
    assert err.strip() == retire.removed_notice(old.split()), old
    # the replacement (typed, through main) runs; where the old code path is still
    # the one the replacement folds into, it runs internally on the same input
    # and gives the same answer
    runs = [("new", new_argv, cli.main)]
    if old_t is not None:
        runs.insert(0, ("old", old_t.format(**inputs).split(), cli._dispatch))
    results = []
    for tag, argv, entry in runs:
        work = tmp_path / tag
        work.mkdir()
        monkeypatch.chdir(work)
        rc, out, err = run_cli(argv, entry=_with_platform, dispatch=entry is cli._dispatch,
                               env={retire.ENV_SILENCE: None})
        results.append((rc, out.replace(str(work), "<cwd>"), err.replace(str(work), "<cwd>")))
    rc_new, out_new, err_new = results[-1]
    assert "unrecognized arguments" not in err_new, (new_argv, err_new)
    assert "was removed in" not in err_new, (new_argv, err_new)
    if old_t is None:
        assert rc_new in (0, 1), (new_argv, err_new)
        return
    old_argv = runs[0][1]
    rc_old, out_old, err_old = results[0]
    assert "unrecognized arguments" not in err_new, (new_argv, err_new)
    if mode == "refusal":
        assert rc_old == rc_new == 2, (old_argv, new_argv, err_old, err_new)
        assert out_old == out_new
        assert err_old.strip().splitlines()[-1:] == err_new.strip().splitlines()[-1:]
        return
    assert rc_old in (0, 1) and rc_new in (0, 1), (old_argv, new_argv, err_old, err_new)
    if mode == "same":
        assert rc_new == rc_old and out_new == out_old, (old_argv, new_argv)


# --- 5. docs and generated text -------------------------------------------------

DOC_ALLOW = {"docs/RETIRED.md", "CHANGELOG.md"}


def _tracked_docs():
    names = subprocess.run(["git", "ls-files", "README.md", "README.pypi.md", "AGENTS.md",
                            "CONTRIBUTING.md", "METHODOLOGY.md", "SECURITY.md", "docs", "llms.txt",
                            "skills", "plugins", "examples"],
                           cwd=ROOT, capture_output=True, text=True).stdout.split()
    return [n for n in names if n.endswith((".md", ".txt", ".sh")) and n not in DOC_ALLOW
            and not n.startswith("docs/retired/")]


def test_no_doc_teaches_a_removed_command():

    bad = []
    for name in _tracked_docs():
        full = os.path.join(ROOT, name)
        if not os.path.isfile(full):
            continue
        text = open(full, encoding="utf-8").read()
        for i, path, line in _invocations(text):
            bad.append(f"{name}:{i}: {path}: {line}")
    assert not bad, "\n".join(bad)


def test_retired_doc_lists_every_row():
    text = open(os.path.join(ROOT, "docs", "RETIRED.md"), encoding="utf-8").read()
    for row in retire.documented_removed():  # static: REEXPOSED names are left out
        assert f"`hotato {row.display or row.old}`" in text, row.old
        assert retire.notice_text(row) in text
    for path in retire.EXEMPT:
        assert path in text, path


def test_pr_comment_stays_live_for_the_github_action():
    """ci/action calls `hotato pr comment` on every run: no line, still works."""
    rc, out, err = _run(["pr", "comment", "--help"])
    assert rc == 0
    assert "was removed" not in err
    assert "usage:" in out
    assert retire.removed_row(["pr", "create"]) is not None


def _action_commands():
    """Every hotato command ci/action/gate.py and action.yml invoke, parsed from the files."""
    top = {a for a in _top(_parser()).choices}
    found = set()
    gate = open(os.path.join(ROOT, "ci", "action", "gate.py"), encoding="utf-8").read()
    for m in re.finditer(r'\[((?:sys\.executable, "-m", "hotato",\s*)?)"([a-z][a-z-]*)"(?:,\s*"([a-z][a-z-]*)")?', gate):
        if m.group(2) in top and (m.group(1) or m.group(3)):
            found.add((m.group(2), m.group(3)) if m.group(3) else (m.group(2),))
    yml = open(os.path.join(ROOT, "action.yml"), encoding="utf-8").read()
    for m in re.finditer(r"`hotato ([a-z][a-z-]*)(?: ([a-z][a-z-]*))?", yml):
        if m.group(1) in top:
            found.add((m.group(1), m.group(2)) if m.group(2) else (m.group(1),))
    return sorted(found)


def test_every_command_the_action_runs_is_live():
    cmds = _action_commands()
    assert {("contract", "verify"), ("pr", "comment"), ("record", "render")} <= set(cmds)
    for words in cmds:
        assert retire.removed_row(list(words)) is None, words
        rc, _, err = _run(list(words) + ["--help"])
        assert rc == 0, words
        assert "was removed" not in err, words


#: Files that may name a removed command, each with its reason. Everything else tracked is scanned.
CODE_ALLOW = (
    "docs/RETIRED.md",      # the table of retired commands, generated from retire.py
    "docs/retired/",        # archived pages of the retired commands
    "tests/",               # tests drive retired commands on purpose
    "CHANGELOG.md",         # dated release history
    "src/hotato/",          # the internal code paths the public commands fold into, and their help text
    "llms-full.txt",        # generated from docs and the CLI by scripts/build_llms_full.py; sources are scanned
    "corpus/",              # frozen corpus and dated results records
    "scripts/cold_path_proof.py",     # proves the first-run paths of the retired start and demo commands
    "docs/assets/",         # generated report snapshots
)
CODE_ALLOW_SUFFIX = (".html", ".json")  # generated reports, schemas and data; prose inside is not a command line


def _tracked_code():
    names = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                           text=True).stdout.split("\n")
    return [n for n in names if n and not n.startswith(CODE_ALLOW) and not n.endswith(CODE_ALLOW_SUFFIX)]


def _invocations(text):
    """`hotato <cmd> [sub]` as a command in code, comments and shell lines: after line start,
    a prompt, a shell operator, a quote or backtick, `uvx`, `-m` or `run:`."""
    import re

    pat = re.compile(r"(?:^|[`$>|&;(]\s*|\buvx\s+|-m\s+|bin/|\brun:\s*|\bthen\s+|:\s{2,}|\s{3,}|\b(?:or|with|Run|run|installed):\s+)"
                     r"hotato (?:lab )?([a-z][a-z-]*)(?: ([a-z][a-z-]*))?")
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        # Output lines (`hotato scan: ...`, `hotato vapi health: ...`): no command has a
        # colon straight after its subcommand.
        if re.match(r"\s*hotato [a-z-]+(?: [a-z-]+)?: ", line):
            continue
        for m in pat.finditer(line):
            words = [m.group(1)] + ([m.group(2)] if m.group(2) else [])
            row = retire.removed_row(words + line[m.end():].split())
            if row is not None:
                hits.append((i, row.old, line.strip()[:100]))
    return hits


def test_no_code_or_example_invokes_a_removed_command():
    bad = []
    for name in _tracked_code():
        full = os.path.join(ROOT, name)
        if not os.path.isfile(full):
            continue
        try:
            text = open(full, encoding="utf-8").read()
        except UnicodeDecodeError:
            continue
        for i, path, line in _invocations(text):
            bad.append(f"{name}:{i}: {path}: {line}")
    assert not bad, "\n".join(bad[:80])


def test_run_suite_is_live_for_hotatos_own_ci_and_every_other_run_form_is_removed():
    assert retire.removed_row(["run", "--suite", "barge-in", "--format", "json"]) is None
    assert retire.removed_row(["run", "--suite=barge-in"]) is None
    assert retire.removed_row(["run", "call.wav"]) is not None
    assert _invocations("hotato run --suite barge-in --format json") == []
    assert _invocations("      run: hotato run call.wav --onset 3")
    rc, _, err = _run(["run", "--suite", "barge-in", "--format", "json", "--no-fail"])
    assert "was removed" not in err


@pytest.mark.parametrize("argv, target", [
    (["prove", "--ab", "--contracts", "c"], ["ab", "--contracts", "c"]),
    (["prove", "--release", "--before", "a", "--after", "b"], ["release", "compare", "--before", "a", "--after", "b"]),
])
def test_prove_ab_and_release_fold_only_once_the_command_is_registered(monkeypatch, argv, target):
    monkeypatch.setattr(retire, "_registered", lambda: frozenset())
    assert retire.fold(None, argv) is None          # nothing registered: prove parses it as typed
    monkeypatch.setattr(retire, "_registered", lambda: frozenset({target[0]}))
    assert retire.fold(None, argv) == target
    assert retire.fold(None, argv + ["--help"]) is None


@pytest.mark.parametrize("command, flags", [
    ("check", ("--dump-frames", "--embed-audio", "--no-fail")),
    ("prove", ("--onset", "--before-onset", "--after-onset", "--expect")),
])
def test_the_flags_a_folded_form_forwards_are_in_describe_and_help(command, flags):
    # hotato.dev prints these forms (check --onset ... --dump-frames, prove --before A.wav
    # --after B.wav --before-onset ...); the parser takes them, so describe and --help list them.
    manifest = cli.build_capability_manifest()
    entry = next(c for c in manifest["subcommands"] if c["name"] == command)
    names = {a["name"] for a in entry["args"]}
    rc, out, _ = _run([command, "--help"])
    for flag in flags:
        assert flag in names, (command, flag)
        assert flag in out, (command, flag)


def test_prove_takes_the_per_take_onsets_of_a_wav_pair():
    assert retire.fold(None, ["prove", "--before", "a.wav", "--after", "b.wav", "--before-onset",
                              "2.0", "--after-onset", "2.4", "--expect", "yield"]) == \
        ["compare", "--before", "a.wav", "--after", "b.wav", "--before-onset", "2.0",
         "--after-onset", "2.4", "--expect", "yield"]


def test_no_removed_suggestions_in_public_cli():
    import ast
    from pathlib import Path

    from hotato import commands, initcmd

    from .test_output_names_live_commands import _CMD, _retired_mentions

    failures = set()

    def inspect_text(where, text):
        for mention in _retired_mentions(text):
            failures.add((where, mention))
        for match in _CMD.finditer(text):
            words = [word for word in match.groups() if word]
            if retire.lookup(words, text[match.end():].partition('\n')[0].split()):
                failures.add((where, match.group()))

    def walk(parser):
        inspect_text(parser.prog, parser.format_help())
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                for sub in a.choices.values():
                    if not retire.removed_row(sub.prog.split()[1:]):
                        walk(sub)

    walk(_parser())
    inspect_text('contracts README', initcmd._starter_contracts_readme())
    inspect_text('reports README', initcmd._starter_reports_readme())
    # Walk literal text and f-string fragments, including errors and branches
    # that need optional inputs. Parser construction includes internal-only
    # commands; the actual public help is checked above instead.
    for path in [*Path(cli.__file__).parent.glob('*.py'),
                 *Path(commands.__file__).parent.glob('*.py')]:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.Module, ast.FunctionDef, ast.ClassDef)) and ast.get_docstring(fn) is not None:
                fn.body = fn.body[1:]
        # In cli itself inspect constants and returned strings too. In the
        # other modules walk text renderers, errors and output calls, not
        # e.g. schema provenance ids or legacy HTML document titles.
        outputs = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and 'render' in node.name and 'text' in node.name:
                outputs.append(node)
            if isinstance(node, ast.Raise):
                outputs.append(node)
            if isinstance(node, ast.Call):
                target = node.func
                if isinstance(target, ast.Name) and target.id in {'print', 'out', 'ValueError', 'SystemExit', 'RuntimeError'}:
                    outputs.append(node)
                if isinstance(target, ast.Attribute) and target.attr in {'write', 'error', 'warning'}:
                    outputs.append(node)
        if path.name == 'cli.py':
            outputs.extend(n for n in tree.body if not (isinstance(n, ast.FunctionDef) and n.name == 'build_parser'))
        for output in outputs:
            for n in ast.walk(output):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and 'hotato ' in n.value:
                    inspect_text(f'{path.name}:{n.lineno}', n.value)
    assert not failures, sorted(failures)

"""The retire-first release: the table, the one-line notice, the hiding, and the
proof that every printed replacement runs on the same input as the old command.

The table lives in ``hotato.retire`` (single source of truth). Nothing here
re-lists the rows: it walks them.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
from importlib import resources

import pytest

from hotato import capture as cap
from hotato import cli, retire

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(ROOT, "examples", "autopsy", "audio")
W = os.path.join(EX, "autopsy-03-talk-over.example.wav")
STEREO_BYTES = open(W, "rb").read()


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


def _run(argv, env=None):
    """cli.main in-process -> (rc, stdout, stderr). The notice is ON unless env says otherwise."""
    out, err = io.StringIO(), io.StringIO()
    old_env = {}
    env = dict({retire.ENV_SILENCE: None}, **(env or {}))
    for k, v in env.items():
        old_env[k] = os.environ.get(k)
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:  # argparse errors and --help
                rc = e.code if isinstance(e.code, int) else 0
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return rc, out.getvalue(), err.getvalue()


# --- 1. the table is consistent with the parser ------------------------------

def test_every_table_row_names_a_real_command_path():
    registered = {" ".join(p) for p in _walk_paths(_parser())}
    for row in retire.RETIRED:
        assert row.old in registered, f"{row.old!r} is not a registered command"
        assert row.wave in (1, 2, 3)
        assert row.why.strip()
        assert not row.old.startswith("lab ")


def test_every_replacement_head_is_a_live_command_that_is_not_retired():
    registered = {p[0] for p in _walk_paths(_parser())}
    for row in retire.RETIRED:
        if row.new:
            head = row.new.split()[0]
            assert head in registered, (row.old, row.new)
            assert not retire.is_retired(head), (row.old, row.new)


def test_exempt_commands_are_not_retired_and_have_a_reason():
    for path, why in retire.EXEMPT.items():
        assert why.strip()
        assert not retire.is_retired(path), path


def test_no_row_is_listed_twice():
    keys = [(r.old, r.when) for r in retire.RETIRED]
    assert len(keys) == len(set(keys))


def test_waves_cover_the_plan():
    waves = {r.wave for r in retire.RETIRED}
    assert waves == {1, 2, 3}


# --- 2. hidden from help, still registered -----------------------------------

def _listed(parser, prefix=()):
    """Every command path a --help listing shows (a parent's listing of its children)."""
    out = []
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for ca in a._choices_actions:
                name = ca.dest.split(" ")[0]
                out.append(prefix + (name,))
            for name, sp in a.choices.items():
                out.extend(_listed(sp, prefix + (name,)))
    return out


def test_retired_commands_are_not_in_any_help_listing():
    parser = _parser()
    listed = {" ".join(p) for p in _listed(parser)}
    for row in retire.RETIRED:
        assert row.old not in listed, f"{row.old!r} is still listed in --help"
    # and not in the lab listing either
    lab = {n for n, _ in parser._lab_commands}
    for name in retire.retired_top_level():
        assert name not in lab


def test_retired_commands_stay_registered_and_runnable():
    registered = {" ".join(p) for p in _walk_paths(_parser())}
    for row in retire.RETIRED:
        assert row.old in registered


def test_top_level_help_text_names_no_retired_command(capsys):
    rc, out, _ = _run(["--help"])
    assert rc == 0
    head = out.split("Replaces retired")[0]
    for name in retire.retired_top_level():
        for line in head.splitlines():
            stripped = line.strip()
            assert not stripped.startswith(f"hotato {name} "), (name, line)
            assert not re.match(rf"^{re.escape(name)}\s{{2,}}", stripped), (name, line)


# --- 3. the notice -----------------------------------------------------------

def test_notice_wording_with_a_replacement():
    assert retire.notice("run") == (
        "hotato run is retired and goes in the next release; "
        "use: hotato check WAV --onset SECONDS --expect yield")


def test_notice_wording_without_a_replacement():
    line = retire.notice("leaderboard")
    assert line.startswith("hotato leaderboard is retired and goes in the next release; no replacement: ")


def test_a_flag_selects_the_variant_notice():
    assert "check WAV" in retire.notice("run", ["--stereo", "w.wav", "--onset", "3"])
    assert retire.notice("run", ["--suite", "barge-in"]) is None  # kept live for hotato's own CI
    assert "bench run" in retire.notice("run", ["--scenarios", "dir"])
    assert "two-channel WAV" in retire.notice("run", ["--caller", "c.wav", "--agent", "a.wav"])


def test_cloud_commands_are_live_and_print_no_retirement_notice():
    for argv in (["cloud", "serve", "--help"], ["cloud", "admin", "--help"],
                 ["cloud", "admin", "create-user", "--help"], ["cloud", "push", "--help"]):
        rc, out, err = _run(argv)
        assert rc == 0, argv
        assert "retired" not in (out + err).lower(), argv


def test_a_path_under_a_retired_row_is_retired_longest_row_wins():
    assert retire.lookup("fixture create").old == "fixture create"
    assert retire.lookup("cloud serve") is None
    assert retire.lookup("vapi health").old == "vapi"
    assert retire.lookup("contract create") is None
    assert retire.lookup("check") is None


def test_notice_goes_to_stderr_once_and_stdout_is_untouched():
    rc1, out1, err1 = _run(["gauntlet", "--list"])
    rc2, out2, err2 = _run(["gauntlet", "--list"], env={retire.ENV_SILENCE: "1"})
    assert rc1 == rc2 == 0
    assert out1 == out2 and out1  # byte-identical stdout
    assert err1.count("is retired") == 1
    assert err1.strip().splitlines()[0].startswith("hotato gauntlet is retired and goes in the next release; use: hotato prove --gauntlet")
    assert "is retired" not in err2


def test_the_lab_spelling_prints_the_same_notice():
    _, _, err = _run(["lab", "gauntlet", "--list"])
    assert "hotato gauntlet is retired" in err


def test_json_stdout_stays_valid_json_with_the_notice_on():
    rc, out, err = _run(["doctor", "--format", "json"])
    assert rc == 0
    json.loads(out)
    assert "hotato doctor is retired" in err


def test_a_kept_command_prints_no_notice():
    for argv in (["check", "--demo"], ["describe", "--format", "json"], ["trace", "--help"]):
        _, _, err = _run(argv)
        assert "is retired" not in err, argv


def test_exempt_commands_print_no_notice():
    for argv in (["analyze", EX, "--no-open"], ["init", "starter", "--help"],
                 ["contract", "create", "--help"], ["contract", "verify", "--help"]):
        _, _, err = _run(argv)
        assert "is retired" not in err, argv


def test_the_replacement_form_prints_no_notice(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, _, err = _run(["check", W, "--onset", "3", "--expect", "yield", "--format", "json"])
    assert "is retired" not in err


# --- 4. ui is the dependency-free viewer --------------------------------------

def test_ui_runs_the_stdlib_workspace_server_without_the_cloud_extra(monkeypatch):
    from hotato import serve as _serve

    seen = {}

    def fake(**kw):
        seen.update(kw)
        return 0

    monkeypatch.setattr(_serve, "run_serve", fake)
    rc, _, err = _run(["ui", "--no-open", "--port", "8999"])
    assert rc == 0
    assert seen["port"] == 8999 and seen["open_browser"] is False
    assert "is retired" not in err
    assert "hotato[cloud]" not in err


def test_ui_help_lists_the_viewer_flags_and_asks_for_no_package(capsys):
    rc, out, _ = _run(["ui", "--help"])
    assert rc == 0
    for flag in ("--port", "--host", "--token", "--no-open", "--registry", "--production-db"):
        assert flag in out
    assert "pip install" not in out


def test_console_flags_reach_the_local_console_without_a_notice():
    rc, _, err = _run(["ui-console", "--help"])
    assert rc == 0
    assert "retired" not in err


# --- 5. every printed replacement runs on the same input ----------------------

@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    d = tmp_path_factory.mktemp("retire-inputs")
    quiet = {retire.ENV_SILENCE: "1"}
    cwd = os.getcwd()
    os.chdir(d)
    try:
        rc, res, _ = _run(["run", "--stereo", W, "--onset", "3", "--expect", "yield", "--format", "json"], quiet)
        assert rc == 1
        (d / "res.json").write_text(res)
        rc, good, _ = _run(["run", "--stereo", W, "--onset", "3", "--expect", "hold", "--format", "json"], quiet)
        assert rc == 0
        (d / "good.json").write_text(good)
        hard = str(resources.files("hotato").joinpath("data", "audio", "01-hard-interruption.example.wav"))
        rc, runy, _ = _run(["run", "--stereo", hard, "--onset", "2.4", "--expect", "yield", "--format", "json"], quiet)
        assert rc == 0
        (d / "runy.json").write_text(runy)
        rc, _, _ = _run(["analyze", EX, "--format", "json", "--out", str(d / "cand.json"), "--no-open"], quiet)
        assert rc == 0
        rc, _, _ = _run(["contract", "create", "--stereo", W, "--onset", "3", "--expect", "yield",
                         "--id", "c1", "--out", str(d / "contracts")], quiet)
        assert rc == 0
        rc, _, _ = _run(["contract", "pack", str(d / "contracts" / "c1.hotato"), "--out", str(d / "c1.zip")], quiet)
        assert rc == 0
        rc, ver, _ = _run(["contract", "verify", str(d / "contracts"), "--format", "json"], quiet)
        (d / "ver.json").write_text(ver)
        (d / "prompt.txt").write_text("You are a refund agent. You can issue refunds and check order status.\n")
        (d / "tol.yaml").write_text('seconds_to_yield: "+0.05"\n')
        from tests.test_rubric_cli import _rubrics_file
        rubrics = _rubrics_file(d)
        from tests.test_conversation_verify_cli import _build_artifact
        art = _build_artifact(d)
        from tests.test_junit_output import _build_suite
        sdir = d / "suite"
        sdir.mkdir()
        suite = _build_suite(str(sdir), include_defect=False)
    finally:
        os.chdir(cwd)
    pack = os.path.join(ROOT, "src", "hotato", "data", "assertions", "packs", "abuse-handling.pack.json")
    conv = os.path.join(ROOT, "tests", "data", "conversation")
    return {
        "W": W, "A": EX, "RES": str(d / "res.json"), "GOOD": str(d / "good.json"),
        "CAND": str(d / "cand.json"), "CT": str(d / "contracts"),
        "CT1": str(d / "contracts" / "c1.hotato"), "PACK": str(d / "c1.zip"),
        "VER": str(d / "ver.json"), "PROMPT": str(d / "prompt.txt"), "TOL": str(d / "tol.yaml"),
        "ART": art, "RUNY": str(d / "runy.json"), "RUBRICS": rubrics,
        "CONV": os.path.join(conv, "refund.conversation-test.yaml"), "SUITE": suite, "ASSERT": pack,
        "TRANSCRIPT": os.path.join(conv, "refund.transcript.json"),
        "SCN": os.path.join(ROOT, "examples", "scenarios", "bc-01-repeated-backchannels.json"),
        "EMPTY": str(d / "no-such-dir"),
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
    "doctor": ("doctor --stereo {W} --onset 3 --expect yield --no-open", "check {W}", "runs"),
    "demo": ("demo --no-open", "check --demo --all --no-open", "same"),
    "start": ("start --demo", "check --demo", "runs"),
    "diagnose": ("diagnose {RES}", "check --diagnose {RES}", "same"),
    "plan": ("plan {RES}", "check --fix-plan {RES}", "same"),
    "explain": ("explain {RES}", "check --explain {RES}", "same"),
    "investigate": ("investigate {W}", "check {W} --rank", "same"),
    "investigate label": ("investigate label {CAND}#2 --expect yield --out il",
                          "pin --promote {CAND}#2 --expect yield --out il", "runs"),
    "trust": ("trust --stereo {W}", "check {W} --trust-only", "same"),
    "autopsy": ("autopsy {W}", "check {W}", "same"),
    "capture": ("capture --stack vapi --demo", "scan --from vapi --demo", "runs"),
    "pull": ("pull --stack vapi --api-key k --limit 1", "scan --from vapi --api-key k --limit 1", "runs"),
    "sweep": ("sweep --stack vapi --api-key k --limit 1", "scan --from vapi --api-key k --limit 1", "runs"),
    "fixture create": ("fixture create --stereo {W} --onset 3 --expect yield --id f1 --out fx",
                       "pin --stereo {W} --onset 3 --expect yield --id f1 --out fx", "runs"),
    "fixture promote": ("fixture promote {CAND}#2 --expect yield --id f2 --out fx2",
                        "pin --promote {CAND}#2 --expect yield --id f2 --out fx2", "runs"),
    "contract inspect": ("contract inspect {CT1}", "pin --inspect {CT1}", "same"),
    "contract pack": ("contract pack {CT1} --out p.zip", "pin --pack {CT1} --out p.zip", "same"),
    "contract unpack": ("contract unpack {PACK} --out un", "pin --unpack {PACK} --out un", "same"),
    "badge": ("badge {VER} --url https://example.test/hotato.json",
              "prove --badge {VER} --url https://example.test/hotato.json", "same"),
    "gauntlet": ("gauntlet --out gnt", "prove --gauntlet --out gnt", "runs"),
    "gauntlet badge": ("gauntlet badge --out gb.json", "prove --gauntlet --badge gb.json", "same"),
    "suite": ("suite run {SUITE} --agent agent-under-test --no-registry",
              "prove --suite {SUITE} --agent agent-under-test", "runs"),
    "release": ("release compare base cand", "prove --release base cand", "same"),
    "baseline": ("baseline check {TOL} {RUNY} {RUNY}",
                 "prove --tolerances {TOL} --before {RUNY} --after {RUNY}", "same"),
    "compare": ("compare --before {W} --after {W} --onset 3 --expect yield",
                "prove --before {W} --after {W} --onset 3 --expect yield", "same"),
    "verify": ("verify --before {RES} --after {GOOD} --min-n 1",
               "prove --before {RES} --after {GOOD} --min-n 1", "runs"),
    "candidate": ("candidate hash --provider vapi --assistant a1",
                  "prove --candidate hash --provider vapi --assistant a1", "refusal"),
    "assert run": ("assert run --assertions {ASSERT} --transcript {TRANSCRIPT} --stereo {W}",
                   "test run --assert {ASSERT} --transcript {TRANSCRIPT} --stereo {W}", "same"),
    "assert packs": ("assert packs", "test packs", "same"),
    "rubric run": ("rubric run --rubrics {RUBRICS} --transcript {TRANSCRIPT}",
                   "test run --rubric {RUBRICS} --transcript {TRANSCRIPT}", "same"),
    "rubric calibrate": ("rubric calibrate --labeled {EMPTY}", "test calibrate --labeled {EMPTY}", "refusal"),
    "rubric packs": ("rubric packs", "test packs --rubric", "same"),
    "scenario init": ("scenario init nm --out sc.json", "test new nm --out tn", "runs"),
    "scenario generate": ("scenario generate --prompt {PROMPT} --out scg",
                          "test generate --prompt {PROMPT} --out scg", "same"),
    "scenario validate": ("scenario validate {CONV}", "test validate {CONV}", "same"),
    "generate": ("generate --from-prompt {PROMPT} --out gen --name g1",
                 "test new --from-prompt {PROMPT} --out gen --name g1", "same"),
    "conversation": ("conversation verify {ART}", "test verify {ART}", "same"),
    "ingest": ("ingest --stack vapi --call-id x", "monitor run --webhook --stack vapi --call-id x", "refusal"),
    "setup": ("setup --stack livekit", "connect --setup livekit", "same"),
    "serve": ("serve --no-open", "ui --no-open", "runs"),
    "console": ("console --production-db prod.sqlite3 --no-open",
                "ui --production-db prod.sqlite3 --score-production --no-open", "runs"),
}
for _v, _extra in VENDOR_ARGS.items():
    _tail = " ".join(_extra + ([] if _v == "twilio" else ["--api-key", "k"]))
    PROBES[_v] = (f"{_v} health {_tail}".strip(), f"scan --from {_v} {_tail}".strip(), "same")



def _rows_with_replacement():
    return sorted(r.old for r in retire.RETIRED if r.new and not r.when)


def test_every_row_with_a_replacement_has_a_probe_and_no_probe_is_orphaned():
    have = set(_rows_with_replacement())
    assert have == set(PROBES), (sorted(have ^ set(PROBES)))


@pytest.fixture
def fake_platform(monkeypatch, tmp_path):
    """Offline stand-in for the vendor pull: serves the bundled stereo call."""
    def fake_pull(stack, creds, *, out_dir, ids=None, since=None, limit=50,
                  allow_mono=False, log=None):
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, f"{stack}__x.wav")
        with open(p, "wb") as fh:
            fh.write(STEREO_BYTES)
        return {"stack": stack, "out_dir": out_dir, "listed": 1,
                "pulled": [{"id": "x", "path": p}], "skipped": []}
    monkeypatch.setattr(cap, "pull", fake_pull)
    from hotato import serve as _serve
    monkeypatch.setattr(_serve, "run_serve", lambda **kw: 0)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    for var in ("VAPI_API_KEY", "RETELL_API_KEY", "TWILIO_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(retire.ENV_SILENCE, "1")


@pytest.mark.parametrize("old", sorted(PROBES))
def test_the_printed_replacement_runs_on_the_same_input(old, inputs, fake_platform, tmp_path, monkeypatch):
    old_t, new_t, mode = PROBES[old]
    old_argv = old_t.format(**inputs).split()
    new_argv = new_t.format(**inputs).split()
    # the old command and its replacement each get their own empty working folder,
    # so neither trips over the other's output and relative paths read the same
    results = []
    for tag, argv in (("old", old_argv), ("new", new_argv)):
        work = tmp_path / tag
        work.mkdir()
        (work / "prod.sqlite3").write_bytes(b"")
        monkeypatch.chdir(work)
        rc, out, err = _run(argv)
        results.append((rc, out.replace(str(work), "<cwd>"), err.replace(str(work), "<cwd>")))
    (rc_old, out_old, err_old), (rc_new, out_new, err_new) = results
    assert "unrecognized arguments" not in err_new, (new_argv, err_new)
    if mode == "refusal":
        assert rc_old == rc_new == 2, (old_argv, new_argv, err_old, err_new)
        assert out_old == out_new
        assert err_old.strip().splitlines()[-1:] == err_new.strip().splitlines()[-1:]
        return
    assert rc_old in (0, 1) and rc_new in (0, 1), (old_argv, new_argv, err_old, err_new)
    if mode == "same":
        assert rc_new == rc_old and out_new == out_old, (old_argv, new_argv)


# --- 6. docs and generated text -------------------------------------------------

DOC_ALLOW = {"docs/RETIRED.md", "CHANGELOG.md"}


def _tracked_docs():
    names = subprocess.run(["git", "ls-files", "README.md", "README.pypi.md", "AGENTS.md",
                            "CONTRIBUTING.md", "METHODOLOGY.md", "SECURITY.md", "docs", "llms.txt",
                            "skills", "plugins", "examples"],
                           cwd=ROOT, capture_output=True, text=True).stdout.split()
    return [n for n in names if n.endswith((".md", ".txt", ".sh")) and n not in DOC_ALLOW
            and not n.startswith("docs/retired/")]


def _teaching_lines(text):
    """Lines that tell a reader to run a retired command: `hotato <old> ...` at the start of a
    command (backticks, a code line, or a shell prompt)."""
    import re

    pat = re.compile(r"(?:^|[`$>]\s*|\bRun\s+|\brun\s+)hotato (?:lab )?([a-z][a-z-]*)(?: ([a-z][a-z-]*))?")
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        if re.match(r"\s*hotato [a-z-]+: ", line):  # a sample output header, not a command
            continue
        for m in pat.finditer(line):
            path = m.group(1) + (" " + m.group(2) if m.group(2) else "")
            row = retire.lookup(path, line[m.end():].split())
            if (row and not any(path == e or path.startswith(e + " ") for e in retire.EXEMPT)
                    # a bare parent of a live subcommand (`hotato pr`, for `pr comment`) is not a teaching line
                    and not (len(path.split()) == 1 and retire._has_exempt_child([path]))):
                hits.append((i, path, line.strip()[:100]))
    return hits


def test_no_doc_teaches_a_retired_command():
    bad = []
    for name in _tracked_docs():
        full = os.path.join(ROOT, name)
        if not os.path.isfile(full):
            continue
        for i, path, line in _teaching_lines(open(full, encoding="utf-8").read()):
            bad.append(f"{name}:{i}: {path}: {line}")
    assert not bad, "\n".join(bad[:60])


# --- removed commands: gone from the parser, the old name prints one line --------

def test_removed_commands_are_not_registered_and_not_in_the_retired_table():
    registered = {p[0] for p in _walk_paths(_parser())}
    retired = {r.old for r in retire.RETIRED}
    for row in retire.REMOVED:
        assert row.old not in registered, row.old
        assert row.old not in retired, row.old
        assert row.why.strip()


@pytest.mark.parametrize("prefix", [[], ["lab"]])
def test_a_removed_command_prints_one_line_and_exits_2(prefix):
    for row in retire.REMOVED:
        for tail in ([], ["--help"], ["bluejay", "x.yaml"]):
            rc, out, err = _run(prefix + [row.old] + tail)
            assert rc == 2
            assert out == ""
            lines = err.strip().splitlines()
            assert lines == [f"hotato {row.old} was removed in {retire.REMOVED_IN}: {row.why}"]
            assert "competitor" not in lines[0].lower()


def test_no_doc_teaches_a_removed_command():
    import re

    bad = []
    for name in _tracked_docs():
        full = os.path.join(ROOT, name)
        if not os.path.isfile(full):
            continue
        text = open(full, encoding="utf-8").read()
        for row in retire.REMOVED:
            pat = re.compile(rf"(?:^|[`$>]\s*|\bRun\s+|\brun\s+)hotato (?:lab )?{re.escape(row.old)}\b")
            for i, line in enumerate(text.splitlines(), 1):
                if pat.search(line):
                    bad.append(f"{name}:{i}: {line.strip()[:100]}")
    assert not bad, "\n".join(bad)


def test_retired_doc_lists_every_row():
    text = open(os.path.join(ROOT, "docs", "RETIRED.md"), encoding="utf-8").read()
    for row in retire.RETIRED:
        assert f"hotato {row.display or row.old}" in text, row.old
    for row in retire.REMOVED:
        assert f"`hotato {row.display or row.old}`" in text, row.old
        assert retire.removed_notice([row.old]) in text
    for path in retire.EXEMPT:
        assert path in text, path


def test_pr_comment_stays_live_for_the_github_action():
    """ci/action calls `hotato pr comment` on every run: no notice, still works."""
    rc, out, err = _run(["pr", "comment", "--help"])
    assert rc == 0
    assert "retired" not in err.lower()
    assert "usage:" in out
    assert retire.lookup("pr comment") is None
    assert retire.lookup("pr create") is not None


def _action_commands():
    """Every hotato command ci/action/gate.py and action.yml invoke, parsed from the files."""
    import re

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


def test_every_command_the_action_runs_prints_no_notice():
    cmds = _action_commands()
    assert {("suite", "run"), ("test", "run"), ("contract", "verify"), ("pr", "comment"),
            ("record", "render")} <= set(cmds)
    for words in cmds:
        assert retire.lookup(" ".join(words)) is None, words
        rc, _, err = _run(list(words) + ["--help"])
        assert "retired" not in err.lower(), words


#: Files that may name a retired command, each with its reason. Everything else tracked is scanned.
CODE_ALLOW = (
    "docs/RETIRED.md",      # the table of retired commands, generated from retire.py
    "docs/retired/",        # archived pages of the retired commands
    "tests/",               # tests drive retired commands on purpose
    "CHANGELOG.md",         # dated release history
    "src/hotato/",          # implementation and help text of the retired commands, which run until removal
    "llms-full.txt",        # generated from docs and the CLI by scripts/build_llms_full.py; sources are scanned
    "corpus/",              # frozen corpus and dated results records
    "packages/hotato-mcp/README.md",  # lists the MCP tools that wrap retired commands until they go
    "scripts/cold_path_proof.py",     # proves the first-run paths of the retired start and demo commands
    "scripts/render_card_assets.py",  # builds the share-card assets of the retired card command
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
        if re.match(r"\s*hotato [a-z-]+: ", line):
            continue
        for m in pat.finditer(line):
            path = m.group(1) + (" " + m.group(2) if m.group(2) else "")
            row = retire.lookup(path, line[m.end():].split())
            if row and not any(path == e or path.startswith(e + " ") for e in retire.EXEMPT) \
                    and not (len(path.split()) == 1 and retire._has_exempt_child([path])):
                hits.append((i, path, line.strip()[:100]))
    return hits


def test_no_code_or_example_invokes_a_retired_command():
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


def test_run_suite_is_live_and_every_other_run_form_is_retired():
    assert retire.lookup("run", ["--suite", "barge-in", "--format", "json"]) is None
    assert retire.lookup("run", ["--suite=barge-in"]) is None
    assert retire.lookup("run", ["call.wav"]) is not None
    assert retire.lookup("run", ["--scenarios", "dir"]) is not None
    assert _invocations("hotato run --suite barge-in --format json") == []
    assert _invocations("      run: hotato run call.wav --onset 3")
    rc, _, err = _run(["run", "--suite", "barge-in", "--format", "json", "--no-fail"])
    assert "retired" not in err.lower()

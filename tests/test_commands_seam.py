"""The command registration seam (hotato.commands): a package adds a subcommand
by dropping a module, without editing cli.py."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import sys
import textwrap

import pytest

from hotato import cli, commands, retire

PKG_DIR = os.path.dirname(commands.__file__)


@pytest.fixture
def drop_module(tmp_path, monkeypatch):
    """Drop a module into hotato.commands for one test (as a package builder would)."""
    added = []

    def _drop(name: str, body: str):
        (tmp_path / f"{name}.py").write_text(textwrap.dedent(body), encoding="utf-8")
        if str(tmp_path) not in commands.__path__:
            commands.__path__.append(str(tmp_path))
        added.append(name)
        commands.discover(refresh=True)

    yield _drop
    if str(tmp_path) in commands.__path__:
        commands.__path__.remove(str(tmp_path))
    for name in added:
        sys.modules.pop(f"hotato.commands.{name}", None)
    commands.discover(refresh=True)


GREET = """
    from hotato.commands import Command

    def configure(p):
        p.add_argument("who")
        p.add_argument("--format", choices=("text", "json"), default="text")
        p.add_argument("--fail", action="store_true")

    def run(args):
        if args.format == "json":
            print('{"hello": "%s"}' % args.who)
        else:
            print("hello " + args.who)
        return 1 if args.fail else 0

    COMMAND = Command(name="{name}", help="say hello to someone", configure=configure, run=run)
"""


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 0
    return rc, out.getvalue(), err.getvalue()


def test_a_dropped_module_is_a_command(drop_module):
    drop_module("greet_cmd", GREET.replace("{name}", "greet"))
    assert "greet" in commands.registered_names()
    assert _run(["greet", "ana"]) == (0, "hello ana\n", "")
    rc, out, _ = _run(["greet", "ana", "--format", "json"])
    assert rc == 0 and json.loads(out) == {"hello": "ana"}
    assert _run(["greet", "ana", "--fail"])[0] == 1
    rc, out, _ = _run(["--help"])
    assert rc == 0 and "greet" in out and "say hello to someone" in out
    names = {c["name"] for c in cli.build_capability_manifest()["subcommands"]}
    assert "greet" in names
    assert "greet" not in commands.builtin_names()


def test_built_in_commands_are_unchanged_by_the_seam():
    rc, out, _ = _run(["--help"])
    assert rc == 0
    for name in ("check", "scan", "pin", "prove", "init"):
        assert name in out
    assert {"check", "scan", "pin", "prove", "init", "compare"} <= commands.builtin_names()


def test_a_registered_command_shadows_its_removed_row(drop_module):
    assert retire.removed_notice(["simulate"]) is not None
    row = next(r for r in retire.REMOVED if r.old == "simulate")
    assert row in retire.active_removed()
    drop_module("simulate_cmd", GREET.replace("{name}", "simulate"))
    assert retire.removed_notice(["simulate", "x"]) is None
    assert row not in retire.active_removed()
    assert _run(["simulate", "bo"]) == (0, "hello bo\n", "")
    # the lab prefix still names the lab row, never runs the command under it
    assert retire.removed_notice(["lab", "simulate"]).startswith("hotato lab was removed")
    # an unregistered removed command still prints its one line
    assert _run(["monitor"])[0] == 2


def test_every_reexposed_name_has_a_removed_row_and_is_not_built_in():
    olds = {r.old.split()[0] for r in retire.REMOVED}
    for name in retire.REEXPOSED - {"judge", "redteam", "improve"}:
        assert name in olds, name
    assert not (retire.REEXPOSED & commands.builtin_names())


def test_a_built_in_name_is_refused(drop_module):
    with pytest.raises(ValueError, match="built-in command name"):
        drop_module("bad_cmd", GREET.replace("{name}", "check"))
        cli.build_parser()


def test_a_missing_extra_exits_2_with_the_install_line(drop_module):
    drop_module("needs_cmd", """
        from hotato.commands import Command
        COMMAND = Command(name="needsit", help="needs a module", configure=lambda p: None,
                          run=lambda a: 0, extra="sim", requires=("no_such_module_xyz",))
    """)
    rc, out, err = _run(["needsit"])
    assert rc == 2 and out == ""
    assert "hotato needsit needs no_such_module_xyz: pip install 'hotato[sim]'" in err


def test_a_broken_third_party_plugin_is_skipped(monkeypatch, capsys):
    class EP:
        name, value = "broken", "no_such_plugin_module_xyz"
    monkeypatch.setattr(commands, "_entry_points", lambda: [EP()])
    try:
        assert all(c.name != "broken" for c in commands.discover(refresh=True))
        assert "skipped plugin 'broken'" in capsys.readouterr().err
    finally:
        monkeypatch.undo()
        commands.discover(refresh=True)


def test_command_modules_import_only_the_standard_library_at_top():
    """`hotato --help` imports every command module: keep their tops light."""
    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib is None:
        pytest.skip("needs Python 3.10+")
    for fn in sorted(os.listdir(PKG_DIR)):
        if not fn.endswith(".py") or fn.startswith("_"):
            continue
        tree = ast.parse(open(os.path.join(PKG_DIR, fn), encoding="utf-8").read())
        for node in tree.body:
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level or (node.module or "").startswith("hotato.commands"):
                    continue
                mods = [node.module or ""]
            else:
                continue
            for m in mods:
                top = m.split(".")[0]
                assert top in stdlib or top == "__future__", f"{fn}: imports {m} at module top"



def test_describe_and_epilog_tests_tolerate_a_registered_command(drop_module):
    import importlib.util
    drop_module("greet2_cmd", GREET.replace("{name}", "greet2"))
    spec = importlib.util.spec_from_file_location(
        "_describe_t", os.path.join(os.path.dirname(__file__), "test_describe_cli.py"))
    t = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(t)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli._dispatch(["describe", "--format", "json"]) == 0
    assert "greet2" in {c["name"] for c in json.loads(out.getvalue())["subcommands"]}

    class Cap:
        def readouterr(self):
            class R:
                pass
            r = R()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli._dispatch(["describe", "--format", "json"])
            r.out = buf.getvalue()
            return r
    t.test_describe_json_covers_every_subcommand(Cap())
    t.test_every_subparser_help_has_an_exit_codes_epilog()

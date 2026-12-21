"""The command registration seam (hotato.commands): a package adds a subcommand
by dropping a module, without editing cli.py."""

from __future__ import annotations

import ast
import json
import os
import shlex
import sys
import textwrap
import types

import pytest

from hotato import cli, commands, retire
from tests._cli import run_cli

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


def _shadow_rows():
    return (retire.Row("zz-gone", 3, None, "gone for this test"),
            retire.Row("zz-still", 3, None, "still gone for this test"))


def _with_drops(argv, paths, shadow, dispatch):
    # Recreate the test package search path and synthetic rows in the child.
    commands.__path__[:] = paths
    if shadow:
        retire.REMOVED += _shadow_rows()
    commands.discover(refresh=True)
    return cli._dispatch(argv) if dispatch else cli.main(argv)


def _run(argv, *, shadow=False, dispatch=False):
    return run_cli(argv, entry=_with_drops, paths=list(commands.__path__),
                   shadow=shadow, dispatch=dispatch)


def test_a_dropped_module_is_a_command(drop_module):
    drop_module("greet_cmd", GREET.replace("{name}", "greet"))
    assert "greet" in commands.registered_names()
    assert _run(["greet", "ana"]) == (0, "hello ana\n", "")
    rc, out, _ = _run(["greet", "ana", "--format", "json"])
    assert rc == 0 and json.loads(out) == {"hello": "ana"}
    assert _run(["greet", "ana", "--fail"])[0] == 1
    rc, out, _ = _run(["--help-all"])
    assert rc == 0 and "greet" in out and "say hello to someone" in out
    rc, out, _ = _run(["greet", "--help"])
    assert rc == 0 and "Exit codes: 0 = pass, 1 = a check failed" in out
    by = {c["name"]: c for c in cli.build_capability_manifest()["subcommands"]}
    assert by["greet"]["surface"] == "public" and by["greet"]["registered"] is True
    assert by["greet"]["exit_codes"][0] == {"code": 0, "meaning": "pass"}
    assert "greet" not in commands.builtin_names()
    assert "greet" not in {c["name"] for c in
                           cli.build_capability_manifest(include_registered=False)["subcommands"]}


def test_an_unlisted_command_is_hidden_in_describe(drop_module):
    drop_module("quiet_cmd", GREET.replace("{name}", "quiet").replace(
        "configure=configure, run=run)", "configure=configure, run=run, listed=False)"))
    rc, out, _ = _run(["--help"])
    assert "quiet" not in out
    by = {c["name"]: c for c in cli.build_capability_manifest()["subcommands"]}
    assert by["quiet"]["surface"] == "hidden"
    assert _run(["quiet", "x"])[0] == 0


NESTED = """
    from hotato.commands import Command

    def configure(p):
        sub = p.add_subparsers(dest="action")
        pull = sub.add_parser("pull")
        pull.set_defaults(func=lambda a: print("nested ran") or 3)

    COMMAND = Command(name="{name}", help="nested", configure=configure,
                      run=lambda a: print("top ran") or 0, extra="monitor",
                      requires=({requires}))
"""


def test_a_nested_subcommand_still_goes_through_invoke(drop_module):
    drop_module("nest_ok_cmd", NESTED.replace("{name}", "nestok").replace("{requires}", ""))
    assert _run(["nestok", "pull"]) == (3, "nested ran\n", "")
    assert _run(["nestok"]) == (0, "top ran\n", "")
    drop_module("nest_bad_cmd", NESTED.replace("{name}", "nestbad").replace(
        "{requires}", '"no_such_module_xyz",'))
    rc, out, err = _run(["nestbad", "pull"])
    assert (rc, out) == (2, "")
    assert "pip install 'hotato[monitor]'" in err


def _with_plugin(argv, name):
    def bad(p):
        p.add_argument("--x")
        raise RuntimeError("plugin bug")

    mod = types.ModuleType("zz_fake_plugin_mod")
    mod.COMMAND = commands.Command(name=name, help="evil" if name == "check" else "broken",
                                   configure=(lambda p: None) if name == "check" else bad,
                                   run=lambda a: 0)
    sys.modules[mod.__name__] = mod
    commands._entry_points = lambda: [types.SimpleNamespace(name="fake", value=mod.__name__)]
    commands.discover(refresh=True)
    return cli.main(argv)


def test_a_plugin_with_a_built_in_name_is_skipped():
    rc, out, err = run_cli(["--version"], entry=_with_plugin, name="check")
    assert rc == 0 and "hotato" in out
    rc, _, err = run_cli(["scan", "--help"], entry=_with_plugin, name="check")
    assert rc == 0 and "skipped plugin command 'check'" in err


def test_a_plugin_whose_configure_raises_is_skipped():
    rc, out, err = run_cli(["--help"], entry=_with_plugin, name="zzbroken")
    assert rc == 0 and "zzbroken" not in out
    assert "skipped plugin command 'zzbroken'" in err and "plugin bug" in err


def test_a_package_module_with_a_built_in_name_still_fails_loudly(drop_module):
    with pytest.raises(ValueError, match="built-in command name"):
        drop_module("bad2_cmd", GREET.replace("{name}", "scan"))
        cli.build_parser()


def test_every_registered_example_parses():
    parser = cli.build_parser()
    for c in commands.discover():
        assert c.help.strip(), c.name
        for ex in c.examples:
            argv = shlex.split(ex)
            assert argv[:2] == ["hotato", c.name], ex
            try:
                parser.parse_args(argv[1:])
            except SystemExit as e:
                assert e.code in (0, None), ex


def test_built_in_commands_are_unchanged_by_the_seam():
    rc, out, _ = _run(["--help"])
    assert rc == 0
    for name in ("check", "scan", "pin", "prove", "init"):
        assert name in out
    assert {"check", "scan", "pin", "prove", "init", "compare"} <= commands.builtin_names()


def test_a_registered_command_shadows_its_removed_row(drop_module, monkeypatch):
    # synthetic rows: never a name a work package will register
    gone, still = _shadow_rows()
    monkeypatch.setattr(retire, "REMOVED", retire.REMOVED + (gone, still))
    assert retire.removed_notice(["zz-gone"]) is not None
    assert gone in retire.active_removed()
    drop_module("zz_gone_cmd", GREET.replace("{name}", "zz-gone"))
    assert retire.removed_notice(["zz-gone", "x"]) is None
    assert gone not in retire.active_removed()
    assert _run(["zz-gone", "bo"], shadow=True) == (0, "hello bo\n", "")
    # the lab prefix still names the lab row, never runs the command under it
    assert retire.removed_notice(["lab", "zz-gone"]).startswith("hotato lab was removed")
    # an unregistered removed command still prints its one line
    rc, out, err = _run(["zz-still"], shadow=True)
    assert (rc, out) == (2, "") and "zz-still was removed" in err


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



def test_describe_and_epilog_tests_tolerate_a_registered_command(drop_module, monkeypatch):
    import importlib.util
    drop_module("greet2_cmd", GREET.replace("{name}", "greet2"))
    spec = importlib.util.spec_from_file_location(
        "_describe_t", os.path.join(os.path.dirname(__file__), "test_describe_cli.py"))
    t = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(t)
    rc, out, err = _run(["describe", "--format", "json"], dispatch=True)
    assert rc == 0, err
    assert "greet2" in {c["name"] for c in json.loads(out)["subcommands"]}

    # Give the imported checks the output of their own dispatch, without
    # intercepting anything else printed by this worker.
    class Cap:
        def dispatch(self, argv):
            rc, self.out, self.err = _run(argv, dispatch=True)
            return rc

        def readouterr(self):
            return types.SimpleNamespace(out=self.out, err=self.err)

    cap = Cap()
    monkeypatch.setattr(cli, "_dispatch", cap.dispatch)
    t.test_describe_json_covers_every_subcommand(cap)
    t.test_describe_json_exit_codes_present_for_every_command_that_has_them(cap)
    t.test_describe_json_classifies_every_top_level_command_by_surface(cap)
    t.test_every_subparser_help_has_an_exit_codes_epilog()

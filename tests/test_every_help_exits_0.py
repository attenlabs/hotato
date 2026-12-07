"""Every subcommand answers --help and -h with exit 0.

A parser that forwards a REMAINDER to an inner parser once exited 2 on --help
("unrecognized arguments"): the leading option had nowhere to go. This walks
the whole parser tree, nested subcommands included, and runs each path's help
through the internal entry (`cli._dispatch`).
"""
import argparse

import pytest

from hotato import cli


def _paths(parser, prefix=()):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                path = prefix + (name,)
                yield path
                yield from _paths(sub, path)


PATHS = sorted(set(_paths(cli.build_parser())))


def test_the_walk_finds_the_command_tree():
    for public in ("check", "scan", "pin", "prove", "init"):
        assert (public,) in PATHS
    assert ("contract", "verify") in PATHS
    assert len(PATHS) > 20


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize("path", PATHS, ids=" ".join)
def test_help_exits_0(path, flag, capsys):
    try:
        rc = cli._dispatch(list(path) + [flag])
    except SystemExit as exc:
        rc = exc.code
    out, err = capsys.readouterr()
    assert rc in (0, None), f"hotato {' '.join(path)} {flag} exited {rc}: {err.strip()[-300:]}"
    assert "usage:" in out.lower(), f"hotato {' '.join(path)} {flag} printed no usage"


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_the_public_commands_help_exits_0_through_main(flag, capsys):
    for name in ("check", "scan", "pin", "prove", "init"):
        try:
            rc = cli.main([name, flag])
        except SystemExit as exc:
            rc = exc.code
        assert rc in (0, None), name

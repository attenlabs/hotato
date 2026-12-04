"""Every subcommand answers --help and -h with exit 0.

`hotato leaderboard --help` once exited 2 ("unrecognized arguments"): its parser
forwards a REMAINDER to an inner parser and had no help flag of its own, so the
leading option had nowhere to go. This walks the whole parser tree, nested
subcommands included, and runs each path's help through the real `cli.main`.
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
    assert ("leaderboard",) in PATHS
    assert len(PATHS) > 50


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize("path", PATHS, ids=" ".join)
def test_help_exits_0(path, flag, capsys):
    try:
        rc = cli.main(list(path) + [flag])
    except SystemExit as exc:
        rc = exc.code
    out, err = capsys.readouterr()
    assert rc in (0, None), f"hotato {' '.join(path)} {flag} exited {rc}: {err.strip()[-300:]}"
    assert "usage:" in out.lower(), f"hotato {' '.join(path)} {flag} printed no usage"


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_lab_prefix_help_exits_0(flag, capsys):
    try:
        rc = cli.main(["lab", "leaderboard", flag])
    except SystemExit as exc:
        rc = exc.code
    assert rc in (0, None)

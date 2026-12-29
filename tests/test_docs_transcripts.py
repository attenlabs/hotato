"""Printed results and commands in the guides match what hotato does."""
import os
import re
import shlex

import pytest

from hotato import cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def page(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        return f.read()


IMPORTS = re.findall(r'```\w*\n(hotato import [^\n]+)\n```\n.*?```\w*\n(.*?)```',
                     page('docs/MIGRATE.md'), re.S)


def test_every_import_example_is_found():
    assert len(IMPORTS) == page('docs/MIGRATE.md').count('\nhotato import ') == 6


@pytest.mark.parametrize('command,printed', IMPORTS, ids=[c.split()[2] for c, _ in IMPORTS])
def test_import_result_in_the_guide(command, printed, tmp_path, monkeypatch, capsys):
    if not os.path.isdir(os.path.join(ROOT, 'tests', 'fixtures', 'import')):
        pytest.skip('the import samples are not in this copy')
    monkeypatch.chdir(tmp_path)
    os.symlink(os.path.join(ROOT, 'tests'), 'tests')
    assert cli.main(shlex.split(command)[1:]) == 0
    # Windows prints its own path form, in quotes.
    out = capsys.readouterr().out.replace('\\', '/').replace('"', '')
    assert out.strip() == printed.strip().replace('"', '')


def test_starter_guide_lists_the_files_that_are_written(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(['init', 'starter', '--stack', 'vapi', '--out', '.']) == 0
    text = page('docs/STARTER.md')
    for folder in ('contracts/', 'reports/', 'fixtures/'):
        assert (tmp_path / folder).is_dir() == (f'\n{folder}\n' in text), folder


@pytest.mark.parametrize('stack', ['vapi', 'twilio', 'retell'])
def test_scan_examples_can_be_parsed(stack):
    text = page(f'examples/{stack}/README.md')
    commands = re.findall(r'^hotato (scan [^#\n]+)', text, re.M)
    assert commands
    for command in commands:
        cli.build_parser().parse_args(shlex.split(command))
    assert f'hotato-output/{stack}-calls/{stack}__' in text
    assert 'hotato-pull-' not in text


@pytest.mark.parametrize('module', ['contract', 'conversation_test', 'scenario'])
def test_printed_commands_exist(module):
    text = page(f'src/hotato/{module}.py')
    text = re.sub(r'"\s*\n\s*f?"', '', text)
    commands = re.findall(r'`(hotato (?:contract verify|scenario) [^`{}]*--?[^`{}]*)`', text)
    commands += re.findall(r'#   (hotato scenario [^"]+)"', text)
    for command in commands:
        cli.build_parser().parse_args(shlex.split(command)[1:])
    assert 'hotato test run' not in text


def test_starter_test_file_names_a_command_that_accepts_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(['scenario', 'init']) == 0
    command, = re.findall(r'^#   (hotato .+)$', (tmp_path / 'conversation-test.yaml').read_text(), re.M)
    assert cli.main(shlex.split(command)[1:]) == 0

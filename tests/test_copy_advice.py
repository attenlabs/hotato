"""Run printed advice in sh. Record arguments without launching an agent or server."""
import argparse
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from hotato import cli
from hotato._safe_args import hide_typed_values
from hotato.cloud import cli as cloud_cli
from hotato.commands import mock, persona


def shell_args(command):
    if os.name != 'posix':
        pytest.skip('requires /bin/sh')
    script = r'''hotato() { printf '%s\0' "$@"; }''' + '\n' + command
    return subprocess.check_output(['/bin/sh', '-c', script]).decode().split('\0')


@pytest.mark.parametrize('module,argv', [(mock, ['init']), (persona, ['build', 'p', '--out'])])
def test_follow_written_file(module, argv, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    parser = argparse.ArgumentParser()
    module.configure(parser)
    path = 'my file; printf SECOND #.json'
    assert module.run(parser.parse_args(argv + [path])) == 0
    cmd = capsys.readouterr().out.split('next: ')[1].rstrip()
    assert path in shell_args(cmd)
    assert Path(path).is_file()


KEY = 'sk-' + '4f9c2e7a1b8d4c6e9f0a'


@pytest.mark.parametrize('main', [cloud_cli.main, cli.main])
@pytest.mark.parametrize('argv', [
    ['--tokn', KEY], ['{}', '--tokn=' + KEY], ['{}', '--tokn', KEY], ['{}', '-k' + KEY],
    ['{}', '--{}=' + KEY], [KEY],
])
def test_a_usage_error_never_repeats_a_key(main, argv, capsys):
    command, short = ('serve', 'ho') if main is cloud_cli.main else ('connect', 'a')
    argv = [w.format(short if w.startswith('--{') else command) for w in argv]
    if '--ho=' + KEY in argv:
        pytest.skip('--ho can only mean --host here')
    if main is cli.main and command in argv:
        argv.insert(1, 'vapi')
    with pytest.raises(SystemExit) as exc:
        main(argv)
    err = capsys.readouterr().err
    assert exc.value.code == 2 and KEY not in err
    for option in ('--tokn', '-k'):
        if any(w.startswith(option) for w in argv) and argv[0] != '--tokn':
            assert option in err.splitlines()[-1]


def test_the_json_error_never_repeats_a_key(capsys):
    with pytest.raises(SystemExit):
        cli.main(['check', 'a.wav', '--tokn=short', '--format', 'json'])
    out = capsys.readouterr().out
    assert '--tokn (values not shown)' in out and 'short' not in out


def test_a_web_address_stays_without_its_key():
    text = hide_typed_values("unrecognized arguments: https://u:pw@h.example/a.wav?sig=abc")
    assert "h.example/a.wav" in text and "pw" not in text and "abc" not in text


def test_a_long_file_name_is_no_key(capsys):
    name = 'recording_20261227_customer_call.wav'
    assert name in hide_typed_values('unrecognized arguments: ' + name)
    with pytest.raises(SystemExit):
        cli.main([name])
    assert name in capsys.readouterr().err


def test_a_key_with_a_slash_is_hidden():
    key = 'aB3dE5fG7h/JkLmN0pQrS+uVwXyZ1a2b3C4d5E6f'
    for message in ('unrecognized arguments: ' + key, 'unrecognized arguments: -k' + key,
                    f"argument --port: invalid int value: '{key}'"):
        assert key not in hide_typed_values(message)
    path = 'recordings/2026/December/CustomerCalls27'
    assert path in hide_typed_values('unrecognized arguments: ' + path + '/a')


def test_a_plain_typing_mistake_is_still_shown():
    assert hide_typed_values("unrecognized arguments: b.wav") == "unrecognized arguments: b.wav"
    assert hide_typed_values("unrecognized arguments: --al --limt") == "unrecognized arguments: --al --limt"
    same = "argument --limit: invalid int value: 'ten'"
    assert hide_typed_values(same) == same


def test_trust_retry_keeps_roles():
    from hotato.trust import not_scorable_message
    report = {'channels': {'caller': {'channel': 1}, 'agent': {'channel': 0}}}
    msg = not_scorable_message("-O'Brien.wav", report)
    assert shell_args(msg.split('Full input-health report: ')[1]) == [
        'check', "./-O'Brien.wav", '--trust-only', '--caller-channel', '1', '--agent-channel', '0', '']


def test_prove_directory():
    from hotato.investigate import _pr_create_command
    cmd = _pr_create_command({'dir': '-folder/test.hotato'})
    assert shell_args(cmd) == ['prove', '--contracts', './-folder', '']
    with patch.object(os, 'name', 'nt'):
        assert _pr_create_command({'dir': 'my folder/test.hotato'}) == 'hotato prove --contracts "my folder"'


def test_pin_preserves_onset():
    from hotato.cloud.turns import pin_commands
    cmd = pin_commands(None, 'hold', onset=1.234).splitlines()[0]
    assert '--onset 1.234 ' in cmd and 'moment-1234ms' in cmd


def test_markdown_preserves_shell_words():
    from hotato.failure_render import render_markdown
    path = Path(__file__).parent / 'golden/failure_record/failure-record.json'
    record = json.loads(path.read_text(encoding='utf-8'))
    filename = 'call`x\ny.json'
    record['reproduction']['argv'] = ['hotato', 'record', 'render', filename]
    cmd = render_markdown(record).split('```bash\n')[1].split('\n```')[0]
    assert shell_args(cmd) == ['record', 'render', filename, '']

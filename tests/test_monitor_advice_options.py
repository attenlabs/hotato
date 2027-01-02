"""The side advice of `hotato monitor run` names only options that exist."""
import argparse
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from hotato import capture, cli, monitor

from ._one import only

REF = Path(capture.__file__).parent / 'data/audio/01-hard-interruption.example.wav'


def _subcommand(parser, name):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and name in action.choices:
            return action.choices[name]
    return None


def _accepted(parser):
    return {flag for action in parser._actions for flag in action.option_strings}


def unknown_options(message, own):
    """The options ``message`` names that their command does not accept. An
    option belongs to the command spelled out before it (``hotato check FILE
    --x``), else to ``own``, the command that printed the message."""
    root = cli.build_parser()
    name, parser = 'hotato ' + own, root
    for word in own.split():
        parser = _subcommand(parser, word)
    unknown = []
    words = message.replace(';', ' ').replace(',', ' ').split()
    for at, word in enumerate(words):
        if word.strip('`(') == 'hotato':
            name, parser = 'hotato', root
            for following in words[at + 1:]:
                sub = _subcommand(parser, following)
                if sub is None:
                    break
                name, parser = f'{name} {following}', sub
        elif word.startswith('--') and word.strip('`.:()') not in _accepted(parser):
            unknown.append(f'{name} has no option {word}')
    return unknown


class MonitorAdvice(unittest.TestCase):
    def test_the_check_catches_an_option_the_command_lacks(self):
        self.assertEqual(unknown_options('add --no-such-option', 'monitor run'),
                         ['hotato monitor run has no option --no-such-option'])
        self.assertEqual(unknown_options('add --allow-mono', 'monitor run'), [])

    def test_monitor_run_advice_names_only_options_that_exist(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)

        def fetch(stack, ident, creds, dest, allow_mono=False):
            Path(dest).write_bytes(REF.read_bytes())
            return capture._RecordingPath(dest, None)  # nothing says which side

        store = monitor.Store(str(Path(temp.name) / 'store'))
        mon = monitor.Monitor(
            'amazon-connect', store, [], monitor.Destinations(use_env=False),
            lister=lambda *a, **k: [{'id': 'call', 'created': time.time() - 60}],
            fetcher=fetch)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            mon.run_cycle()
        saved = only(Path(store.autopsy_dir).glob('autopsy-*.json'))
        mapping = json.loads(saved.read_text())['channel_mapping']
        self.assertEqual(mapping['source'], 'assumed')
        problems = unknown_options(mapping['why'], 'monitor run')
        page = saved.with_suffix('.html').read_text()
        if 'add --caller-channel' in page:
            problems.append('the HTML report advises: add --caller-channel')
        self.assertEqual(problems, [], mapping['why'])
        # The advice still says what to do about the other side.
        self.assertRegex(mapping['why'], r'hotato \w+|--\w+')


if __name__ == '__main__':
    unittest.main()

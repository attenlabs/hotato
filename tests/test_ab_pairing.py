"""Exercise the A/B command offline, including the files and exit status."""
import argparse
import io
import json
import os
import sys
import tempfile
import unittest
import wave
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def pin(i, passed, sha='same', expect='yield', **changes):
    return dict(id=str(i), passed=passed, replay=dict(caller_pcm_sha256=sha),
                measurement=dict(did_yield=passed, seconds_to_yield=.2, talk_over_sec=.2),
                expect=expect, **changes)


class Pairing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        # Stand-ins for the contract source and the scorer, for this test only.
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        for name in list(sys.modules):
            if name.startswith('hotato.'):
                del sys.modules[name]
        package = ModuleType('hotato')
        package.__path__ = [str(Path(__file__).resolve().parents[1] / 'src/hotato')]
        package.__version__ = 'test'
        sys.modules['hotato'] = package
        package.contract = Mock()
        package.contract.discover_bundles.return_value = [tmp.name]
        package.contract.count_replayable.return_value = 1
        package.contract._load_contract.return_value = dict(
            id='0', source=dict(recording_type='stereo'), event={},
            label=dict(expected_behavior='yield'), policy=dict(pass_conditions={}),
            bundle=dict(paths=dict(audio='in.wav')))
        package.contract._safe_member_parts.return_value = ['in.wav']
        package.ab_handoff = SimpleNamespace()
        sys.modules['hotato.errors'] = SimpleNamespace(open_regular=open, wav_read=wave.open, sanitize_url=None)
        sys.modules['hotato.report'] = SimpleNamespace(_s=str)
        sys.modules['hotato.core'] = SimpleNamespace(
            run_single=lambda **kw: dict(events=[dict(verdict=dict(passed=True))]))
        sys.modules['hotato.signal_check'] = SimpleNamespace(is_judged=lambda ev: True, refusal_reason=None)
        from hotato import improve, prove, variants
        from hotato.commands import ab as command
        self.variants, self.command = variants, command
        self.replay = variants._replay
        # Real executable for parse_target, independent of PATH and Unix utilities.
        self.agent = 'cmd:' + self.replay._quote_path(sys.executable)
        self.improve, self.prove = improve, prove
        self.verify = package.contract.verify_contracts

    def compare(self, a, b, *flags):
        self.verify.side_effect = [dict(results=a), dict(results=b)]
        parser = argparse.ArgumentParser()
        self.command.configure(parser)
        args = parser.parse_args(['--contracts', str(self.root), '--out', str(self.root),
                                  '--agent-a', self.agent + ' -V', '--agent-b', self.agent + ' -h', *flags])
        text = io.StringIO()
        with patch.object(self.command, '_record'), redirect_stdout(text):
            code = self.command.run(args)
        self.reports = [text.getvalue(), (self.root / 'ab.md').read_text(),
                        (self.root / 'ab.json').read_text()]
        return json.loads(self.reports[-1]), code

    def test_windows_demo_interpreter(self):
        from hotato.demo_agent import demo_replay_target

        exe = r"C:\Users\O'Brien\My Python\python.exe"
        with patch.object(os, 'name', 'nt'), patch.object(sys, 'executable', exe):
            argv = self.replay._split_command(demo_replay_target()[4:])
        self.assertEqual(argv, [exe, '-m', 'hotato.demo_agent', '--fixed'])

    def test_windows_config_argument(self):
        path = r"D:\Pat's Calls\round-00\config.json"
        with patch.object(os, 'name', 'nt'), patch.object(self.replay.shutil, 'which', return_value='python.exe'), \
                patch.object(self.improve._ab, 'collect_trials') as collect:
            self.improve._run_suite('.', 'cmd:python agent.py --config {config}', path, '.', 0, None, None)
        self.assertEqual(collect.call_args.args[1]['target']['argv'], ['python', 'agent.py', '--config', path])

    def test_same_command_uses_parsed_arguments_not_labels(self):
        a = [pin(i, True) for i in range(20)]
        b = [pin(i, False) for i in range(20)]
        command = self.agent + ' --token sampleA'
        for other, same in [(command, True), (self.agent + '   --token "sampleA"', True),
                            (self.agent + ' --token sampleB', False)]:
            with self.subTest(other=other):
                res, code = self.compare(a, b, '--agent-a', command, '--agent-b', other,
                                         '--fail-on-worse')
                self.assertEqual((res['verdict'], code), ('b_worse', 1))
                for report in self.reports[:2]:
                    self.assertEqual(report.splitlines().count('A and B use the same command.'), int(same))
                    self.assertNotIn('secret', report.lower())
                for report in self.reports:
                    self.assertNotIn('sample', report)

    def test_one_changed_of_twenty_no_variants(self):
        a = [pin(i, False) for i in range(20)]
        for held, verdict in [(20, 'b_better'), (6, 'not_judged')]:
            b = [pin(i, i < held, 'changed' if not i else 'same') for i in range(20)]
            for reverse in (False, True):
                for flags in ([], ['--fail-on-worse']):
                    res, code = self.compare(*((b, a) if reverse else (a, b)), *flags)
                    self.assertEqual(res['trials'], 19)
                    self.assertEqual(res['excluded'], ['0/pinned'])
                    self.assertEqual(res['trial_results'][0], dict(trial='0/pinned', a=None, b=None))
                    self.assertEqual(res['only_a_held' if reverse else 'only_b_held'], held - 1)
                    self.assertEqual(res['verdict'], 'b_worse' if reverse and held == 20 else verdict)
                    self.assertEqual(code, 2 if held == 6 else int(reverse and bool(flags)))
                    for report in self.reports:
                        self.assertIn('caller audio', report)

    def test_all_changed(self):
        for changes, why in [(dict(sha='other'), 'caller audio'), (dict(expect='hold'), 'expectation'),
                             (dict(authenticity='tampered'), 'pin was altered')]:
            with self.subTest(why=why):
                res, code = self.compare([pin(i, False) for i in range(20)],
                                         [pin(i, True, **changes) for i in range(20)])
                self.assertEqual((res['verdict'], code), ('no_trials', 2))
                self.assertEqual(len(res['excluded']), 20)
                for report in self.reports:
                    self.assertIn(why, report)

    def test_variant_not_built(self):
        root = str(self.root)
        self.replay._write_stereo(str(self.root / 'in.wav'), bytes(1600), bytes(1600), 8000)
        for flags in ([], ['--fail-on-worse']):
            res, code = self.compare([pin(0, True)], [pin(0, True)], '--variants', '1', *flags)
            self.assertEqual((res['trials'], res['verdict'], code), (1, 'not_judged', 2))
            for report in self.reports:
                self.assertIn('could not be built', report)
        lane = self.prove._lane_variants(root, dict(target={}, out_dir=root), 1, None)
        self.assertFalse(lane['variants'][0]['scored'])
        self.assertEqual(lane['verdict'], 'inconclusive')
        self.assertEqual(lane['counts'], dict(variants=1, scored=0, held=0, failed=0, not_scorable=1))
        self.assertIn('no speech', self.variants.summarize(lane)['headline'])
        cfg = self.root / 'config'
        cfg.write_text('{}')
        self.verify.side_effect = [dict(results=[pin(0, True)]), dict(results=[])]
        result = self.improve.run_improve(root, str(cfg), self.agent, lambda ctx: None, variants=1, out_dir=root)
        self.assertEqual((result['baseline_rate'], result['rounds_run']), (1, 0))
        with self.assertRaisesRegex(ValueError, 'no trial'):
            self.improve.run_improve(root, str(cfg), self.agent, lambda ctx: None, variants=1, out_dir=root)

    def test_echo(self):
        self.replay._write_stereo(str(self.root / 'in.wav'), b'\0\x10' * 8000, bytes(16000), 8000)
        quiet, loud = Mock(), Mock()
        quiet.exchange.side_effect = lambda frame: bytes(len(frame))
        loud.exchange.side_effect = lambda frame: b'\0\x20' * (len(frame) // 2)
        with patch.object(self.replay, '_PipeAgent', side_effect=[quiet, loud]):
            res, code = self.compare([pin(0, True)], [pin(0, True)], '--variants', '1',
                                     '--noise', 'speakerphone_echo')

        def caller(side):
            wav = self.root / ('replay-' + side) / 'variants/0/v01-onset_shift.wav'
            return self.replay.read_caller_channel(str(wav))['caller']

        self.assertNotEqual(caller('a'), caller('b'))
        self.assertEqual((res['trials'], res['verdict'], code), (2, 'no_difference_detected', 0))

    def test_changed_variant_and_altered_parent(self):
        row = dict(contract='0', id='v01', held=True, caller_sha256='same')
        for change, other, verdict in [({}, 'other', 'not_judged'),
                                       ({'authenticity': 'tampered'}, 'same', 'no_trials'),
                                       ({'expect': 'hold'}, 'same', 'no_trials')]:
            runs = [dict(variants=[row]), dict(variants=[dict(row, caller_sha256=other)])]
            with patch.object(self.variants, 'run_variants', side_effect=runs):
                res, code = self.compare([pin(0, True, **change)], [pin(0, True)], '--variants', '1')
            self.assertEqual((res['verdict'], code), (verdict, 2))
            self.assertIn('0/v01', res['excluded'])

    def test_hosted_outage_is_not_a_local_crash(self):
        row = dict(contract='0', id='v01', held=False, replay_failed=True)
        targets = [dict(kind='vapi', display='hosted'), dict(kind='cmd', display='local')]
        with patch.object(self.replay, 'parse_target', side_effect=targets), redirect_stderr(io.StringIO()), \
                patch.object(self.variants, 'run_variants', return_value=dict(variants=[row])):
            res, code = self.compare([pin(0, True)], [pin(0, True)], '--variants', '1')
        self.assertEqual((res['trials'], code), (1, 2))
        self.assertEqual(res['trial_results'][1], dict(trial='0/v01', a=None, b=False))

    def test_duplicate_ids_and_reordering(self):
        a = [pin(1, True), pin(1, True), pin(2, False)]
        b = [pin(2, False), pin(1, True), pin(1, True, 'changed')]
        res, code = self.compare(a, b)
        self.assertEqual((res['trials'], code), (2, 2))
        self.assertEqual(res['excluded'], ['1/pinned#2'])
        for report in self.reports:
            self.assertIn('caller audio', report)

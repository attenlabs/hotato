"""Feed hand-built scan results through the real advice and report builders."""
import datetime
import hashlib
import html
import json
import ntpath
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class NoiseAdvice(unittest.TestCase):
    def setUp(self):
        # Use a private package: importing hotato itself needs the CLI's missing
        # dependencies. Mock only the inputs, not the advice or its renderers.
        pkg = ModuleType('_reports')
        pkg.__path__ = [str(Path(__file__).resolve().parents[1] / 'src' / 'hotato')]
        pkg.__version__ = 'test'
        modules = patch.dict(sys.modules, _reports=pkg)
        modules.start()
        self.addCleanup(modules.stop)
        for name in ('scan', 'signal_check', 'errors', 'incident_actions', 'trust',
                     'words', 'capture', 'notify', 'monitor_sessions'):
            dep = Mock()
            setattr(pkg, name, dep)
            sys.modules['_reports.' + name] = dep
        pkg.errors.open_regular, pkg.errors.walk_recordings = open, os.walk
        pkg.capture.PLATFORM_MODULES = pkg.monitor_sessions.SESSION_STACKS = ()
        pkg.signal_check.is_judged.return_value = True
        pkg.signal_check.voices_leak.return_value = False
        pkg.signal_check.noise_counted.return_value = False
        pkg.incident_actions.eligible_actions_json.return_value = {}
        pkg.incident_actions.not_pinnable_line.return_value = 'not pinnable: test'
        pkg.words.lines.return_value = []
        pkg.words.said.return_value = pkg.words.would_clear.return_value = ''
        pkg.trust.trust_report.return_value = {'scorable': True}
        pkg.trust.input_warnings.return_value = []
        scan = pkg.scan
        scan.ScanConfig.return_value.yield_ok_sec = 0.5
        scan.windowed_frame_rms.return_value = ([0.1], [0.2], 0.01, 16000, 12)
        scan.voice_tracks.return_value.buried = ('caller', 'agent')
        scan.signal_lines.return_value = scan.short_notes.return_value = []
        scan.stopped_at_own_pause.return_value = scan.no_reply_seen.return_value = False
        scan.candidate_detail.return_value = 'detail'
        scan.candidate_plain_english.return_value = 'measured'
        from _reports import autopsy, autopsy_view, handoff, monitor, scanfolder

        self.pkg = pkg
        self.handoff, self.monitor, self.folder = handoff, monitor, scanfolder
        autopsy_view.scan_turn_data = Mock(return_value={'reply_times_sec': [3]})
        autopsy.atlas_for_kind = Mock(return_value=None)
        autopsy._attribution_footer = Mock(return_value='')
        autopsy._resolve_input = Mock(return_value='call.wav')
        autopsy._probe_channels = Mock(return_value=2)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, 'call.wav')
        self.path.write_bytes(b'test')

    def check_call(self, faults=(), swapped=False, platforms=('vapi', 'retell'), candidates=None, **kw):
        if candidates is None:
            candidates = [dict(kind='agent_start_during_caller', t_sec=2, durations={'overlap_sec': 1.2}),
                          dict(kind='long_response_gap', t_sec=6, durations={'gap_sec': 3})]
        self.pkg.scan.scan_recording.return_value = dict(
            channel_mapping={'swap_check': dict(suspected=swapped, reason='verify roles')},
            signal_check=dict(judged=True, faults=list(faults)), note='test', duration_sec=12,
            candidates=candidates,
            short_overlaps=[], short_stops=[], pause_starts=[])
        return self.pkg.autopsy.run_autopsy(str(self.path), platforms=platforms,
                                            fix_notes=['live note'], **kw)

    def views(self, result, page):
        a, h = self.pkg.autopsy, self.handoff
        doc = h.build_handoff(result, str(self.path), now=datetime.datetime(2025, 1, 1))
        return (a.render_text(result), a.render_brief(result), page,
                json.dumps(dict(result, source_path='call.wav')), json.dumps(doc), h.render_handoff_html(doc))

    def test_clean_and_left_out_bytes(self):
        # SHA-256 of the six outputs above captured before changing the code.
        left_out = dict(code='noise_left_out', channel='caller', message='excluded')
        for faults, expected in [
            ([], '69cf478c18938bfa5edf3b38fa065ce17ff9e3bd891cf3731d35fcc78f74f0ad'),
            ([left_out], 'f20e5878b7044c06b32de20a653c38ab25c1d4d42c74a146c3777f3276794b1b'),
        ]:
            with self.subTest(faults=faults):
                self.pkg.signal_check.noise_counted.return_value = bool(faults)  # separate pin policy
                result, page = self.check_call(faults)
                # The byte oracle includes these paths in both text and JSON.
                for key, ext in (('report_path', 'html'), ('envelope_path', 'json')):
                    name = f"autopsy-{result['id']}.{ext}"
                    self.assertEqual(result[key], os.path.join('hotato-output', name))
                    result[key] = result[key].replace(os.sep, '/')
                views = self.views(result, page)
                self.assertIn('startSpeakingPlan.waitSeconds', views[0])
                self.assertEqual(hashlib.sha256('\0'.join(views).encode()).hexdigest(), expected)

    def test_warning_alone_does_not_block_the_html_fallback(self):
        faults = [dict(code='background_sound', channel='agent', noise_counted=False, message='hum')]
        result, page = self.check_call(faults, platforms=None, hide_source=True)
        self.assertNotIn('advice_withheld', result['channel_mapping'])
        self.assertIn('First setting to check.', page)

    def test_either_channel(self):
        for channel in ('caller', 'agent'):
            with self.subTest(channel=channel):
                faults = [dict(code='background_sound', channel=channel, noise_counted=True, message='hum')]
                result, page = self.check_call(faults, channel_explicit=True)
                self.assertEqual([(i['t_sec'], i['severity'], i['fix']) for i in result['incidents']],
                                 [(2, 'CRITICAL', []), (6, 'WARNING', [])])
                notice = result['channel_mapping']['advice_withheld']
                self.assertIn('listen to the moment before you change anything', notice.lower())
                self.assertIn('background sound', notice)
                self.assertEqual(page.count(notice), 2)
                for view in self.views(result, page):
                    self.assertIn(notice, view)
                    for leak in ('startSpeakingPlan', 'responsiveness', 'live note', 'First setting',
                                 'platform_fix', 'If the left channel', '--platform', 'data-slot='):
                        self.assertNotIn(leak, view)
                # No --platform: the card would otherwise generate a generic or stack fix.
                for stack in (None, 'vapi'):
                    _, shared = self.check_call(faults, platforms=None, stack=stack, hide_source=True)
                    self.assertIn(notice, shared)
                    self.assertNotIn('First setting', shared)

    def test_other_kinds_and_merged_overlap_keep_measurements(self):
        candidates = [
            dict(kind='overlap_while_agent_talking', t_sec=1, durations={'overlap_sec': 1.4}),
            dict(kind='overlap_while_agent_talking', t_sec=2, durations={'overlap_sec': .3},
                 agent_reaction=dict(went_silent_within_search=True, after_sec=.3)),
            dict(kind='echo_correlated_activity', t_sec=4, durations={'activity_sec': .8}),
            dict(kind='long_response_gap', t_sec=5, durations={'gap_sec': 6}),
            dict(kind='agent_stop_no_caller', t_sec=6, durations={'trailing_silence_sec': 5}),
        ]
        clean, _ = self.check_call(candidates=candidates)
        self.assertTrue(all(i['fix'] for i in clean['incidents']))
        for channel in ('caller', 'agent'):
            faults = [dict(code='noise', channel=channel, message='crowd', noise_counted=True)]
            result, page = self.check_call(faults, candidates=candidates)
            for key in ('summary', 'problems', 'scorecard'):
                self.assertEqual(result[key], clean[key])
            self.assertEqual(result['incidents'], [dict(i, fix=[]) for i in clean['incidents']])
            self.assertNotIn('First setting', page)

    def test_prefilled_setting_cannot_return_in_drawer_or_handoff(self):
        faults = [dict(code='noise', channel='caller', noise_counted=True, message='hum')]
        result, _ = self.check_call(faults)
        clean, _ = self.check_call()
        result['incidents'][0]['fix'] = clean['incidents'][0]['fix']
        page = self.pkg.autopsy.build_report_html(result, [('caller', [.1]), ('agent', [.2])])
        self.assertNotIn('startSpeakingPlan', page)
        self.assertNotIn('data-slot=', page)
        doc = self.handoff.build_handoff(result, str(self.path))
        self.assertNotIn('platform_fix', doc['incidents'][0])

    def test_swap_takes_precedence(self):
        faults = [dict(code='background_sound', channel='agent', noise_counted=True, message='hum')]
        result, page = self.check_call(faults, swapped=True)
        for view in self.views(result, page):
            self.assertIn('channels may be swapped', view)
            self.assertNotIn('listen to the moment before you change anything', view.lower())
            self.assertNotIn('startSpeakingPlan', view)
        # Confirming the side settles the swap, not the noise.
        confirmed, _ = self.check_call(faults, swapped=True, channel_explicit=True)
        self.assertIn('background sound', confirmed['channel_mapping']['advice_withheld'])
        self.assertTrue(all(i['fix'] == [] for i in confirmed['incidents']))

    def test_windows_swap_advice(self):
        result, _ = self.check_call(swapped=True, platforms=['vapi'])
        paths = SimpleNamespace(isabs=ntpath.isabs, relpath=lambda p: ntpath.relpath(p, r'C:\work'))
        with patch.object(self.pkg.channels, 'os', SimpleNamespace(name='nt', path=paths)):
            for path, shown in [(r"D:\Pat's Calls\call.wav", r"D:\Pat's Calls\call.wav"),
                                (r"C:\work\Pat's Calls\call.wav", r"Pat's Calls\call.wav")]:
                result['source_path'] = path
                for render in (self.pkg.autopsy.render_text, self.pkg.autopsy.render_brief):
                    self.assertIn(f'hotato check "{shown}" --caller-channel right --platform vapi',
                                  render(result))

    def test_folder_and_alert_do_not_infer_a_swap(self):
        faults = [dict(code='noise', channel='agent', noise_counted=True, message='hum')]
        self.check_call(faults)
        sf = self.folder
        folder, _ = sf.run_scan_folder(str(self.path.parent))
        call = folder['calls'][0]
        notice = call['advice_withheld']
        event = dict(advice_withheld=notice, incidents=[dict(severity='critical', type='talk-over',
                                                            at_s=2, detail='detail')])
        for view in (sf.render_text(folder, []), sf._channel_html(sf.shared_summary(folder), html.escape),
                     '\n'.join(self.monitor._incident_lines(event))):
            self.assertIn(notice, view)
            self.assertNotIn('If the left channel', view)
        rule = dict(id='test', when=dict(incident_type='talk-over', severity_at_least='critical'))
        self.assertNotIn('If the left channel', self.monitor._describe_hit(rule, event))
        folder['calls'].append(dict(source='other.wav', advice_withheld='check roles'))
        mixed = sf._folder_advice(folder)
        self.assertIn('call.wav: ' + notice, mixed)
        self.assertIn('other.wav: check roles', mixed)

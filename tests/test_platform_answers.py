"""Offline regressions for unlabelled recordings and provider responses."""
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hotato import amazon_connect_pull as aws
from hotato import capture, cli, ingest, kore_pull, scanfolder
from hotato import dialogflow_cx_pull as cx
from hotato.integrations import deepgram

from ._one import only

REF = Path(capture.__file__).parent / 'data/audio/01-hard-interruption.example.wav'


class PlatformAnswers(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.event = self.root / 'events.json'

    def scan(self, *flags, media=None, fmt='json'):
        out = io.StringIO()
        doc = {'artifact': {'recording': {'stereoUrl': 'https://example.org/a.wav'}}}
        with patch.object(capture, '_http_get_json', return_value=doc), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', return_value=media or REF.read_bytes()), \
                patch.object(scanfolder, 'persist_run', return_value=[]), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli.main(['scan', '--from', 'vapi', '--call-id', 'x', '--dir', str(self.root),
                           '--api-key', 'test', '--format', fmt, *flags])
        return rc, json.loads(out.getvalue()) if fmt == 'json' else out.getvalue()

    def assert_assumed_left(self, mapping):
        self.assertEqual((mapping['caller_channel'], mapping['agent_channel']), (0, 1))
        self.assertEqual(mapping['source'], 'assumed')
        self.assertIn('--caller-channel right', mapping['why'])

    def test_scan_unknown_order_says_so(self):
        rc, doc = self.scan()
        self.assertEqual(rc, 0, doc.get('message'))
        self.assert_assumed_left(doc['channel_mapping'])
        rc, text = self.scan(fmt='text')
        self.assertEqual(rc, 0, text)
        self.assertIn('--caller-channel right', text)

    def test_scan_right(self):
        rc, doc = self.scan('--caller-channel', 'right')
        self.assertEqual(rc, 0)
        mapping = doc['channel_mapping']
        self.assertEqual((mapping['caller_channel'], mapping['agent_channel']), (1, 0))
        self.assertEqual(mapping['source'], 'flag')

    def test_event_unknown_order_says_so(self):
        audio = self.root/'call.wav'
        audio.write_bytes(REF.read_bytes())
        self.event.write_text(json.dumps({'recording_path': str(audio)}))
        out = io.StringIO()
        with patch.dict(os.environ, HOTATO_INGEST_DIR=str(self.root)), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(ingest.run_ingest('pipecat', event=str(self.event), fmt='json'), 0)
        self.assert_assumed_left(json.loads(out.getvalue())['channel_mapping'])

    def test_capture_unknown_order_says_so(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            capture.run_capture('twilio', stereo=str(REF))
        self.assertIn('--caller-channel right', out.getvalue())
        self.assert_assumed_left(capture.score(str(REF), stack='twilio')['channel_mapping'])
        right = capture.score(str(REF), stack='twilio', caller_channel=1)
        self.assertEqual(right['channel_mapping']['source'], 'flag')

    def test_bulk_unknown_order_says_so(self):
        err = io.StringIO()
        with redirect_stderr(err):
            res = capture._score_pulled({'pulled': [{'id': 'a', 'path': str(REF)}]},
                                        stack='retell')
        self.assert_assumed_left(res['results'][0]['channel_mapping']) \
            if 'results' in res else self.assertIn('--caller-channel right', err.getvalue())

    def test_deepgram_saved_order(self):
        self.event.write_text('{"type":"Welcome","request_id":"session"}')
        opts = dict(stereo=str(REF), keep=str(self.root))
        for caller, expected in [(None, (0, 1)), (1, (1, 0))]:
            result = deepgram.import_session(str(self.event), caller_channel=caller, **opts)
            audio = json.loads(Path(result['record_path']).read_text())['audio']
            self.assertEqual((audio['caller_channel'], audio['agent_channel']), expected)

    def test_connect_unverified(self):
        rec = {'Location': 'bucket/file.wav', 'MediaStreamType': 'AUDIO'}
        for role, pair in [('SYSTEM', (None, None)), (None, (None, None)), ('AGENT', (0, 1))]:
            rec['ParticipantType'] = role
            audio = aws.to_call_record({'Id': 'x', 'Recordings': [rec]})['audio']
            self.assertEqual((audio['caller_channel'], audio['agent_channel']), pair)

    def test_kore_partial(self):
        files = [{'channel': 'caller', 'url': 'https://example.org/c'}]
        doc = {'data': {'recordings': [{'files': files}]}}
        with self.assertRaisesRegex(ValueError, 'mixed'):
            kore_pull.pick_file(doc)
        files.append({'channel': 'mixed', 'url': 'https://example.org/m'})
        self.assertEqual(kore_pull.pick_file(doc), files[1])

    def test_twilio_listing(self):
        pages = [{'recordings': [{'sid': 'old', 'date_created': 'Wed, 01 Jan 2025 00:00:00 +0000'}],
                  'next_page_uri': '/2010-04-01/Accounts/AC/Recordings.json?PageToken=PA'},
                 {'recordings': [{'sid': 'new', 'date_created': 'Wed, 01 Jan 2025 01:00:01 +0100'}]}]
        with patch.object(capture, '_http_get_json', side_effect=pages) as get:
            rows = capture.list_calls('twilio', dict(account_sid='AC', auth_token='x'),
                                      since=1735689601, limit=2)
        self.assertEqual(rows, [{'id': 'new', 'created': 1735689601.0}])
        self.assertIn('PageToken=PA', get.call_args.args[0])

    def test_cx_object_pages(self):
        pages = [{'items': [{'name': 'x/a.json'}], 'nextPageToken': 'a+b'},
                 {'items': [{'name': 'x/b.mulaw'}]}]
        with patch.object(capture, '_http_get_json', side_effect=pages) as get:
            name = cx._audio_object('x', dict(audio_bucket='example', access_token='x'))
        self.assertEqual(name, 'x/b.mulaw')
        self.assertIn('pageToken=a%2Bb', get.call_args.args[0])

    def test_deepgram_mono_is_not_an_order_problem(self):
        import wave
        self.event.write_text('{"type":"Welcome","request_id":"session"}')
        mono = str(self.root / 'mono.wav')
        with wave.open(mono, 'wb') as wav:
            wav.setparams((1, 2, 8000, 0, 'NONE', ''))
            wav.writeframes(bytes(16000))
        with self.assertRaisesRegex(ValueError, 'not a 2-channel'):
            deepgram.import_session(str(self.event), stereo=mono)
        imported = deepgram.import_session(str(self.event), caller=mono, agent=mono,
                                           keep=str(self.root))
        self.assertEqual(imported['record']['audio']['caller_channel'], 0)

    def test_deepgram_cli_right(self):
        self.event.write_text('{"type":"Welcome","request_id":"session"}')
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli.main(['ingest', '--stack', 'deepgram', '--event', str(self.event),
                           '--stereo', str(REF), '--keep', str(self.root),
                           '--caller-channel', 'right', '--format', 'json'])
        self.assertEqual(rc, 0)
        doc = json.loads(out.getvalue())
        self.assertEqual(doc['call_record']['audio']['caller_channel'], 1)
        self.assertEqual(doc['channel_mapping']['caller_channel'], 1)

    def test_named_vapi_tracks(self):
        import wave
        tracks = []
        for sample in (1, 2):
            buf = io.BytesIO()
            with wave.open(buf, 'wb') as wav:
                wav.setparams((1, 2, 8000, 0, 'NONE', ''))
                wav.writeframes(bytes([sample, 0]) * 8000)
            tracks.append(buf.getvalue())
        pair = {'customerUrl': 'https://example.org/c', 'assistantUrl': 'https://example.org/a'}
        doc = {'artifact': {'recording': {'mono': pair}}}
        with patch.object(capture, '_http_get_json', return_value=doc), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', side_effect=tracks):
            path = capture.capture_vapi(call_id='x', api_key='test', out_path=str(self.root/'x.wav'))
        with wave.open(path) as wav:
            self.assertEqual(wav.readframes(1), bytes([1, 0, 2, 0]))
        rows = [{'path': path}]
        sides = {}
        self.assertEqual(capture._folder_channels('vapi', str(self.root), rows, None, None,
                                                  sides), (0, 1))
        self.assertEqual(sides['source'], 'platform')
        with self.assertRaisesRegex(ValueError, 'different layouts'):
            capture._folder_channels('vapi', str(self.root), rows, 1, 0)
        (self.root / 'older.wav').write_bytes(REF.read_bytes())
        self.assertEqual(capture._folder_channels('vapi', str(self.root), rows, None, None,
                                                  sides), (0, 1))
        self.assertEqual(sides['source'], 'assumed')

    def test_log_alone_cannot_label_stereo(self):
        record = deepgram.call_record_from_events([{'type': 'Welcome', 'request_id': 'x'}],
                                                  audio_path=str(REF))
        self.assertIsNone(record['audio']['caller_channel'])
        self.assertIsNone(record['audio']['agent_channel'])

    def test_agent_flag_also_identifies_order(self):
        rc, doc = self.scan('--agent-channel', 'left')
        self.assertEqual(rc, 0, doc.get('message'))
        self.assertEqual(doc['channel_mapping']['caller_channel'], 1)

    def test_explicit_left_keeps_scores(self):
        from hotato import core
        old = core.run_single(stereo=str(REF), stack='vapi', expect='yield')
        new = capture.score(str(REF), stack='vapi', caller_channel=0)
        self.assertEqual(new['summary'], old['summary'])
        self.assertEqual(new['events'], old['events'])

    def test_named_track_ingest_does_not_claim_manual_choice(self):
        import wave
        tracks = [io.BytesIO(), io.BytesIO()]
        with wave.open(str(REF)) as wav:
            frames = wav.readframes(wav.getnframes())
            for idx, track in enumerate(tracks):
                with wave.open(track, 'wb') as w:
                    w.setparams((1, 2, wav.getframerate(), 0, 'NONE', ''))
                    w.writeframes(b''.join(frames[i:i+2] for i in range(idx*2, len(frames), 4)))
        pair = {'customerUrl': 'https://example.org/c', 'assistantUrl': 'https://example.org/a'}
        doc = {'artifact': {'recording': {'mono': pair}}}
        out = io.StringIO()
        with patch.dict(os.environ, VAPI_API_KEY='test'), \
                patch.object(capture, '_http_get_json', return_value=doc), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', side_effect=[t.getvalue() for t in tracks]), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = ingest.run_ingest('vapi', call_id='x', out=str(self.root/'x.wav'), fmt='json')
        self.assertEqual(rc, 0)
        mapping = json.loads(out.getvalue())['channel_mapping']
        self.assertEqual(mapping['caller_channel'], 0)
        self.assertEqual(mapping['source'], 'platform')
        self.assertIn('customer', mapping['why'])

    def test_kore_rejects_separate_legs_before_download(self):
        files = [{'channel': role, 'url': 'https://example.org/' + role}
                 for role in ('agent', 'caller')]
        doc = {'data': {'recordings': [{'files': files}]}}
        with patch.object(capture, '_http_get_json', return_value=doc), \
                patch.object(capture, '_download') as download:
            with self.assertRaisesRegex(ValueError, 'mixed'):
                kore_pull.fetch('s', dict(api_key='test', project_id='p'), allow_mono=True)
            download.assert_not_called()
        files.append({'channel': 'MIXED', 'url': 'https://example.org/m'})
        self.assertEqual(kore_pull.pick_file(doc), files[-1])

    def test_connect_side_file_matches_download(self):
        def contact(role):
            return {'Id': 'x', 'Recordings': [{'Location': 'bucket/' + role + '.wav',
                                                'ParticipantType': role}]}
        creds = dict(region='us-east-1', access_key_id='test', secret_access_key='test')
        with patch.object(aws, 'describe_contact', side_effect=[contact('IVR'), contact('AGENT')]) as get, \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', return_value=REF.read_bytes()) as download:
            res = capture.pull('amazon-connect', creds, ids=['x'], out_dir=str(self.root))
        self.assertEqual(res['skipped'], [])
        row = res['pulled'][0]
        self.assertIn('/IVR.wav', download.call_args.args[0])
        record = json.loads(Path(row['record']).read_text())
        self.assertEqual(record['provider']['recording_participant_type'], 'IVR')
        self.assertEqual(get.call_count, 1)
        self.assertEqual(record['audio']['caller_channel'], 1)
        self.assertEqual(record['audio']['agent_channel'], 0)
        self.assertEqual(capture._folder_channels('amazon-connect', str(self.root),
                                                  res['pulled'], None, None), (1, 0))

    def test_connect_scan_uses_recording_kind(self):
        creds = dict(region='us-east-1', access_key_id='test', secret_access_key='test',
                     instance_id='example')
        for role, expected in [('AGENT', 0), ('IVR', 1)]:
            doc = {'Id': 'x', 'Recordings': [{'Location': 'bucket/x.wav', 'ParticipantType': role}]}
            out = io.StringIO()
            with patch.object(capture, 'resolve_creds', return_value=creds), \
                    patch.object(aws, 'describe_contact', return_value=doc), \
                    patch.object(capture, '_validate_download_url'), \
                    patch.object(capture, '_http_get', return_value=REF.read_bytes()), \
                    patch.object(scanfolder, 'persist_run', return_value=[]), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = cli.main(['scan', '--from', 'amazon-connect', '--call-id', 'x',
                               '--dir', str(self.root), '--format', 'json'])
            data = json.loads(out.getvalue())
            self.assertEqual(rc, 0, data.get('message'))
            self.assertEqual(data['channel_mapping']['caller_channel'], expected)
            self.assertEqual(data['channel_mapping']['source'], 'platform')

    def test_connect_manual_order_is_not_lost(self):
        creds = dict(region='us-east-1', access_key_id='test', secret_access_key='test',
                     instance_id='example')
        doc = {'Id': 'x', 'Recordings': [{'Location': 'bucket/x.wav'}]}
        out = io.StringIO()
        with patch.object(capture, 'resolve_creds', return_value=creds), \
                patch.object(aws, 'describe_contact', return_value=doc), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', return_value=REF.read_bytes()), \
                patch.object(scanfolder, 'persist_run', return_value=[]), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli.main(['scan', '--from', 'amazon-connect', '--call-id', 'x',
                           '--dir', str(self.root), '--format', 'json', '--caller-channel', 'right'])
        self.assertEqual(rc, 0, out.getvalue()[:300])
        audio = json.loads(only(self.root.glob('*.call.json')).read_text())['audio']
        self.assertEqual((audio['caller_channel'], audio['agent_channel']), (1, 0))

    def test_twilio_page_number_and_partial_overlap(self):
        pages = [{'recordings': [{'sid': 'a'}], 'next_page_uri': '/Recordings.json?Page=1'},
                 {'recordings': [{'sid': 'a'}, {'sid': 'b'}]}]
        with patch.object(capture, '_http_get_json', side_effect=pages) as get:
            rows = capture.list_calls('twilio', dict(account_sid='AC', auth_token='test'), limit=2)
        self.assertEqual([row['id'] for row in rows], ['a', 'b'])
        self.assertIn('Page=1', get.call_args.args[0])

    def test_conflicting_channel_options(self):
        for flags in [('--caller-channel', 'left', '--caller-channel=right'),
                      ('--agent-channel', '0', '--agent-channel', '1')]:
            with self.subTest(flags=flags):
                rc, doc = self.scan(*flags)
                self.assertEqual(rc, 2)
                self.assertIn(flags[0], doc['message'])
        rc, doc = self.scan('--caller-channel', 'right', '--caller-channel=1')
        self.assertEqual(rc, 0)
        self.assertEqual(doc['channel_mapping']['caller_channel'], 1)

    def test_ingest_conflicting_flags(self):
        out = io.StringIO()
        self.event.write_text('{"type":"Welcome","request_id":"x"}')
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli.main(['ingest', '--stack', 'deepgram', '--event', str(self.event),
                           '--stereo', str(REF), '--keep', str(self.root), '--format', 'json',
                           '--caller-channel=0', '--caller-channel', 'right'])
        self.assertEqual(rc, 2)
        self.assertIn('--caller-channel', json.loads(out.getvalue())['message'])
        self.assertFalse(list(self.root.glob('*.call.json')))

    def test_duplicated_stereo_cannot_be_fixed_with_a_flag(self):
        import wave
        path = self.root / 'duplicate.wav'
        with wave.open(str(REF)) as source, wave.open(str(path), 'wb') as dest:
            dest.setparams(source.getparams())
            raw = source.readframes(source.getnframes())
            dest.writeframes(b''.join(raw[i:i+2] * 2 for i in range(0, len(raw), 4)))
        self.event.write_text(json.dumps({'recording_path': str(path)}))
        with patch.dict(os.environ, HOTATO_INGEST_DIR=str(self.root)), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ingest.IngestError, 'same signal|identical'):
                ingest.run_ingest('pipecat', event=str(self.event), caller_channel=0)
        rc, doc = self.scan('--caller-channel', 'left', media=path.read_bytes())
        self.assertEqual(rc, 2)
        self.assertRegex(doc['message'], 'same signal|identical')
        with self.assertRaisesRegex(ValueError, 'same signal|identical'):
            capture.score(str(path), caller_channel=0)

    def test_twilio_cursor_cycle(self):
        pages = [{'recordings': [], 'next_page_uri': '?PageToken=' + t} for t in ('a', 'b', 'a')]
        with patch.object(capture, '_http_get_json', side_effect=pages) as get:
            with self.assertRaisesRegex(ValueError, 'repeated'):
                capture.list_calls('twilio', dict(account_sid='AC', auth_token='test'))
        self.assertEqual(get.call_count, 3)

    def test_twilio_empty_middle_page(self):
        pages = [{'recordings': [{'sid': 'a'}], 'next_page_uri': '?PageToken=a'},
                 {'recordings': [], 'next_page_uri': '?PageToken=b'}, {'recordings': [{'sid': 'b'}]}]
        with patch.object(capture, '_http_get_json', side_effect=pages):
            rows = capture.list_calls('twilio', dict(account_sid='AC', auth_token='test'))
        self.assertEqual([row['id'] for row in rows], ['a', 'b'])

    def test_cx_repeated_page_token(self):
        creds = dict(audio_bucket='example', access_token='test', agent='projects/p/locations/global/agents/a')
        for fn in [lambda: cx._audio_object('x', creds), lambda: cx.list_calls(creds, None, 10)]:
            with self.subTest(fn=fn), patch.object(capture, '_http_get_json',
                                                     return_value={'nextPageToken': 'again'}) as get:
                with self.assertRaisesRegex(ValueError, 'repeated'):
                    fn()
                self.assertEqual(get.call_count, 2)

    def test_cx_empty_middle_page(self):
        creds = dict(audio_bucket='example', access_token='test', agent='projects/p/locations/global/agents/a')
        pages = [{'nextPageToken': 'a', 'items': [{'name': 'x/extra.json'}]},
                 {'nextPageToken': 'b'}, {'items': [{'name': 'x/call.wav'}]}]
        with patch.object(capture, '_http_get_json', side_effect=pages):
            self.assertEqual(cx._audio_object('x', creds), 'x/call.wav')
        pages = [{'nextPageToken': 'a', 'conversations': [{'name': 'p/x'}]},
                 {'nextPageToken': 'b'}, {'conversations': [{'name': 'p/y'}]}]
        with patch.object(capture, '_http_get_json', side_effect=pages):
            self.assertEqual([r['id'] for r in cx.list_calls(creds, None, 10)], ['x', 'y'])

    def test_connect_mixed_layout_batch(self):
        creds = dict(region='us-east-1', access_key_id='test', secret_access_key='test')
        contacts = [{'Id': role, 'Recordings': [{'Location': 'bucket/' + role + '.wav',
                                                 'ParticipantType': role}]}
                    for role in ('AGENT', 'IVR')]
        with patch.object(aws, 'describe_contact', side_effect=contacts), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', return_value=REF.read_bytes()):
            res = capture.pull('amazon-connect', creds, ids=['AGENT', 'IVR'], out_dir=str(self.root))
        self.assertEqual(len(res['pulled']), 2)
        sides = {}
        self.assertEqual(capture._folder_channels('amazon-connect', str(self.root),
                                                  res['pulled'], None, None, sides), (0, 1))
        self.assertEqual(list(sides['by_file'].values()), [1])
        self.assertEqual(sides['source'], 'platform')
        for caller in (0, 1):
            with self.assertRaisesRegex(ValueError, 'different layouts'):
                capture._folder_channels('amazon-connect', str(self.root), res['pulled'],
                                         caller, None)
        with patch.object(scanfolder, 'persist_run', return_value=[]):
            _, calls = scanfolder.run_scan_folder(str(self.root), caller_by_file=sides['by_file'])
        self.assertEqual(sorted(c['channel_mapping']['caller_channel'] for c, _ in calls), [0, 1])

    def test_kore_unnamed_channel_still_runs(self):
        track = {'channel': 'agent', 'url': 'https://example.org/a'}
        for unnamed in ({'channel': None, 'url': 'https://example.org/n'},
                        {'url': 'https://example.org/n'}):
            with self.subTest(unnamed=unnamed):
                doc = {'data': {'recordings': [{'files': [track, unnamed]}]}}
                self.assertEqual(kore_pull.pick_file(doc), unnamed)

    def test_earlier_menu_download_keeps_its_side(self):
        creds = dict(region='us-east-1', access_key_id='test', secret_access_key='test')
        contacts = [{'Id': role, 'Recordings': [{'Location': 'bucket/' + role + '.wav',
                                                 'ParticipantType': role}]}
                    for role in ('IVR', 'AGENT')]
        with patch.object(aws, 'describe_contact', side_effect=contacts), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', return_value=REF.read_bytes()):
            capture.pull('amazon-connect', creds, ids=['IVR'], out_dir=str(self.root))
            later = capture.pull('amazon-connect', creds, ids=['AGENT'], out_dir=str(self.root))
        sides = {}
        self.assertEqual(capture._folder_channels('amazon-connect', str(self.root),
                                                  later['pulled'], None, None, sides), (0, 1))
        self.assertEqual([(Path(p).name, side) for p, side in sides['by_file'].items()],
                         [('amazon-connect__IVR.wav', 1)])
        self.assertEqual(sides['source'], 'platform')

    def rank_pulled(self, kind, fmt):
        creds = dict(region='us-east-1', access_key_id='test', secret_access_key='test')
        rec = {'Location': 'bucket/x.wav'}
        if kind:
            rec['ParticipantType'] = kind
        out = io.StringIO()
        with patch.object(capture, 'resolve_creds', return_value=creds), \
                patch.object(aws, 'describe_contact', return_value={'Id': 'x', 'Recordings': [rec]}), \
                patch.object(capture, '_validate_download_url'), \
                patch.object(capture, '_http_get', return_value=REF.read_bytes()), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli.main(['check', '--rank', '--stack', 'amazon-connect', '--call-id', 'x',
                           '--state', str(self.root / 'state.json'), '--format', fmt])
        return rc, out.getvalue()

    def test_rank_pulled_call_uses_recording_kind(self):
        rc, out = self.rank_pulled('IVR', 'json')
        self.assertEqual(rc, 0, out[:300])
        mapping = json.loads(out)['channel_mapping']
        self.assertEqual((mapping['caller_channel'], mapping['source']), (1, 'platform'))
        state = json.loads((self.root / 'state.json').read_text())
        self.assertIn('"caller_channel": 1', json.dumps(state))

    def test_rank_pulled_call_names_the_assumed_side(self):
        rc, out = self.rank_pulled(None, 'text')
        self.assertEqual(rc, 0, out[:300])
        self.assertIn('caller = left', out)
        self.assertIn('--caller-channel right', out)

    def test_deepgram_record_says_the_side_was_assumed(self):
        self.event.write_text('{"type":"Welcome","request_id":"x"}')
        for flag, expected in [(None, 'assumed'), (0, 'user')]:
            with self.subTest(flag=flag):
                done = deepgram.import_session(str(self.event), stereo=str(REF),
                                               keep=str(self.root), caller_channel=flag)
                saved = json.loads(Path(done['record_path']).read_text())['audio']
                self.assertEqual(saved.get('channel_source'), expected)

    def test_monitor_reads_a_pulled_call_by_the_known_side(self):
        from hotato import monitor

        for known, expected, source in [(1, 1, 'platform'), (None, 0, 'assumed')]:
            def fetch(stack, ident, creds, dest, allow_mono=False):
                Path(dest).write_bytes(REF.read_bytes())
                return capture._RecordingPath(dest, known)

            with self.subTest(known=known):
                store = monitor.Store(str(self.root / source))
                mon = monitor.Monitor(
                    'amazon-connect', store, [], monitor.Destinations(use_env=False),
                    lister=lambda *a, **k: [{'id': source, 'created': time.time() - 60}],
                    fetcher=fetch)
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    mon.run_cycle()
                saved = only(Path(store.autopsy_dir).glob('autopsy-*.json'))
                mapping = json.loads(saved.read_text())['channel_mapping']
                self.assertEqual((mapping['caller_channel'], mapping['source']),
                                 (expected, source))

    def test_refused_scan_names_the_assumed_side(self):
        import wave
        path = self.root / 'one-sided.wav'
        with wave.open(str(REF)) as source, wave.open(str(path), 'wb') as dest:
            dest.setparams(source.getparams())
            raw = source.readframes(source.getnframes())
            dest.writeframes(b''.join(raw[i:i+2] + b'\0\0' for i in range(0, len(raw), 4)))
        rc, doc = self.scan(media=path.read_bytes())
        self.assertEqual(rc, 2)
        self.assertIn('caller = left', doc['message'])
        self.assertIn('--caller-channel right', doc['message'])

    def test_ingest_help_does_not_require_the_side(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit):
            cli.main(['ingest', '--help'])
        text = ' '.join(out.getvalue().split())
        self.assertNotIn('required for unknown stereo layouts', text)
        self.assertIn('default left, and the report says when it was assumed', text)


if __name__ == '__main__':
    unittest.main()

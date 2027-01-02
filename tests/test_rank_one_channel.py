"""`hotato check --rank` on a one-channel recording names no caller or agent side."""
import io
import json
import tempfile
import unittest
import wave
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hotato import capture, cli, investigate
from hotato.channels import mapping_block, mapping_line

ONE_CHANNEL = mapping_block(None, None, False)  # what autopsy and the monitor say


class RankOneChannel(unittest.TestCase):
    def rank(self, fmt, *flags):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        mono = str(root / 'mono.wav')
        with wave.open(mono, 'wb') as wav:
            wav.setparams((1, 2, 8000, 0, 'NONE', ''))
            wav.writeframes(bytes(16000))
        out = io.StringIO()
        with patch.object(capture, 'resolve_creds', return_value={}), \
                patch.object(capture, 'fetch_one', return_value=mono), \
                patch.object(investigate, '_capture_config_snapshot', return_value=None), \
                patch('urllib.request.urlopen', side_effect=AssertionError('no web request')), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli.main(['check', '--rank', '--stack', 'kore', '--call-id', 'x', '--allow-mono',
                           '--state', str(root / 'state.json'), '--format', fmt, *flags])
        return rc, out.getvalue()

    def test_rank_one_channel_text_names_no_sides(self):
        for flags in [(), ('--caller-channel', 'right')]:
            with self.subTest(flags=flags):
                rc, out = self.rank('text', *flags)
                shown = f'exit {rc}\n{out}'
                for words in ('caller = ', 'agent = ', 'taken as the', 'set by --caller-channel'):
                    self.assertNotIn(words, out, shown)
                self.assertIn(mapping_line(ONE_CHANNEL).strip(), out, shown)
                self.assertIn('NOT SCORABLE', out, shown)
                self.assertIn('no candidates scanned', out, shown)

    def test_rank_one_channel_json_names_no_sides(self):
        rc, out = self.rank('json')
        doc = json.loads(out)
        self.assertEqual(doc['channel_mapping'], ONE_CHANNEL, f'exit {rc}')
        self.assertFalse(doc['trust']['scorable'])
        self.assertEqual(doc['total_candidates'], 0)


if __name__ == '__main__':
    unittest.main()

"""Selection must not reward a change of trials between rounds."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hotato import improve


class ImproveSelection(unittest.TestCase):
    def run_rounds(self, *scores):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = root / 'agent.json'
        config.write_text('{"x": 0}\n', encoding='utf-8')
        with patch.object(improve, '_run_suite', side_effect=scores):
            return improve.run_improve(tmp.name, str(config), 'cmd:agent',
                                       improve.sweep_proposer('x=1,2'),
                                       out_dir=tmp.name, rounds=len(scores) - 1)

    def test_missing_trial_ids_cannot_win_or_end_search(self):
        base = dict(a=True, b=True, c=False, d=False)
        result = self.run_rounds(base, {'a': True}, dict(base, c=True))
        self.assertEqual([r['kept'] for r in result['history']], [True, False, True])
        self.assertEqual(result['best_rate'], 0.75)
        self.assertEqual(result['comparison']['trials'], 4)

    def test_newly_scorable_passes_cannot_hide_regression(self):
        base = dict(a=True, b=False, c=False, d=False, e=None, f=None)
        result = self.run_rounds(base, dict(base, a=False, e=True, f=True))
        self.assertFalse(result['improved'])  # 2/6 > 1/4, but 0/4 on comparable calls
        self.assertIsNone(result['patch'])
        self.assertEqual(result['best_rate'], 0.25)
        self.assertEqual(Path(result['best_config']).read_text(), '{"x": 0}\n')

    def test_real_gain_still_wins_with_new_scores_and_silence(self):
        base = dict(a=True, b=False, c=False, d=False, e=None)
        result = self.run_rounds(base, dict(base, b=True, d=None, e=True))
        self.assertTrue(result['improved'])
        self.assertEqual(result['best_rate'], 0.6)  # silence still counts as failure
        self.assertEqual(result['comparison']['difference'], 0.25)

    def test_later_round_must_not_lose_to_the_baseline_on_its_calls(self):
        base = dict(a=True, b=False, c=False, d=None, e=None)
        first = dict(base, b=True, d=False, e=False)
        ties = dict(base, d=True, e=True)  # beats first 3/5 vs 2/5, ties base 1/3
        for second, kept in ((ties, True), (dict(ties, a=False, b=False, c=False, d=True, e=True), False)):
            result = self.run_rounds(base, first, second)
            self.assertEqual([r['kept'] for r in result['history']], [True, True, kept])
        # beats the best so far, 3/6 against 2/5, but lost the one call that the first config held
        rounds = [dict(zip('abcdef', (dict(H=True, F=False, U=None)[x] for x in r))) for r in ('HFFUUU', 'HHFFFU', 'FFFHHH')]
        self.assertEqual([r['kept'] for r in self.run_rounds(*rounds)['history']], [True, True, False])

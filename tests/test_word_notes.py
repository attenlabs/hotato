"""Caller text and word times, without the recording scanner."""
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


def load_words_module():
    package = ModuleType('_word_test')
    package.__path__ = [str(Path(__file__).resolve().parents[1] / 'src/hotato')]
    with patch.dict(sys.modules, {
        '_word_test': package,
        '_word_test.scan': ModuleType('scan'),
        '_word_test.errors': SimpleNamespace(load_json_file=None),
        '_word_test.incident_actions': SimpleNamespace(
            CUT_OFF_MID_SENTENCE='cut', STOP_WORD_IGNORED='stop', STOPPED_FOR_AGREEMENT='agree'),
    }):
        from _word_test import words
        return words


words = load_words_module()


class CallerWords(unittest.TestCase):
    def test_stop_beside_note(self):
        for text in ('yes, *laughs* *stop*', 'yes, *stop* [noise]', '*stop* *laughs*',
                     'yes, *hold* *on*', 'yes, **hang** *on*', 'yes, *excuse* *me*',
                     'yes, *hold* [noise] *on*', 'yes, *hold* *laughs* *on!*',
                     'yes, *laughs**stop*', 'yes, *hold  on*', 'yes, *please stop*', 'yes, *just wait*'):
            with self.subTest(text=text):
                self.assertEqual(words.meaning(text), 'stop')
        self.assertEqual(words.meaning('yes, *laughs*'), 'agreement')
        self.assertEqual(words.meaning('yes, *hold music*'), 'agreement')
        self.assertIsNone(words.meaning('*on hold*'))
        self.assertIsNone(words.meaning('*hold music*'))
        self.assertEqual(words.meaning('yes *stop*'), 'other')
        self.assertEqual(words.meaning('yes, *stop now*'), 'other')
        self.assertEqual(words.meaning('*do not* stop'), 'other')
        self.assertNotEqual(words.meaning('yes, *beep**stop*'), 'agreement')

    def test_stop_survives_repeat_removal(self):
        for text in ('yes, yes, *stop*', 'yes, yes, *hold* *on*'):
            self.assertEqual(words.meaning(words._unlooped(text, .1)), 'stop')
        self.assertEqual(words._unlooped('yes, yes, *laughs*', .1), 'yes')

    def test_parts_keep_only_their_words(self):
        yes = dict(word='yes', start=0, end=.2)
        hold = dict(word='hold', start=2, end=2.3)
        on = dict(word='on', start=2.4, end=2.5)
        line = dict(words=[on, yes, hold])
        parts = words._split_at_pauses(line, .7)
        self.assertEqual([(p['text'], p['words']) for p in parts],
                         [('yes', [yes]), ('hold on', [hold, on])])
        self.assertEqual(line['words'], [on, yes, hold])
        long_yes = dict(word='yes', start=0, end=2)
        part, _ = words._split_at_pauses(dict(words=[long_yes, dict(word='yes', start=.3, end=.4),
                                                     dict(word='stop', start=3, end=3.3)]), .7)
        self.assertEqual((part['text'], part['end']), ('yes yes', 2))
        untimed = dict(words=[yes, dict(word='later')])
        self.assertIs(words._split_at_pauses(untimed, .7)[0], untimed)

from unittest.mock import patch

from ._monitor_disk import Disk, trends


class Reuse(Disk):
    def test_reuse(self):
        self.cycle('a')
        self.rule['when']['value'] = 75
        self.cycle('b')
        self.assertEqual([p['call_id'] for p in self.sent], ['a', 'b'])
        self.assertEqual(self.state()['rules']['r|']['history'], [True])

    def test_window_and_idle(self):
        self.cycle('a')
        self.rule['window']['min_hits'] = 2
        self.cycle()
        self.assertNotIn('r|', self.state()['rules'])
        self.cycle('b')
        self.assertEqual(self.state()['rules']['r|']['history'], [True])
        self.assertEqual(len(self.sent), 1)

    def test_old_page_cannot_open_new_rule(self):
        with patch.object(self.dest, 'post', return_value=False):
            self.cycle('a')
        self.rule['when']['op'] = '<'
        self.cycle()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state()['alert_retries'], [])
        self.assertEqual(trends.read_alert_log(self.root)[-1]['reason'], 'disabled')

    def test_policy_only(self):
        self.cycle('a')
        self.rule.update(channels=['pagerduty'], agents=['other'], cooldown_min=30, resolve=False)
        self.cycle('b')
        self.rule.pop('agents')
        self.cycle('c')
        rs = self.state()['rules']['r|']
        self.assertTrue(rs['open'])
        self.assertEqual(rs['history'], [True, True])
        self.assertEqual(len(self.sent), 1)

    def test_an_open_incident_of_the_old_condition_is_closed(self):
        self.rule['channels'] = ['pagerduty']
        self.cycle('a')
        self.rule['when']['value'] = 101
        self.now += 60
        self.cycle()
        self.assertEqual([p['event_action'] for p in self.sent], ['trigger', 'resolve'])
        self.assertEqual(self.state()['rules'], {})
        self.cycle()
        self.assertEqual(len(self.sent), 2)

    def test_a_hit_of_the_new_condition_alerts_inside_the_old_pause(self):
        self.rule['channels'] = ['pagerduty']
        self.cycle('a')
        self.rule['when']['value'] = 75
        self.cycle('b')
        self.cycle()
        self.assertEqual([p['event_action'] for p in self.sent], ['trigger', 'resolve', 'trigger'])
        self.assertTrue(self.state()['rules']['r|']['open'])

    def test_a_clock_set_back_does_not_stretch_the_pause(self):
        self.rule['window'] = None
        self.cycle('a')
        self.now -= 90000
        self.cycle('b')
        self.assertEqual(len(self.sent), 1)            # one pause from now at most
        self.now += self.rule['cooldown_min'] * 60
        self.cycle('c')
        self.assertEqual([p['call_id'] for p in self.sent], ['a', 'c'])

    def test_a_close_that_failed_is_sent_once_later(self):
        self.rule['channels'] = ['pagerduty']
        self.cycle('a')
        self.rule['when']['value'] = 101
        with patch.object(self.dest, 'post', return_value=False):
            self.cycle()
        self.cycle()                                   # no new call brings the rule's row back
        self.cycle('b')
        self.assertEqual([p['event_action'] for p in self.sent], ['trigger', 'resolve'])
        self.assertEqual(self.state()['alert_retries'], [])

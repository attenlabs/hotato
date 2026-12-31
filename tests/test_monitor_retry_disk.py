import json
from unittest.mock import patch

from ._monitor_disk import Disk, mon, trends


class Retry(Disk):
    def test_restart_idle(self):
        self.rule['window'] = dict(calls=10, min_calls=1, min_rate=0.5)
        attempts = []

        def post(url, body, **kw):
            attempts.append(body)
            if len(attempts) == 2:
                raise TimeoutError('SECRET')
            return len(attempts) > 2  # post_notification returns False on HTTP 500

        self.dest.post = post
        self.cycle('A')
        self.assertEqual(len(attempts), 1)
        self.assertNotRegex(json.dumps(self.state()), 'SECRET|private words|KEY')
        self.now += 60
        self.cycle()
        self.now += 60
        self.rule['cooldown_min'] = 99  # change policy, not the condition
        self.cycle()
        self.cycle()
        self.assertEqual(attempts, [attempts[0]] * 3)
        self.assertEqual(attempts[2]['started_at'], mon._now_iso(90))
        self.assertIn('now 1 of 1', attempts[2]['text'])
        self.assertTrue(self.state()['rules']['r|']['open'])

    def test_partial(self):
        self.rule['channels'].append('pagerduty')
        def post(url, body, **kw):
            self.sent.append(body)
            return len(self.sent) != 2
        self.dest.post = post
        self.cycle('A')
        self.assertNotIn('KEY', json.dumps(self.state()))
        self.cycle()
        self.cycle()
        self.assertEqual([p.get('event_action') for p in self.sent], [None, 'trigger', 'trigger'])

    def test_bounds(self):
        self.dest.post = lambda *a, **kw: False
        self.rule['channels'].append('pagerduty')
        with patch.object(mon, 'MAX_ALERT_RETRIES', 1, create=True):
            self.cycle('A')
            self.now += 86401
            self.cycle()
        self.assertEqual([r['reason'] for r in trends.read_alert_log(self.root)
                          if r['state'] == 'GAVE_UP'], ['capacity', 'expired'])

    def test_fresh_hit_still_wins(self):
        with patch.object(self.dest, 'post', return_value=False):
            self.cycle('A')
        self.cycle('B')
        self.cycle()
        self.assertEqual([p['call_id'] for p in self.sent], ['B'])

    def test_resolve_after_clean_call(self):
        self.rule['window'] = None
        self.rule['channels'] = ['pagerduty']
        self.cycle('A')
        self.now += 1000
        with patch.object(mon, 'call_score', return_value=0), patch.object(
                self.dest, 'post', return_value=False):
            self.cycle('B')
        self.cycle()
        self.cycle()
        self.assertEqual([p['event_action'] for p in self.sent], ['trigger', 'resolve'])

    def test_partial_does_not_reopen_after_resolve(self):
        self.rule['window'] = None
        self.rule['channels'].append('pagerduty')
        with patch.object(self.dest, 'post', side_effect=[False, True]):
            self.cycle('A')
        self.now += 1000
        with patch.object(mon, 'call_score', return_value=0):
            self.cycle('B')
        self.assertEqual([p.get('event_action') for p in self.sent], ['resolve', None])

    def test_retry_is_acknowledged_before_logging(self):
        with patch.object(self.dest, 'post', return_value=False):
            self.cycle('A')
        with patch.object(mon.Store, 'append_alert', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.cycle()
        self.cycle()
        self.assertEqual([p['call_id'] for p in self.sent], ['A'])

    def test_a_cycle_that_breaks_off_still_retries(self):
        self.rule['window'] = dict(calls=10, min_calls=1, min_rate=0.5)
        with patch.object(self.dest, 'post', return_value=False):
            self.cycle('A')
        # B breaks the cycle after its hit went into the windows held in memory
        with patch.object(mon.Monitor, '_log_transition', side_effect=RuntimeError), \
                patch.object(mon.Monitor, '_dispatch', return_value=False), \
                self.assertRaises(RuntimeError):
            self.cycle('A', 'B')
        self.assertEqual([p['call_id'] for p in self.sent], ['A'])
        self.assertEqual(self.state()['alert_retries'], [])
        self.now += 10 * 60 * 60
        self.cycle('A', 'B')
        self.assertEqual([p['call_id'] for p in self.sent], ['A', 'B'])
        self.assertIn('now 2 of 2', self.sent[1]['text'])   # B counts once

    def test_a_waiting_alert_expires_in_broken_cycles(self):
        with patch.object(self.dest, 'post', return_value=False):
            self.cycle('A')
        self.now += 86401
        with patch.object(mon.Monitor, '_handle', side_effect=RuntimeError), \
                self.assertRaises(RuntimeError):
            self.cycle('B')
        self.assertEqual(self.sent, [])
        self.assertEqual([r['reason'] for r in trends.read_alert_log(self.root)
                          if r['state'] == 'GAVE_UP'], ['expired'])
        self.assertIn('GAVE_UP  r (all agents) call A: webhook, expired',
                      trends.render_alerts_text(trends.build_monitor_alerts(self.root)))

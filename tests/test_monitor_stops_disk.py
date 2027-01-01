"""Crash matrix for the four disk patches together. Run with unittest to see rows."""
from pathlib import Path
from unittest.mock import patch

from ._monitor_disk import Disk, mon, pkg, trends


class Stop(BaseException):
    pass


class Stops(Disk):
    def test_writes(self):
        self.rule.update(cooldown_min=0, window=dict(calls=10, min_calls=1),
                         when=dict(metric='duration_s', stat='mean', op='>', value=0))
        root = self.root
        normal = self.attack(root / 'normal', None)
        for n in range(1, len(normal) + 1):
            with self.subTest(n=n):
                self.assertEqual(self.attack(root / str(n), n), normal[:n])

    def counted(self):
        if not (self.root / 'state.json').exists():
            return '-'
        values = self.state()['rules']['r|']['values']
        return ''.join({1: 'A', 2: 'B'}[x] for x in values)

    def attack(self, root, n):
        self.root = root
        boundaries, sent, posts = [], [], []
        replace, append = mon.os.replace, mon.Store.append_alert
        score = pkg.autopsy.run_autopsy

        def scored(cid, **kw):
            result, html = score(cid, **kw)
            result['duration_sec'] = {'A': 1, 'B': 2}[cid]
            return result, html

        def step(name):
            if restarting:
                return
            boundaries.append(name)
            if len(boundaries) == n:
                raise Stop

        def publish(tmp, path):
            step('tmp ' + Path(path).name)  # file closed, not yet published
            replace(tmp, path)
            step('replace ' + Path(path).name)

        def logged(store, row):
            append(store, row)
            step(row['state'] + ' ' + row['call_id'])

        def post(url, body, **kw):
            cid = body['call_id']
            ok = cid == 'A' or cid in posts
            posts.append(cid)
            if ok:
                sent.append(cid)
            step('POST ' + cid + (' ok' if ok else ' 500'))
            return ok

        self.dest.post = post
        restarting = False
        with patch.object(pkg.autopsy, 'run_autopsy', scored):
            try:
                with patch.object(mon.os, 'replace', publish), patch.object(
                        mon.Store, 'append_alert', logged):
                    self.cycle('A', 'B')
                    self.cycle()
            except Stop:
                pass
            else:
                self.assertIsNone(n)
            counted, accepted = self.counted(), ''.join(sent) or '-'
            restarting = True
            # New Store and Monitor, same receiver and overlapping listing.
            self.cycle('A', 'B')
            self.cycle()
        twice = ''.join(c for c in 'AB' if sent.count(c) > 1) or '-'
        print(n, boundaries[-1], counted, accepted, self.counted(), ''.join(sent), twice, sep=' | ')
        if twice == 'A':
            self.assertEqual((counted, accepted), ('-', 'A'))  # precommit only
        elif twice == 'B':
            self.assertEqual((counted, accepted), ('AB', 'AB'))
            self.assertIn(boundaries[-1], ('POST B ok', 'tmp state.json'))
        else:
            self.assertEqual(twice, '-')
        self.assertEqual(self.counted(), 'AB')
        self.assertEqual(set(sent), {'A', 'B'})
        self.assertFalse(self.state()['alert_retries'])
        self.assertTrue(trends.read_alert_log(self.root))
        self.assertTrue(all(mon.Store(root).has_event(c) for c in 'AB'))
        return boundaries

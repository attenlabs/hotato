"""Random months of the monitor against a plain model that keeps every call.

Late calls, stops between two writes, a channel that fails and a changed rule. A message
may go out twice only when the stop fell between the send and the save after it."""
import json
import os
import random
from pathlib import Path
from unittest.mock import patch

from ._monitor_disk import Disk, mon, pkg


class Model:
    def __init__(self):
        self.done = []
        self.sent = []
        self.condition = None

    def cycle(self, calls, condition, pause, t, up):
        if condition != self.condition:
            self.condition = condition
            self.hits = []
            self.open = False
            self.pending = None
        threshold, minimum = condition
        for _, cid, duration in sorted(calls):
            if cid in self.done:
                continue
            self.done.append(cid)
            hit = duration > threshold
            self.hits.append(hit)
            if hit:
                self.last_hit = t
            self.active = sum(self.hits[-4:]) >= minimum
            if self.active and hit and (not self.open or t - self.page >= pause):
                self.pending = (cid, t)
            self.close(t, pause)
        if self.pending:
            cid, queued = self.pending
            if t - queued >= 86400:
                self.pending = None
            elif up:
                self.sent.append(cid)
                self.open, self.page, self.pending = True, t, None
        self.close(t, pause)

    def close(self, t, pause):
        if self.open and not self.active and t - self.last_hit >= pause:
            self.open = False


SERIES = int(os.environ.get('MONITOR_SERIES', '40'))


class Stop(BaseException):
    pass


class Series(Disk):
    def test_series(self):
        differences = []
        self.stops = self.failed = self.repeated = 0
        for seed in range(SERIES):
            self.series(seed, differences)
        self.assertEqual(differences, [])

    def series(self, seed, differences):
        rng = random.Random(seed)
        root = self.root / str(seed)
        path = self.root / 'rules.json'
        oracle = Model()
        calls, sent = [], []
        t, wall = 0, 2000000
        threshold = 5
        score, replace = pkg.autopsy.run_autopsy, mon.os.replace

        def result(cid, **kw):
            r, html = score(cid, **kw)
            r['duration_sec'] = next(d for _, c, d in calls if c == cid)
            return r, html

        def post(url, body, **kw):
            if up:
                sent.append(body['call_id'])
            else:
                self.failed += 1
            return up

        def listing(*args, since, limit):
            return [dict(id=c, created=w) for w, c, _ in sorted(calls, reverse=True)
                    if w >= since][:limit]

        def tick():
            m = mon.Monitor('vapi', mon.Store(root), mon.load_rules(str(path)), self.dest,
                            lister=listing, fetcher=lambda s, c, *a, **kw: c)
            m.clock = lambda: wall
            m.run_cycle()

        def crash(tmp, dest):
            nonlocal interrupted
            if not interrupted and Path(dest).name == boundary:
                self.stops += 1
                interrupted = True
                raise Stop
            replace(tmp, dest)

        self.dest.post = post
        with patch.object(pkg.autopsy, 'run_autopsy', result):
            for i in range(12):
                t += rng.choice([10, 100, 900, 1800, 86500])
                wall = 2000000 + t
                if i == 6 or rng.random() < .1:
                    threshold = 12 - threshold
                pause = rng.choice([300, 900])
                minimum = seed % 2 + 1
                path.write_text(json.dumps([dict(id='r', channels=['webhook'], cooldown_min=pause/60,
                    when=dict(metric='duration_s', op='>', value=threshold),
                    window=dict(calls=4, min_hits=minimum))]))
                up = i != 2 and rng.random() < .7
                cid = str(i)
                if i < 3 or rng.random() < .8:
                    when = 10000 + 60*i
                    if i == 1 or (i > 1 and rng.random() < .4):
                        when -= rng.randint(100, 700)
                    calls.append((when, cid, rng.randint(1, 12)))
                before, expected_before = len(sent), len(oracle.sent)
                oracle.cycle(calls, (threshold, minimum), pause, t, up)
                interrupted = False
                boundary = rng.choice(['state.json', cid+'.json', 'autopsy-'+cid+'.html'])
                if i == 1 or rng.random() < .3:
                    try:
                        with patch.object(mon.os, 'replace', crash):
                            tick()
                    except Stop:
                        tick()
                else:
                    tick()
                st = json.loads((root/'state.json').read_text())
                rs = st['rules'].get('r|', {})
                actual = (sorted(p.stem for p in (root/'events').glob('*.json')),
                          rs.get('history', []), rs.get('open', False),
                          [j['event']['call_id'] for j in st.get('alert_retries', [])])
                expected = (sorted(oracle.done), oracle.hits[-4:], oracle.open,
                            [oracle.pending[0]] if oracle.pending else [])
                if actual != expected:
                    differences.append((seed, i, actual, expected))
                got, wanted = sent[before:], oracle.sent[expected_before:]
                if got != wanted:
                    if interrupted and boundary == 'state.json' and wanted and got == wanted * 2:
                        self.repeated += 1
                    else:
                        differences.append((seed, i, got, wanted))

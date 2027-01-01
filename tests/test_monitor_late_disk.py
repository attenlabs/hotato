import json
import os
from pathlib import Path
from unittest.mock import patch

from hotato import monitor_sessions as sessions

from ._monitor_disk import Disk, mon, pkg


class Late(Disk):
    def test_platform(self):
        items, fetched, requests = [], [], []

        def listing(*args, since, limit):
            requests.append((since, limit))
            return [dict(id=str(t), created=t) for t in sorted(items, reverse=True)
                    if t >= since][:limit]

        def tick():
            store = mon.StackStore(mon.Store(self.root), 'vapi')
            return mon.Monitor('vapi', store, [], self.dest, lister=listing, limit=5,
                               fetcher=lambda s, c, *a, **kw: fetched.append(c) or c,
                               clock=lambda: self.now).run_cycle()

        items.extend([5000, 4999.1])
        with patch.object(mon, 'history_start', return_value=4999.5):
            tick()
        items.append(4999.75)
        self.assertEqual(tick()['events'], ['4999.75'])
        items.append(10000)
        tick()
        items.extend([6400, 6399])
        tick()
        tick()
        self.assertEqual(fetched, ['5000', '4999.75', '10000', '6400'])
        self.assertEqual(requests[1:], [(4999.5, 5)] * 2 + [(6400, 5)] * 2)
        self.assertEqual(self.state()['stacks']['vapi']['cursor'], 10000)

    def test_skip_folder_with_one_slot(self):
        folder = self.root / 'sessions'
        folder.mkdir()
        _, _, listing, fetch = mon._stack_plan('pipecat', sessions=str(folder), allow_mono=True,
                                               lister=None, fetcher=None)

        def add(name, t):
            sub = folder / name
            sub.mkdir()
            (sub / 'session.wav').write_bytes(b'wav')
            (sub / 'turn-taking.json').write_text(json.dumps(
                dict(kind='turn-taking-check', source='session.wav')))
            marker = sub / 'summary.txt'
            marker.touch()
            os.utime(marker, (t, t))

        def tick():
            m = mon.Monitor('pipecat', mon.Store(self.root), [], self.dest, lister=listing,
                            fetcher=fetch, limit=1, clock=lambda: self.now, backfill='skip')
            score = pkg.autopsy.run_autopsy
            with patch.object(pkg.autopsy, 'run_autopsy', lambda p, **kw: score(Path(p).stem)):
                return [cid.split('-')[0] for cid in m.run_cycle()['events']]

        add('old', self.now - 1)
        self.assertEqual(tick(), [])
        add('a', self.now + 100)
        self.assertEqual(tick(), ['a'])
        add('late', self.now + 50)
        add('b', self.now + 100)
        add('c', self.now + 200)
        self.assertEqual([tick(), tick(), tick(), tick()], [['late'], ['b'], ['c'], []])

    def test_legacy_skip(self):
        store = mon.Store(self.root)
        store.save_state(dict(cursor=100, history=dict(skipped=True, since=None)))
        seen = []

        def listing(*args, since, limit):
            seen.append(since)
            return [dict(id=str(t), created=t) for t in (99, 150) if t >= since]

        m = mon.Monitor('vapi', store, [], self.dest, lister=listing,
                        fetcher=lambda s, c, *a, **kw: c)
        self.assertEqual(m.run_cycle()['events'], ['150'])
        self.assertEqual(m.run_cycle()['events'], [])
        self.assertEqual(seen, [100, 100])

    def test_repeats_are_neither_counted_nor_warned_about(self):
        said = []

        def tick(*created):
            m = mon.Monitor('vapi', mon.Store(self.root), [], self.dest, limit=3,
                            lister=lambda *a, **kw: [dict(id=str(t), created=t) for t in created],
                            fetcher=lambda s, c, *a, **kw: c, clock=lambda: self.now)
            said.clear()
            with patch.object(mon, '_log', said.append):
                return m.run_cycle()['listed']

        tick(100, 200)
        self.assertEqual((tick(300, 200, 100), said), (1, []))
        self.assertEqual((tick(300, 200, 100), said), (0, []))
        self.assertEqual(tick(600, 500, 400), 3)       # the page no longer reaches 300
        self.assertEqual(len(said), 1)

    def test_a_platform_that_lists_the_oldest_first(self):
        calls, seen = [], []

        def listing(*args, since, limit):
            return [dict(id=str(t), created=t) for t in calls if t >= since][:limit]

        for t in range(5000, 5024, 3):
            calls.extend([t, t + 1, t + 2])
            seen += mon.Monitor('vapi', mon.Store(self.root), [], self.dest, lister=listing, limit=5,
                                fetcher=lambda s, c, *a, **kw: c, clock=lambda: self.now,
                                backfill='7000d').run_cycle()['events']
        self.assertGreater(len(seen), 15)              # it keeps up, one page at a time
        self.assertEqual(seen, sorted(set(seen)))

    def test_folder_sessions_without_a_name_are_reported_once(self):
        folder = self.root / 'sessions'
        folder.mkdir()
        source = mon._stack_plan('pipecat', sessions=str(folder), allow_mono=True,
                                 lister=None, fetcher=None)
        said, reads = [], []

        def add(name, t, label=None):
            sub = folder / name
            sub.mkdir()
            (sub / 'session.wav').write_bytes(name.encode())
            (sub / 'turn-taking.json').write_text(json.dumps(
                dict(kind='turn-taking-check', source='session.wav', label=label)))
            (sub / 'summary.txt').touch()
            os.utime(sub / 'summary.txt', (t, t))

        def tick():
            said.clear()
            m = mon.Monitor('pipecat', mon.Store(self.root), [], self.dest, lister=source[2],
                            fetcher=source[3], assistants=['bot'], clock=lambda: self.now)
            score = pkg.autopsy.run_autopsy
            with patch.object(pkg.autopsy, 'run_autopsy', lambda p, **kw: score(Path(p).stem)), \
                    patch.object(mon, '_log', said.append), \
                    patch.object(mon, 'history_start', return_value=0):
                m.run_cycle()
            return self.state()['cursor'], len(said)

        add('a', self.now - 100, 'bot')
        self.assertEqual(tick(), (self.now - 100, 0))
        for i in (1, 2, 3):
            add(f'x{i}', self.now - 50 + i)
        self.assertEqual(tick(), (self.now - 47, 1))
        opened = sessions._errors.open_regular
        with patch.object(sessions._errors, 'open_regular',
                          lambda p, mode, **kw: reads.append(mode) or opened(p, mode, **kw)):
            self.assertEqual(tick(), (self.now - 47, 0))
        self.assertNotIn('rb', reads)                  # an unchanged recording is read once

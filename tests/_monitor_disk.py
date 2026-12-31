"""Load the disk monitor in isolation, without the engine or the CLI."""
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

pkg = ModuleType('_disk_test')
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / 'src' / 'hotato')]
pkg.capture = SimpleNamespace(PLATFORM_MODULES=(), _safe_id=str, since_epoch=lambda s: 1,
                              MONO_STACKS=(), STACK_CHANNELS={}, PULL_STACKS=(),
                              _known_caller=lambda wav: None)
pkg.errors = SimpleNamespace(open_regular=open, sanitize_destinations_in_text=str)
pkg.incident_actions = SimpleNamespace(PIN_FLAGS=(), PINNABLE_KINDS=())
with patch.dict(sys.modules, {pkg.__name__: pkg,
                             '_disk_test.signal_check': SimpleNamespace(is_judged=lambda r: True)}):
    mon = importlib.import_module('_disk_test.monitor')
    trends = importlib.import_module('_disk_test.monitor_trends')
    pkg.autopsy = SimpleNamespace(
        run_autopsy=lambda cid, **kw: (dict(id=cid, incidents=[], duration_sec=10,
                                            transcript='private words'), 'html'),
        persist_envelope=lambda r, write: write(r['envelope_path'], r))


class Disk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100000
        self.rule = mon._validate_rule(dict(id='r', channels=['webhook'],
            when=dict(metric='score', op='>', value=50), window=dict(calls=10, min_hits=1)), 1, set())
        self.sent = []
        self.dest = mon.Destinations(webhook_url='https://example.org/SECRET',
                                     pagerduty_key='KEY', use_env=False)
        self.dest.post = lambda url, body, **kw: self.sent.append(body) is None
        self.modules = patch.dict(sys.modules, {pkg.__name__: pkg})
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def cycle(self, *calls, stack=None):
        store = mon.Store(self.root)
        if stack:
            store = mon.StackStore(store, stack)
        items = [dict(id=c, created=100+i, started=90+i, token='SECRET')
                 for i, c in enumerate(calls)]
        return mon.Monitor(stack or 'vapi', store, [self.rule], self.dest,
                           lister=lambda *a, **kw: items, fetcher=lambda s, cid, *a, **kw: cid,
                           clock=lambda: self.now).run_cycle()

    def state(self):
        return json.loads((self.root / 'state.json').read_text())

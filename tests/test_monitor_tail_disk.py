import json
from pathlib import Path

from ._monitor_disk import Disk, mon, trends


class Tail(Disk):
    def check_tail(self, fragment, expected):
        store = mon.Store(self.root)
        store.append_alert(dict(rule_id='old'))
        path = Path(store.alerts_path)
        with path.open('ab') as f:
            f.write(fragment)
        mon.Store(self.root).append_alert(dict(rule_id='new'))
        self.assertEqual([r['rule_id'] for r in trends.read_alert_log(self.root)], expected)
        self.assertEqual([json.loads(s)['rule_id'] for s in path.read_bytes().splitlines()], expected)

    def test_torn(self):
        self.check_tail(b'{"rule_id":"partial', ['old', 'new'])

    def test_utf8(self):
        self.check_tail(b'{"rule_id":"' + b'x' * 9000 + b'\xe2', ['old', 'new'])

    def test_missing_newline_only(self):
        self.check_tail(b'{"rule_id":"whole"}', ['old', 'whole', 'new'])

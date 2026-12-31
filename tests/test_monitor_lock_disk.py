import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from ._monitor_disk import Disk, mon


class Lock(Disk):
    def start(self, **options):
        return mon.run_monitor('vapi', store=str(self.root), dest=self.dest,
                               lister=lambda *a, **kw: [], fetcher=lambda *a: None,
                               use_default_rules=False, **options)

    def test_between_cycles(self):
        def while_sleeping(_):
            with self.assertRaisesRegex(ValueError, 'another monitor.*store'):
                self.start(once=True)
        with patch.object(mon.time, 'sleep', while_sleeping):
            self.assertEqual(self.start(max_cycles=2), 0)
        self.assertEqual(self.start(once=True), 0)

    def test_killed(self):
        # The child only holds the store; no second test runner or network.
        script = '''
import sys, time
from tests._monitor_disk import mon
def wait(*a, **kw):
    print('ready', flush=True)
    time.sleep(30)
mon.run_monitor('vapi', store=sys.argv[1], dest=mon.Destinations(use_env=False),
                lister=wait, fetcher=str, use_default_rules=False, once=True)
'''
        with subprocess.Popen([sys.executable, '-B', '-c', script, str(self.root)],
                              stdout=subprocess.PIPE, text=True,
                              cwd=Path(__file__).resolve().parents[1]) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
                with self.assertRaisesRegex(ValueError, 'another monitor.*store'):
                    self.start(once=True)
                with self.assertRaisesRegex(ValueError, 'another monitor.*store'):
                    self.cycle('A', stack='vapi')
            finally:
                child.kill()
        self.assertEqual(self.start(once=True), 0)

    @unittest.skipIf(sys.platform == 'win32', 'the lock there is msvcrt')
    def test_a_folder_without_locks_still_runs(self):
        with patch('fcntl.flock', side_effect=OSError(95, 'Operation not supported')):
            self.assertEqual(self.start(once=True), 0)

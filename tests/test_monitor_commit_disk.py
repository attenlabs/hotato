from unittest.mock import patch

from ._monitor_disk import Disk, mon


class Stop(BaseException):
    pass


class Commit(Disk):
    def interrupt(self, after, calls, stack=None):
        write = mon.Store.write_event

        def crash(store, event):
            if event['call_id'] != calls[-1]:
                return write(store, event)
            if after:
                write(store, event)
            raise Stop

        with patch.object(mon.Store, 'write_event', crash), self.assertRaises(Stop):
            self.cycle(*calls, stack=stack)

    def test_missing_hit(self):
        self.rule['window']['min_hits'] = 2
        self.interrupt(True, ['A'])
        self.cycle('B')  # the vendor doesn't list A again
        self.cycle('A', 'B')
        self.assertEqual([p['call_id'] for p in self.sent], ['B'])
        self.assertEqual(self.state()['rules']['r|']['history'], [True, True])
        self.assertEqual(self.state()['index'], dict(A='A', B='B'))

    def test_cooldown_and_stack_view(self):
        self.interrupt(True, ['A', 'B'], 'vapi')
        self.cycle(stack='retell')
        self.cycle('A', 'B', 'C', stack='vapi')
        self.assertEqual([p['call_id'] for p in self.sent], ['A'])
        self.assertEqual(self.state()['rules']['r|']['history'], [True] * 3)
        self.assertEqual(set(self.state()['stacks']), {'vapi', 'retell'})

    def test_before_event(self):
        self.interrupt(False, ['A'])
        self.cycle('A')
        self.cycle('A')
        self.assertEqual([p['call_id'] for p in self.sent], ['A'])
        self.assertTrue(mon.Store(self.root).has_event('A'))
        self.assertEqual(self.state()['rules']['r|']['history'], [True])

import os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tests'), os.path.dirname(HERE)]
import _util  # noqa: F401
import scheduler

CFG = {'wip': 2, 'wip_live': 2, 'p0_extra_slots': 1, 'live_grades': ['simple', 'dev', 'heavy']}


def card(pri):
    return {'id': 'x', 'priority': pri, 'grade': 'simple', 'contract': {'done_when': 'x', 'allowed_paths': ['a'], 'verify': 'true'}}


class LiveGateP0Slot(unittest.TestCase):
    def test_cap_shared(self):
        self.assertEqual(scheduler.slot_cap(CFG, 0), 3)
        self.assertEqual(scheduler.slot_cap(CFG, 1), 2)
        self.assertEqual(scheduler.slot_cap(CFG, 'P0', 'wip_live'), 3)
        self.assertEqual(scheduler.slot_cap(CFG, 'P1', 'wip_live'), 2)

    def test_p1_blocked_at_two(self):
        why = scheduler.live_gate(card('P1'), CFG, 2)
        self.assertTrue(why and why.startswith('live WIP full'), why)

    def test_p0_gets_extra_slot(self):
        why = scheduler.live_gate(card('P0'), CFG, 2)
        self.assertFalse(why and why.startswith('live WIP full'), why)
        why = scheduler.live_gate(card('P0'), CFG, 3)
        self.assertTrue(why and why.startswith('live WIP full'), why)


if __name__ == '__main__':
    unittest.main()

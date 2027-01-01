"""Test slots: at most cpu_slots test runs at a time; when the holder's process is gone, the slot is free (real flock, real processes)."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import cpu_queue
import quest_runner as qr

NOW = 1_800_000_000
CFG = {'cpu_slots': 1}


class CpuSlot(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(qr.state_dir(), ignore_errors=True)     # remove only card states and slot files, not files made by other tests
        self.clear_line()
        self.addCleanup(self.clear_line)                        # leave no claim for later tests (test_loops.take would see someone in front)
        self.wt = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.wt, True)
        self.procs = []
        real = subprocess.Popen

        def popen(args, **kw):                    # stand-in for the test process: sleeps and inherits the slot's fd
            p = real(['sleep', '30'], pass_fds=kw.get('pass_fds', ()), start_new_session=True)
            self.procs.append(p)
            return p
        p = mock.patch.object(qr, 'Popen', side_effect=popen)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: [x.kill() or x.wait() for x in self.procs if x.poll() is None])
        for qid in ('a1', 'b2'):                  # both cards have passed the scope check and wait to run their tests
            qr.save({'id': qid, 'step': 'test', 'round': 1, 'wt': 'wt-' + qid, 'wt_path': self.wt, 'pid': None, 'log': None,
                     'files': ['f.py'], 'history': [], 'started': NOW, 'step_started': NOW, 'cpu_wait': NOW})

    def step(self, qid, now=NOW):
        return qr.advance(qr.load(qid), {'id': qid, 'title': qid}, CFG, {}, now)

    def test_one_at_a_time_then_next_tick(self):
        a, b = self.step('a1'), self.step('b2')
        self.assertEqual(a['action'], 'advance')
        self.assertTrue(qr.load('a1')['pid'])
        self.assertNotIn('cpu_wait', qr.load('a1'))
        self.assertEqual((b['action'], b['reason']), ('wait', 'waiting for a CPU slot (1/1 in use)'))
        self.assertIsNone(qr.load('b2')['pid'])
        self.assertEqual(qr.load('b2')['cpu_wait'], NOW)
        self.assertEqual(qr.cpu_used(1), 1)
        self.procs[0].kill()                      # the first card's tests end (or crash): the process is gone and so is the lock
        self.procs[0].wait()
        self.assertEqual(qr.cpu_used(1), 0)
        b = self.step('b2', NOW + 30)
        self.assertEqual(b['action'], 'advance')
        self.assertTrue(qr.load('b2')['pid'])

    def test_waiting_merge_does_not_merge(self):
        holder = qr.cpu_take(1)
        self.addCleanup(os.close, holder)
        st = dict(qr.load('a1'), step='merge')
        st.pop('cpu_wait')
        with mock.patch.object(qr, '_verifying_other', return_value=None), mock.patch.object(qr, '_changed_names', return_value=[]), \
                mock.patch.object(qr, 'run') as run:
            a = qr.advance(st, {'id': 'a1'}, CFG, {}, NOW)
        self.assertEqual(a['action'], 'wait')
        self.assertIn('CPU slot', a['reason'])
        run.assert_not_called()                   # no slot, no merge (the check after the merge needs a slot first)
        self.assertEqual(qr.load('a1')['step'], 'merge')

    def clear_line(self):
        for sub in ('claims', 'queue'):
            shutil.rmtree(os.path.join(qr.test_select.slot_dir(), sub), ignore_errors=True)
        cpu_queue._TOUCHED.clear()

    def line(self, cards):
        """Slot busy; cards = [(id, step, priority)] start waiting 60 s apart, in order. Returns the free-slot holder."""
        bl = os.path.join(self.wt, 'tasks.json')
        with open(bl, 'w') as f:
            json.dump({'tasks': [{'id': q, 'priority': p} for q, _, p in cards]}, f)
        p = mock.patch.object(qr, 'BACKLOG', bl)
        p.start()
        self.addCleanup(p.stop)
        holder = qr.cpu_take(1, False)
        for i, (q, step, _) in enumerate(cards):
            qr.save({'id': q, 'step': step, 'round': 1, 'kind': 'change', 'history': []})
            self.assertEqual(self.try_slot(q, NOW + 60 * i)['action'], 'wait')
        return holder

    def try_slot(self, qid, now):
        st = qr.load(qid)
        return qr._with_cpu(st, CFG, now, lambda slot: {'action': 'took'})          # _with_cpu closes the slot after fn

    def test_merge_goes_before_older_test(self):
        os.close(self.line([('t1', 'test', 'P2'), ('m1', 'merge', 'P2')]))      # slot frees
        later = NOW + 120                 # next tick: claims refreshed a minute ago are live
        self.assertEqual(self.try_slot('t1', later)['reason'], 'waiting for a CPU slot (1/1 in use; 2nd in line)')
        self.assertEqual(self.try_slot('m1', later)['action'], 'took')
        self.assertIsNone(cpu_queue.position('m1', now=later))                    # took the slot: out of line
        self.assertEqual(self.try_slot('t1', later)['action'], 'took')

    def test_p0_test_before_p2_test(self):
        os.close(self.line([('lo', 'test', 'P2'), ('hi', 'test', 'P0')]))
        later = NOW + 120                 # next tick: claims refreshed a minute ago are live
        self.assertIn('2nd in line', self.try_slot('lo', later)['reason'])
        self.assertEqual(self.try_slot('hi', later)['action'], 'took')

    def test_leaving_step_drops_claim(self):
        self.addCleanup(os.close, self.line([('a', 'test', 'P2'), ('b', 'test', 'P2')]))
        self.assertEqual(cpu_queue.position('b', now=NOW + 60), 2)
        cpu_queue.settle('a')                     # this tick's wait keeps a's claim
        self.assertEqual(cpu_queue.position('b', now=NOW + 60), 2)
        cpu_queue.settle('a')                     # next tick a did not ask (left the step): dropped
        self.assertEqual(cpu_queue.position('b', now=NOW + 60), 1)
        self.assertEqual([n for n in qr.test_loops._ls() if n.endswith('-a')], [])   # its slot-queue marker too

    def test_limit(self):
        self.assertEqual(qr.cpu_limit({}, cores=2), 1)
        self.assertEqual(qr.cpu_limit({'cpu_slots': 'auto'}, cores=4), 3)
        self.assertEqual(qr.cpu_limit({'cpu_slots': 'auto'}, cores=1), 1)
        self.assertEqual(qr.cpu_limit({'cpu_slots': 2}, cores=8), 2)


if __name__ == '__main__':
    unittest.main()

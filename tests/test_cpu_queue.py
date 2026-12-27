"""Queue for test slots: order of claims (grade, P0, first come), starved claims rise, dead or stale claims do not count (real processes)."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import cpu_queue as cq

NOW = 1_800_000_000
CFG = {'cpu_starve_min': 30}


class CpuQueue(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.me = os.getpid()
        env = mock.patch.dict(os.environ)                     # the test itself may run in a sandbox: pretend to be on the host
        env.start(), self.addCleanup(env.stop), os.environ.pop('AVALON_SANDBOX', None)

    def put(self, key, rank, prio='P2', ago=0, pid=None):
        cq.claim(self.d, key, rank, prio, pid or self.me, now=NOW - ago)
        if ago:                                         # `since` is `ago` seconds old, but the claim was just refreshed
            cq.claim(self.d, key, rank, prio, pid or self.me, now=NOW)

    def order(self):
        return [c['key'] for c in cq.live_claims(self.d, NOW, CFG)]

    def test_rank_order(self):
        self.put('build', 'build')
        self.put('test', 3)
        self.put('final', 'final')
        self.put('merge', 'merge')
        self.put('post', 'post')
        self.assertEqual(self.order(), ['post', 'merge', 'final', 'test', 'build'])
        self.assertTrue(cq.may_take('post', self.d, NOW, CFG))
        self.assertFalse(cq.may_take('merge', self.d, NOW, CFG))
        self.assertEqual(cq.position('build', self.d, NOW, CFG), 5)

    def test_p0_first_within_rank(self):
        self.put('a', 3, 'P2', ago=60)
        self.put('b', 3, 'P0')
        self.put('c', 1, 'P3')
        self.assertEqual(self.order(), ['c', 'b', 'a'])

    def test_oldest_first(self):
        self.put('new', 3, ago=10)
        self.put('old', 3, ago=120)
        self.assertEqual(self.order(), ['old', 'new'])

    def test_starved_claim_counts_as_top_rank(self):
        self.put('merge', 1, 'P0')
        self.put('starved', 4, 'P3', ago=31 * 60)
        self.assertEqual(self.order(), ['starved', 'merge'])
        self.assertEqual([c['key'] for c in cq.live_claims(self.d, NOW, {'cpu_starve_min': 60})], ['merge', 'starved'])

    def test_refresh_keeps_since_and_file_fields(self):
        self.put('k', 'test', 'P1', ago=100)
        with open(os.path.join(self.d, 'claims', 'k.json')) as f:
            c = json.load(f)
        self.assertEqual((c['step'], c['rank'], c['priority'], c['since'], c['pid'], c['refreshed']),
                         ('test', 3, 'P1', NOW - 100, self.me, NOW))
        self.assertEqual([n for n in os.listdir(os.path.join(self.d, 'claims'))], ['k.json'])   # no temporary file left behind

    def test_dead_pid_and_stale_ignored(self):
        p = subprocess.Popen(['true'])
        p.wait()
        self.put('dead', 0, 'P0', pid=p.pid)
        cq.claim(self.d, 'stale', 0, 'P0', self.me, now=NOW - cq.STALE_S - 1)
        self.put('alive', 4)
        self.assertEqual(self.order(), ['alive'])
        self.assertTrue(cq.may_take('alive', self.d, NOW, CFG))

    def test_other_pid_namespace_trusts_refresh_only(self):
        # a host verify (PID 4) and a sandboxed build (PID 2) are both fresh; the sandbox cannot see host pids, but the build must not jump the queue
        self.put('verify', 'verify', 'P0', pid=_util.NO_PID + 4)
        self.put('build', 'build', pid=_util.NO_PID + 2)
        for env in ({'AVALON_SANDBOX': 'claude-work'}, {}):        # seen from the sandbox; seen from the host with a claim of another pid namespace
            with mock.patch.dict(os.environ, env), mock.patch.object(cq, '_pidns', lambda: 'pid:[1]'):
                self.assertEqual(self.order(), ['verify', 'build'])
                self.assertFalse(cq.may_take('build', self.d, NOW, CFG))
        cq.claim(self.d, 'old', 0, 'P0', 4, now=NOW - cq.STALE_S - 1)    # claims from another namespace still go by their refresh time
        self.assertNotIn('old', self.order())

    def test_end_to_end_busy_slot(self):
        # the scheduler's merge claim goes before a build's run.sh; a starved build goes to the top; a dead process's claim does not count
        dead = subprocess.Popen(['true'])
        dead.wait()
        self.put('ghost', 'verify', 'P0', pid=dead.pid)
        self.put('sched-merge', 'merge', 'P2')
        self.put('run-sh', 'build', 'P0')
        self.assertEqual(self.order(), ['sched-merge', 'run-sh'])
        self.assertTrue(cq.may_take('sched-merge', self.d, NOW, CFG))
        self.assertFalse(cq.may_take('run-sh', self.d, NOW, CFG))
        cq.drop('run-sh', self.d)
        self.put('run-sh', 'build', 'P0', ago=(CFG['cpu_starve_min'] + 1) * 60)
        self.assertEqual(self.order(), ['run-sh', 'sched-merge'])
        self.assertTrue(cq.may_take('run-sh', self.d, NOW, CFG))

    def test_drop_and_no_claim(self):
        self.put('a', 3)
        self.assertFalse(cq.may_take('x', self.d, NOW, CFG))
        self.assertIsNone(cq.position('x', self.d, NOW, CFG))
        cq.drop('a', self.d)
        cq.drop('a', self.d)
        self.assertTrue(cq.may_take('x', self.d, NOW, CFG))


if __name__ == '__main__':
    unittest.main()

"""Measuring: failed collector, overlapping run, gaps, heartbeats of 35 days. All times go back from a fixed now."""
import _util  # noqa: F401
import fcntl, json, os, tempfile, textwrap, unittest
from datetime import datetime, timedelta, timezone

import measure

NOW = datetime.fromtimestamp(0, timezone.utc) + timedelta(days=400)


def iso(t):
    return t.isoformat(timespec='seconds')


class MeasureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='measure-')
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, 'state')
        self.folder = os.path.join(self.tmp.name, 'cols')
        os.makedirs(self.folder)

    def col(self, name, body):
        with open(os.path.join(self.folder, name), 'w', encoding='utf-8') as f:
            f.write(textwrap.dedent(body).lstrip('\n'))

    def go(self, now=NOW, clock=None, budget_s=60):
        return measure.run(now, state_dir=self.state, folder=self.folder, clock=clock or (lambda: 0), budget_s=budget_s)

    def beats(self):
        path = os.path.join(self.state, 'measure', measure.HEARTBEAT)
        if not os.path.exists(path):
            return []
        with open(path, encoding='utf-8') as f:
            return [json.loads(line) for line in f]

    def gaps(self, name, since, now):
        return measure.gaps(name, since, now=now, state_dir=self.state, folder=self.folder)

    def test_shipped_package_has_no_collector(self):
        src = open(measure.__file__, encoding='utf-8').read()
        for word in ('urllib', 'socket', 'requests', 'http.client', 'subprocess'):
            self.assertNotIn(word, src)
        self.assertEqual(measure.discover(), [])
        self.assertEqual(measure.run(NOW, state_dir=self.state, clock=lambda: 0), [])
        self.assertEqual(self.beats(), [])

    def test_failing_collector_is_recorded_and_others_run(self):
        self.col('a.py', '''
            name = "a"
            every = 600
            def collect(now):
                raise RuntimeError("nope")
        ''')
        self.col('b.py', '''
            name = "b"
            every = 600
            def collect(now):
                return ["one", "two"]
        ''')
        self.col('note.py', 'x = 1\n')
        self.col('z_bad.py', 'raise RuntimeError("load")\n')
        rows = self.go()
        self.assertEqual([(r['collector'], r['ok'], r['rows'], r['error_class'], r['seconds']) for r in rows],
                         [('a', False, 0, 'RuntimeError', 0), ('b', True, 2, None, 0), ('z_bad', False, 0, 'RuntimeError', 0)])
        self.assertEqual([r['ts'] for r in rows], [iso(NOW)] * 3)
        self.assertEqual(self.beats(), rows)

    def test_second_run_leaves_while_one_is_active(self):
        mark = os.path.join(self.tmp.name, 'ran')
        self.col('a.py', f'''
            name = "a"
            every = 60
            def collect(now):
                open({mark!r}, "w").write("x")
                return 1
        ''')
        os.makedirs(os.path.join(self.state, 'measure'))
        fd = os.open(os.path.join(self.state, 'measure', '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertEqual(self.go(), [])
            self.assertFalse(os.path.exists(mark))
            self.assertEqual(self.beats(), [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(self.go()[0]['ok'], True)
        self.assertTrue(os.path.exists(mark))

    def test_budget_stops_starting_collectors(self):
        body = 'name = "%s"\nevery = 60\ndef collect(now):\n    return 1\n'
        self.col('a.py', body % 'a')
        self.col('b.py', body % 'b')
        vals = iter([0, 0, 61, 61])
        rows = self.go(clock=lambda: next(vals))
        self.assertEqual([r['collector'] for r in rows], ['a'])
        self.assertEqual(rows[0]['seconds'], 61)

    def test_gaps_ignore_failures_and_exact_triple(self):
        flag = os.path.join(self.tmp.name, 'fail')
        open(flag, 'w').write('0')
        self.col('g.py', f'''
            name = "g"
            every = 600
            def collect(now):
                if open({flag!r}).read().strip() == "1":
                    raise RuntimeError("nope")
                return 1
        ''')
        start = NOW - timedelta(hours=1)
        self.assertEqual(self.gaps('g', start, NOW), [{'start': iso(start), 'end': iso(NOW)}])
        self.assertEqual(self.gaps('missing', start, NOW), [])
        self.go(NOW)
        self.go(NOW + timedelta(minutes=30))
        self.assertEqual(self.gaps('g', NOW, NOW + timedelta(minutes=30)), [])
        open(flag, 'w').write('1')
        self.go(NOW + timedelta(minutes=40))
        open(flag, 'w').write('0')
        far = NOW + timedelta(minutes=60, seconds=1)
        self.go(far)
        later = far + timedelta(minutes=30, seconds=1)
        self.assertEqual(self.gaps('g', NOW, later), [
            {'start': iso(NOW + timedelta(minutes=30)), 'end': iso(far)},
            {'start': iso(far), 'end': iso(later)}])

    def test_heartbeat_keeps_35_days(self):
        self.col('g.py', 'name = "g"\nevery = 60\ndef collect(now):\n    return 1\n')
        self.go(NOW - timedelta(days=35, seconds=1))
        self.go(NOW - timedelta(days=35))
        self.go(NOW)
        self.assertEqual([r['ts'] for r in self.beats()], [iso(NOW - timedelta(days=35)), iso(NOW)])


if __name__ == '__main__':
    unittest.main()

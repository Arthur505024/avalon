import _util  # noqa: F401
import contextlib, fcntl, grp, json, os, select, signal, stat, subprocess, sys, tempfile, unittest
from pathlib import Path

NODE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'orchestration', 'node.py')
NODE_S = 180
NOW = 1_000_000_000
TIME_HOOK = f'import time; time.time = lambda: {NOW}\n'
PARENT = 'import subprocess, sys; c = subprocess.Popen(sys.argv[1:]); print(c.pid, flush=True); c.wait()'


def gone(pid):
    """The process is gone, or only a zombie is left."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] == 'Z'
    except OSError:
        return True


def wait_gone(pids, timeout=10):
    """Wait until the kernel reports the exits; returns the PIDs still alive after the timeout."""
    left = []
    for pid in pids:
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            if not poller.poll(timeout * 1000):
                left.append(pid)
        finally:
            os.close(fd)
    return left


def wait_until(ready, limit=200):
    """Go on only when the state is there; check at most `limit` times."""
    import time
    for _ in range(limit):
        if ready():
            return True
        time.sleep(0.05)
    return False


def reap(state):
    """Kill every process whose environment has this temporary AVALON_STATE (node.py run and the dispatch and git it started); returns the pids."""
    mark, hit = f'AVALON_STATE={state}'.encode(), []
    for name in os.listdir('/proc'):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            with open(f'/proc/{name}/environ', 'rb') as f:
                if mark in f.read().split(b'\0'):
                    os.kill(int(name), signal.SIGKILL)
                    hit.append(int(name))
        except OSError:
            pass
    return hit


def stop_child(proc):
    with contextlib.suppress(ProcessLookupError):
        if proc.poll() is None:
            proc.kill()
    proc.wait(timeout=NODE_S)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()


def read_pid(pipe):
    if not select.select([pipe], [], [], NODE_S)[0]:
        raise AssertionError('child did not report its pid')
    return int(pipe.readline())


class NodeSkeleton(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.q, self.state, self.cfg = f'{t}/q', f'{t}/state', f'{t}/node.json'
        hook = Path(t) / 'hook' / 'sitecustomize.py'
        hook.parent.mkdir()
        hook.write_text(TIME_HOOK)
        self.env = {**os.environ, 'HOME': t, 'AVALON_QUEUE': self.q, 'AVALON_STATE': self.state,
                    'AVALON_NODE_CONFIG': self.cfg, 'PYTHONPATH': str(hook.parent)}
        self.addCleanup(self.reap_nodes)
        self.write({'env': 'e1', 'repo': '/tmp/r', 'test': 'true'})

    def reap_nodes(self):
        self.assertEqual(wait_gone(reap(self.state), timeout=2), [])

    def write(self, d):
        with open(self.cfg, 'w') as f:
            json.dump(d, f)

    def run_node(self):
        proc = self.start_node()
        stdout, stderr = proc.communicate(timeout=NODE_S)
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)

    def start_node(self, wrap=False):
        cmd = [sys.executable, getattr(self, 'node', NODE), 'run']
        if wrap:
            cmd = [sys.executable, '-c', PARENT, *cmd]
        proc = subprocess.Popen(cmd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(stop_child, proc)
        return proc

    def test_missing_field(self):
        self.write({'env': 'e1', 'test': 'true'})
        r = self.run_node()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('repo', r.stderr)
        self.assertFalse(os.path.exists(self.q) or os.path.exists(self.state))

    def test_missing_file(self):
        os.remove(self.cfg)
        r = self.run_node()
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(self.q))

    def test_first_run_creates_inbox_and_idle(self):
        r = self.run_node()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'idle'))
        inbox = f'{self.q}/e1/in'
        try:
            grp.getgrnam('agents')
            ok = (0o3730, 0o1730)             # falls back to 1730 when the group exists but cannot be set
        except KeyError:
            ok = (0o1730,)
        self.assertIn(stat.S_IMODE(os.stat(inbox).st_mode), ok)
        self.assertTrue(os.path.isdir(f'{self.q}/e1/rejected'))

    def test_lock_busy(self):
        os.makedirs(self.state)
        with open(f'{self.state}/node.lock', 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.run_node()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'busy'))
        self.assertEqual(self.run_node().stdout.strip(), 'idle')


class NodeClaim(NodeSkeleton):
    def card(self, name='c1.1.json', **ch):
        d = {'id': 'c1', 'seq': 1, 'title': 't', 'contract': {'done_when': 'x', 'allowed_paths': ['a']}, 'agent': 'a',
             'lease_until': node_iso(NOW + 3600),
             'engine': 'v1'}
        d.update(ch)
        inbox = f'{self.q}/e1/in'
        os.makedirs(inbox, exist_ok=True)
        os.makedirs(f'{self.q}/engine/v1', exist_ok=True)
        self.env['AVALON_ENGINE'] = f'{self.q}/engine'
        p = f'{inbox}/{name}'
        with open(p, 'w') as f:
            json.dump(d, f)
        return p

    def reports(self):
        import environments
        os.environ['AVALON_QUEUE'] = self.q
        try:
            return environments.read_reports({'c1': 1})
        finally:
            os.environ.pop('AVALON_QUEUE')

    def test_oldest_accepted_and_kept(self):
        a = self.card('c1.1.json')
        b = self.card('c2.1.json', id='c2')
        os.utime(b, (1, 1))
        os.utime(a, (5, 5))
        self.card('.tmp-x.json')
        r = self.run_node()
        self.assertEqual(r.stdout.split('\n')[0], 'accepted')
        self.assertIn('引擎版本沒有 dispatch', r.stdout)          # the fake engine has no dispatch: the card parks and its claim ticket goes to done/
        self.assertTrue(os.path.exists(a) and not os.path.exists(b))
        self.assertTrue(os.path.exists(f'{self.q}/e1/done/c2.1.json'))

    def test_bad_format(self):
        self.card(contract={'done_when': 'x'})
        r = self.run_node()
        self.assertIn('contract.allowed_paths', r.stdout)
        self.assertTrue(os.path.exists(f'{self.q}/e1/rejected/c1.1.json'))
        rep = self.reports()
        self.assertEqual(rep[0]['kind'], 'parked')
        self.assertIn('contract.allowed_paths', rep[0]['data']['reason'])

    def test_expired(self):
        self.card(lease_until=node_iso(NOW - 1))
        r = self.run_node()
        self.assertIn('租約已過期', r.stdout)
        self.assertTrue(os.path.exists(f'{self.q}/e1/rejected/c1.1.json'))
        self.assertIn('租約已過期', self.reports()[0]['data']['reason'])

    def test_engine_missing(self):
        self.card(engine='nope')
        r = self.run_node()
        self.assertIn('引擎版本不存在', r.stdout)
        self.assertEqual(self.reports()[0]['kind'], 'parked')
        self.assertEqual(stat.S_IMODE(os.stat(f'{self.q}/hub/done/c1.1.parked.json').st_mode), 0o640)

    def test_unreadable_id(self):
        p = self.card('junk.json')
        r = self.run_node()
        self.assertFalse(os.path.exists(p))
        self.assertIn('rejected', r.stderr)
        self.assertFalse(os.path.exists(f'{self.q}/hub/in'))

    def test_progress_not_overwritten(self):
        import node
        a = node.write_report(self.q, 'progress', 'c1', 1, summary='a')
        b = node.write_report(self.q, 'progress', 'c1', 1, summary='b')
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.reports()), 2)


FAKE_DISPATCH = r"""#!/usr/bin/env python3
import os, subprocess, sys, uuid
a = sys.argv[1:]
def git(*x):
    subprocess.run(['git', *x], check=True, capture_output=True)
if a[:2] == ['wt', 'merge']:
    repo = a[a.index('--dir') + 1]
    branch = f'avalon/{a[2]}'
    git('-C', repo, 'merge', '--no-ff', '-m', f"Merge branch '{branch}'", branch)
    sys.exit(0)
if a[:2] == ['wt', 'discard']:
    repo = a[a.index('--dir') + 1]
    git('-C', repo, 'worktree', 'remove', '--force', os.path.join(os.environ['FAKE_WTS'], a[2]))
    git('-C', repo, 'branch', '-D', f'avalon/{a[2]}')
    sys.exit(0)
sys.stdin.read()
if '--worktree' in a:
    repo, wt = a[a.index('--dir') + 1], 'wt-' + uuid.uuid4().hex[:8]
    path = os.path.join(os.environ['FAKE_WTS'], wt)
    git('-C', repo, 'worktree', 'add', '-q', '-b', f'avalon/{wt}', path, 'main')
    with open(os.path.join(path, 'change.txt'), 'w') as f:
        f.write('hello ' + os.environ['FAKE_SECRET'] + '\\n')
    git('-C', path, 'add', 'change.txt')
    git('-C', path, 'commit', '-qm', 'add change')
    print(f'worktree: {wt}(路徑 {path})', flush=True)
    if os.environ.get('FAKE_HANG'):
        import signal
        print('building...', flush=True)
        signal.pause()
elif 'review' in a:
    print('VERDICT: ACCEPT')
"""


class NodeRun(unittest.TestCase):
    setUp, reap_nodes, write = NodeSkeleton.setUp, NodeSkeleton.reap_nodes, NodeSkeleton.write
    run_node, start_node = NodeSkeleton.run_node, NodeSkeleton.start_node
    card, reports = NodeClaim.card, NodeClaim.reports

    def test_binding_points_exist(self):
        import inspect, node, quest_runner
        for n in node.BINDS:
            self.assertTrue(hasattr(quest_runner, n), n)
        src = inspect.getsource(quest_runner)
        for mod, fn in node.STUBS.items():
            self.assertTrue(hasattr(__import__(mod), fn), f'{mod}.{fn}')
            self.assertIn(mod, src)
        for call in ('_finish_task(', '_engine_refresh(', 'model_quota(', 'quest_ledger.record_close(', 'quest_k.calibrate(', "'recheck').enqueue("):
            self.assertIn(call, src)

    def prepare_run(self, test='true', export=False):
        t = self.tmp.name
        repo, core, wts = f'{t}/repo', f'{t}/core', f'{t}/wts'
        os.makedirs(f'{core}/backlog')
        os.makedirs(wts)
        bl = f'{core}/backlog/tasks.json'
        with open(bl, 'w') as f:
            f.write('{"tasks": []}')
        os.utime(bl, (1000, 1000))
        g = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@x'}
        os.mkdir(f'{t}/hub')                    # the test step lists the hub folder to hide what is in it
        self.env.update(g, AVALON_ROOT=f'{t}/hub', AVALON_CORE=core, FAKE_WTS=wts, FAKE_SECRET='zq' + 'UNIQUEMARK' + '7731')
        ge = {**os.environ, **g}
        for cmd in (['init', '-q', '-b', 'main', repo], ['-C', repo, 'commit', '-q', '--allow-empty', '-m', 'init']):
            subprocess.run(['git', *cmd], check=True, env=ge, capture_output=True)
        self.write({'env': 'e1', 'repo': repo, 'test': test, 'interval_s': 0})
        self.card(contract={'done_when': 'x', 'allowed_paths': ['change.txt'], 'max_diff_lines': 50}, model='sonnet', agent='claude')
        d = f'{self.q}/engine/v1/skills/dispatch'
        if export:      # the node runs the exported program from a temporary engine folder, and AVALON_CORE is not set, as on a real node
            import shutil
            hub = os.path.dirname(os.path.dirname(NODE))
            shutil.copytree(f'{hub}/orchestration', f'{self.q}/engine/v1/orchestration', ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copytree(f'{hub}/skills/dispatch', d, ignore=shutil.ignore_patterns('__pycache__'))
            self.env.pop('AVALON_CORE', None)
            self.node = f'{self.q}/engine/v1/orchestration/node.py'
        else:
            os.makedirs(d)
        with open(f'{d}/dispatch', 'w') as f:
            f.write(FAKE_DISPATCH)
        os.chmod(f'{d}/dispatch', 0o755)
        return repo, bl, core

    def setup_run(self, test='true', export=False):
        repo, bl, core = self.prepare_run(test, export)
        r = self.run_node()
        self.assertEqual(r.returncode, 0, r.stderr)
        files = sorted(os.listdir(f'{self.q}/hub/in'))
        texts = []
        for n in files:
            with open(f'{self.q}/hub/in/{n}') as f:
                texts.append(f.read())
        self.assertFalse([n for n, x in zip(files, texts) if 'zqUNIQUEMARK7731' in x])   # the report never holds the text of the change
        return repo, bl, core, r, [json.loads(x) for x in texts]

    def feed(self, now):
        """Give the reports to _step_remote of the main machine (temporary state, no write to the work list)."""
        import datetime, paths, quest_runner as qr
        from unittest import mock
        env = {'AVALON_QUEUE': self.q, 'AVALON_STATE': f'{self.tmp.name}/hubstate'}
        with mock.patch.dict(os.environ, env), mock.patch.object(qr, '_finish_task'), mock.patch.object(qr, '_engine_refresh'):
            lease = datetime.datetime.fromtimestamp(now + 600).astimezone().isoformat(timespec='seconds')
            st = {'id': 'c1', 'seq': 1, 'step': 'remote', 'round': 1, 'grade': 'simple', 'env': 'e1', 'history': [], 'stages': [], 'started': int(now),
                  'lease_until': lease}
            qr.save(st)
            a = qr._step_remote(st, {}, {}, None, now)
            for sub in ('done', 'parked'):
                if os.path.exists(qr._path('c1', (sub,))):
                    with open(qr._path('c1', (sub,))) as f:
                        return a, json.load(f)
            return a, None

    def test_card_runs_to_merge(self):
        repo, bl, core, r, rep = self.setup_run()
        kinds = [x['kind'] for x in rep]
        self.assertEqual(kinds[-1], 'done', r.stdout)
        self.assertGreaterEqual(kinds.count('progress'), 2)
        self.assertEqual(kinds.count('done'), 1)
        for x in rep[:-1]:
            self.assertEqual(len(x['stages']), 1)
            self.assertEqual(set(x['stages'][0]), {'step', 'actor', 'outcome', 'summary', 'started', 'ended'})
            self.assertGreater(node_epoch(x['lease_until']), NOW + 500)
        done = rep[-1]
        head = subprocess.run(['git', '-C', repo, 'rev-parse', 'main'], capture_output=True, text=True).stdout.strip()
        parents = subprocess.run(['git', '-C', repo, 'rev-list', '--parents', '-n1', head], capture_output=True, text=True).stdout.split()
        self.assertEqual(len(parents), 3, r.stdout + r.stderr)              # merge commit
        num = subprocess.run(['git', '-C', repo, 'diff', '--numstat', f'{head}^1', head], capture_output=True, text=True).stdout.split()
        self.assertEqual((done['merge_sha'], done['files']), (head, ['change.txt']))
        self.assertEqual(done['lines'], {'added': int(num[0]), 'deleted': int(num[1])})
        self.assertEqual([s['step'] for s in done['stages']], [x['stages'][0]['step'] for x in rep[:-1]])
        a, st = self.feed(NOW)
        self.assertEqual((a['action'], st['step'], st['merge_sha'], st['files']), ('close', 'done', head, ['change.txt']))
        self.assertEqual(st['lines'], done['lines'])
        self.assertGreaterEqual(len(st['stages']), len(rep) - 1)
        self.assertTrue(os.path.exists(f'{self.q}/e1/done/c1.1.json'))
        with open(f'{self.state}/quest-runs/done/c1.json') as f:
            st = json.load(f)
        self.assertEqual((st['grade'], st['max_diff'], st['crew'], st['repo']), ('simple', 50, ['claude', 'sonnet'], repo))
        self.assertEqual(os.stat(bl).st_mtime, 1000)                         # the main machine's work list was not written
        self.assertEqual(sorted(os.listdir(core)), ['backlog'])
        self.assertEqual(os.listdir(f'{core}/backlog'), ['tasks.json'])       # no .lock: the work list was not touched
        self.assertFalse(os.path.exists(f'{self.state}/quest-ledger.jsonl'))

    def test_failing_tests_park_with_short_tail(self):
        repo, bl, core, r, rep = self.setup_run(test='for i in $(seq 1 90); do echo fail-line-$i; done; exit 1')
        kinds = [x['kind'] for x in rep]
        self.assertEqual(kinds[-1], 'parked', r.stdout)
        self.assertIn('progress', kinds)
        p = rep[-1]
        self.assertTrue(p['reason'] and isinstance(p['files'], list) and p['stages'])
        self.assertLessEqual(len(p['tail']), 40)
        self.assertTrue(all(len(x) <= 500 for x in p['tail']))
        a, st = self.feed(NOW)
        self.assertEqual((a['action'], st['step']), ('park', 'parked'))
        self.assertLessEqual(len(st['remote_tail']), 40)


class NodeInterrupt(NodeRun):
    test_binding_points_exist = test_card_runs_to_merge = test_failing_tests_park_with_short_tail = None

    def start_hung(self, wrap=False):
        self.env['FAKE_HANG'] = '1'
        repo, _, _ = self.prepare_run()
        p = self.start_node(wrap)
        if wrap:
            self.node_pid = read_pid(p.stdout)
        mark = f'{self.state}/node-current.json'
        run = Path(self.state) / 'quest-runs' / 'c1.json'

        def building():
            try:
                log = Path(json.loads(run.read_text())['log'])
                return 'building...' in log.read_text()
            except FileNotFoundError:
                return False

        self.assertTrue(wait_until(building, limit=600), 'fake dispatch did not reach its wait')
        return repo, p, mark

    def check_parked(self, repo, mark):
        self.assertFalse(os.path.exists(mark))
        parked = [json.load(open(f'{self.q}/hub/in/{n}')) for n in os.listdir(f'{self.q}/hub/in') if n.endswith('.parked.json')]
        self.assertEqual([x['reason'] for x in parked], ['節點中斷'])
        self.assertTrue(os.path.exists(f'{self.q}/e1/done/c1.1.json'))
        self.assertTrue(os.path.exists(f'{self.state}/quest-runs/parked/c1.json'))
        self.assertFalse(os.path.exists(f'{self.state}/quest-runs/c1.json'))
        br = subprocess.run(['git', '-C', repo, 'branch', '--list', 'avalon/*'], capture_output=True, text=True).stdout
        self.assertEqual(br.strip(), '')
        return parked[0]

    def test_kill_then_rerun_reports_interrupted(self):
        repo, p, mark = self.start_hung()
        p.kill()
        p.wait(timeout=NODE_S)
        self.env.pop('FAKE_HANG')
        r = self.run_node()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('parked: 節點中斷', r.stdout)
        self.assertIn('idle', r.stdout)                       # that card did not run again
        rep = self.check_parked(repo, mark)
        self.assertIn('building...', rep['tail'])
        self.assertEqual([n for n in os.listdir(f'{self.q}/hub/in') if n.endswith('.done.json')], [])

    def test_sigterm_reports_interrupted(self):
        repo, p, mark = self.start_hung()
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.check_parked(repo, mark)

    def test_parent_death_interrupts(self):
        """The process that started node.py run gets SIGKILL: the node cleans up its interrupted work and exits, leaving no orphan."""
        repo, w, mark = self.start_hung(wrap=True)
        w.kill()
        w.wait(timeout=NODE_S)
        self.assertEqual(wait_gone([self.node_pid], timeout=30), [])   # once the parent is dead, the node notices in its next round and exits
        self.check_parked(repo, mark)                           # it went through the clean-up of an interruption


class NodeOrphanAtStart(unittest.TestCase):
    setUp, reap_nodes, write, start_node = NodeSkeleton.setUp, NodeSkeleton.reap_nodes, NodeSkeleton.write, NodeSkeleton.start_node
    card = NodeClaim.card

    def test_parent_dies_before_claim(self):
        """The parent dies before the node has claimed a card: the node claims nothing, exits, and does not take init for its parent."""
        import errno
        card = self.card()
        os.remove(self.cfg)
        os.mkfifo(self.cfg)                     # the settings file is a FIFO: the node stops here while reading it, until the test lets it go on
        w = self.start_node(wrap=True)
        node = read_pid(w.stdout)
        fd = None

        def reader_ready():
            nonlocal fd
            try:
                fd = os.open(self.cfg, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as e:
                self.assertEqual(e.errno, errno.ENXIO)
            return fd is not None

        self.assertTrue(wait_until(reader_ready, limit=600), 'node never opened its config')
        with os.fdopen(fd, 'w') as config:
            w.kill()
            w.wait(timeout=NODE_S)              # the node still holds the same stdout pipe
            self.assertNotEqual(int(Path(f'/proc/{node}/stat').read_text().rsplit(')', 1)[1].split()[1]), w.pid)
            json.dump({'env': 'e1', 'repo': '/tmp/r', 'test': 'true'}, config)
        self.assertEqual(wait_gone([node], timeout=30), [])
        self.assertTrue(os.path.exists(card))   # no card claimed


class TimedOutRunKill(unittest.TestCase):
    def test_timeout_kill_takes_detached_grandchild(self):
        """Test/verify deadline kills the test, its sleeping child, and a child in a new session."""
        import quest_runner as qr
        from unittest.mock import patch

        code = """
import os, signal, subprocess, unittest

class HangingTest(unittest.TestCase):
    def test_hang(self):
        child = subprocess.Popen(['sleep', '300'])
        detached = subprocess.Popen(['sleep', '300'], start_new_session=True)
        print(f'ready {os.getpid()} {child.pid} {detached.pid}', flush=True)
        signal.pause()

unittest.main()
"""
        for step in ('test', 'verify'):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as t:
                # Retain the actual launch() process so the test can reap it.
                launched = []
                def spawn(*args, **kw):
                    proc = subprocess.Popen(*args, **kw)
                    self.addCleanup(stop_child, proc)
                    launched.append(proc)
                    return proc

                st = {'id': 'c1', 'step': step, 'round': 1}
                # this test follows the process numbers that the run prints, and a sandbox has its own (test_step_sandbox does the same inside)
                with patch.object(qr, 'state_dir', return_value=t), patch.object(qr, 'Popen', side_effect=spawn), \
                        patch.object(qr.test_sandbox, 'launch_line', _util.plain_launch_line):
                    qr.launch(st, ['timeout', '300', sys.executable, '-c', code], cwd=t, now=NOW)
                proc = launched[0]
                self.addCleanup(qr._kill, proc.pid)
                log = Path(st['log'])
                self.assertTrue(wait_until(lambda: log.exists() and 'ready ' in log.read_text()),
                                'test did not start its children')
                ready = next(line for line in log.read_text().splitlines() if line.startswith('ready '))
                test, child, detached = map(int, ready.split()[1:])
                self.assertEqual(os.getsid(child), proc.pid)
                self.assertNotEqual(os.getpgid(child), proc.pid)
                self.assertEqual(os.getsid(detached), detached)
                self.assertEqual(qr.poll(st, 60, now=NOW + 61), 'timeout')
                proc.wait(timeout=30)
                self.assertEqual(wait_gone([test, child, detached]), [])

    def run_exits(self, t, code, finished_after):
        """A completed run whose test left a sleeping child in a separate group."""
        import quest_runner as qr
        log = Path(t) / 'run.log'
        body = """timeout -k 10 300 sh -c 'sleep 300 & echo $!; exit "$0"' "$1"; echo $? > "$2" """
        rc = Path(str(log) + '.rc')
        proc = subprocess.Popen(['bash', '-c', body, 'bash', str(code), rc],
                                start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(stop_child, proc)
        self.addCleanup(qr._kill, proc.pid)
        child = read_pid(proc.stdout)
        proc.wait(timeout=30)
        finished = NOW + finished_after
        os.utime(rc, (finished, finished))
        self.assertFalse(gone(child))
        return {'pid': proc.pid, 'log': str(log), 'step': 'test', 'step_started': NOW}, child

    def test_late_exit_code_is_timeout_and_leftovers_die(self):
        import quest_runner as qr
        with tempfile.TemporaryDirectory() as t:
            st, child = self.run_exits(t, 1, finished_after=61)
            self.assertEqual(qr.poll(st, 60, now=NOW + 62), 'timeout')
            self.assertEqual(wait_gone([child]), [])

    def test_finished_run_leftovers_die(self):
        import quest_runner as qr
        with tempfile.TemporaryDirectory() as t:
            st, child = self.run_exits(t, 0, finished_after=1)
            self.assertEqual(qr.poll(st, 60, now=NOW + 2), 0)
            self.assertEqual(wait_gone([child]), [])

    def test_verify_reruns_failure_that_finished_before_deadline(self):
        """The scheduler polls at +910, but the unrelated failure finished at +889."""
        import quest_runner as qr
        from steps import merge_verify
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as t:
            st, child = self.run_exits(t, 1, finished_after=889)
            st.update(step='verify', test_limit={'s': 900})
            failed = ['test_other.Other.test_failure']
            with (patch.object(qr, '_blocking', return_value=failed),
                  patch.object(qr, '_own_tests', return_value=False),
                  patch.object(merge_verify, '_verify_run', return_value={'action': 'verify'}) as rerun,
                  patch.object(qr, '_undo_merge') as undo):
                self.assertEqual(qr._step_verify(st, {}, {}, None, NOW + 910), {'action': 'verify'})
                rerun.assert_called_once_with(st, {}, NOW + 910, 'rerun', failed)
                undo.assert_not_called()
            self.assertEqual(wait_gone([child]), [])


class ManualWatchdogCleanup(unittest.TestCase):
    def test_watchdog_exit_reaps_node_waiting_for_fifo(self):
        """Exercise run.sh after a watchdog-style exit that skips all unittest cleanups."""
        import shutil
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            tests = root / 'tests'
            tests.mkdir()
            shutil.copy(Path(_util.CORE) / 'tests' / 'run.sh', tests)
            cfg, result = root / 'config', root / 'pids'
            os.mkfifo(cfg)
            state = str(root / 'node-state')
            self.addCleanup(lambda: wait_gone(reap(state)))
            # The wrapper holds the FIFO open without writing. Its PID report confirms the node paired with it.
            waiting_parent = (
                "import os, subprocess, sys; c = subprocess.Popen(sys.argv[1:]); "
                "fd = os.open(os.environ['AVALON_NODE_CONFIG'], os.O_WRONLY); "
                "print(c.pid, flush=True); c.wait()"
            )
            (tests / 'test_watchdog.py').write_text(f"""
import faulthandler, os, select, subprocess, sys, unittest
from pathlib import Path

class WatchdogExit(unittest.TestCase):
    def test_exit(self):
        launcher = subprocess.Popen([sys.executable, '-c', {waiting_parent!r}, sys.executable, {NODE!r}, 'run'],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if not select.select([launcher.stdout], [], [], {NODE_S})[0]:
            self.fail('node launcher did not report its child')
        child = int(launcher.stdout.readline())
        Path({str(result)!r}).write_text(f'{{launcher.pid}} {{child}}')
        faulthandler.dump_traceback()
        os._exit(1)
""")
            env = _util.safe_env(t, AVALON_STATE=state, AVALON_NODE_CONFIG=str(cfg), AVALON_TEST_TIMEOUT_S=str(NODE_S))
            run = subprocess.run(['bash', tests / 'run.sh', 'tests/test_watchdog.py'],
                                 env=env, capture_output=True, text=True, timeout=NODE_S)
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn('test_exit', run.stderr)
            pids = [int(pid) for pid in result.read_text().split()]
            self.assertEqual([pid for pid in pids if not gone(pid)], [])


HOOK = """import os, sys
L, busy = os.environ['AUDIT_LOG'], []
def h(ev, a):
    if ev in ('open', 'os.listdir', 'os.scandir') and not busy and isinstance(a[0], (str, bytes)):
        busy.append(1)
        try:
            with open(L, 'a') as f:
                f.write(os.path.abspath(os.fsdecode(a[0])) + '\\n')
        finally:
            busy.pop()
sys.addaudithook(h)
"""


def audit_escapes(paths, roots):
    import sysconfig
    ok = [os.path.realpath(r) for r in roots] + ['/tmp', '/proc', '/dev', os.path.realpath(tempfile.gettempdir())]
    ok += [os.path.realpath(v) for k, v in sysconfig.get_paths().items() if k in ('stdlib', 'platstdlib', 'purelib', 'platlib')]
    ok += [os.path.realpath(sys.prefix), os.path.realpath(sys.base_prefix)]
    return sorted({p for p in paths if not any(os.path.realpath(p) == r or os.path.realpath(p).startswith(r + os.sep) for r in ok)})


class NodeBoundary(NodeRun):
    def test_only_touches_queue_repo_and_own_state(self):
        t = self.tmp.name
        with open(f'{t}/hook/sitecustomize.py', 'a') as f:
            f.write(HOOK)
        log = f'{t}/audit.log'
        self.env.update(AUDIT_LOG=log, PYTHONPATH=f'{t}/hook')
        repo, bl, core, r, rep = self.setup_run(export=True)
        self.assertEqual(rep[-1]['kind'], 'done', r.stdout)
        with open(log) as f:
            seen = f.read().split()
        self.assertGreater(len(seen), 20)
        # one listing outside: the sandbox of the test step looks for ~/.cache/avalon-* of the account, to keep those folders closed
        self.assertLessEqual(set(audit_escapes(seen, [t])), {os.path.join(_util.REAL_HOME, '.cache')})
        # counterexample: the same audit must catch a node that reads a path of the main machine
        hub = os.path.dirname(os.path.dirname(NODE))
        bad = subprocess.run([sys.executable, '-c', HOOK + f'os.listdir({os.path.join(hub, "docs")!r}); open({os.path.join(hub, "README.md")!r}).close()'],
                             env={**os.environ, 'AUDIT_LOG': f'{t}/bad.log'}, capture_output=True, text=True)
        with open(f'{t}/bad.log') as f:
            self.assertEqual(len(audit_escapes(f.read().split(), [t])), 2, bad.stderr)
        self.assertTrue(audit_escapes(['/unrelated/node/settings.json'], [t]))

    def test_source_has_no_environment_or_account_names(self):
        import re
        base = os.path.dirname(NODE)
        names = set()
        for fn, key in (('environments.json', 'environments'), ('projects.json', None)):
            with open(os.path.join(base, fn)) as f:
                d = json.load(f)
            for k, v in (d.get(key, d) if key else d).items():
                if not k.startswith('_'):
                    names.add(k)
                    if isinstance(v, dict) and v.get('account'):
                        names.add(v['account'])
        with open(NODE) as f:
            src = f.read()
        self.assertEqual([n for n in names if re.search(r'(?<![\w-])' + re.escape(n) + r'(?![\w-])', src)], [])


def node_epoch(v):
    import node
    return node._epoch(v)


def node_iso(v):
    import node
    return node._iso(v)


if __name__ == '__main__':
    unittest.main()

"""Demo mode (docs/demo-mode.md): orchestration/demo.py seed writes a reproducible neutral state; the site started with
AVALON_DEMO serves the board, rules and home page from it, read-only, with a demo badge, and never opens the real
state folder, the shared folder's live data, the private settings repo or the vault (an audit hook in the site process records every open).
The same hook records every command, outgoing connection and read under /proc that is even tried: there must be none."""
import _util
import filecmp
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import socket

import paths

DEMO = os.path.join(_util.CORE, 'orchestration', 'demo.py')
HOME_OF = lambda p: p.replace('~', _util.REAL_HOME, 1)      # noqa: E731  the real defaults, never the test HOME
ROOT = paths.DEFAULTS['ROOT']
FORBIDDEN = [HOME_OF(paths.DEFAULTS[k]) for k in ('STATE', 'PRIVATE', 'GOAL_DATA')] + [HOME_OF(paths.CONFIG)] + [
    os.path.join(ROOT, d) for d in ('status', 'queue', 'inbox')] + [
    os.path.join(c, d) for c in {paths.DEFAULTS['CORE'], _util.CORE} for d in ('backlog', 'memory', 'reference', 'skills/vault')] + ['/proc', '/var/lib', '/run']
# Runs server.py with an audit hook that writes every opened path under a forbidden prefix, every command and every connection to a log file.
# It is installed before the site's own guard (edition.demo_guard), so it also sees what that one refuses.
WRAPPER = '''import os, sys, runpy
bad, log = tuple(sys.argv[1].split(os.pathsep)), open(sys.argv[2], 'a', buffering=1)
def hook(ev, args):
    if ev == 'open' and isinstance(args[0], str):
        p = os.path.abspath(args[0])
        if any(p == b or p.startswith(b + os.sep) for b in bad):
            log.write(p + chr(10))
    elif ev in ('subprocess.Popen', 'os.system', 'os.posix_spawn', 'socket.connect'):
        log.write((ev + str(args[1:2])).replace(' ', '') + chr(10))
    elif ev in ('os.listdir', 'os.scandir') and str(args[0]).startswith('/proc'):
        log.write(str(args[0]) + chr(10))
sys.addaudithook(hook)
sys.argv = ['server.py']
runpy.run_path('server.py', run_name='__main__')
'''


def seed(d, *extra):
    subprocess.run([sys.executable, DEMO, 'seed', d, *extra], check=True, capture_output=True, env=dict(os.environ))


class DemoSeed(unittest.TestCase):
    def test_two_seeds_are_identical_and_neutral(self):
        tmp = tempfile.mkdtemp(prefix='avalon-demo-')
        self.addCleanup(shutil.rmtree, tmp, True)
        a, b = os.path.join(tmp, 'a'), os.path.join(tmp, 'b')
        seed(a), seed(b)
        files = sorted(os.path.relpath(os.path.join(r, f), a) for r, _, fs in os.walk(a) for f in fs)
        self.assertEqual(filecmp.cmpfiles(a, b, files, shallow=False)[1:], ([], []))
        tasks = json.load(open(os.path.join(a, 'root/core/backlog/tasks.json')))['tasks']
        self.assertTrue(10 <= len(tasks) <= 14)
        self.assertTrue(any(t.get('children') for t in tasks))
        board = json.load(open(os.path.join(a, 'state/quest-board.json')))
        for lane in ('queued', 'running', 'live', 'parked'):
            self.assertTrue(board['lanes'][lane], lane)
        text = ''.join(open(os.path.join(a, f), errors='replace').read() for f in files).lower()
        own = (paths.DEFAULTS['TRADING_BOT'], urllib.parse.urlsplit(paths.DEFAULTS['ORIGIN']).hostname)     # names of this host, when it has any
        for marker in (socket.gethostname().lower(), 'arthur', '/srv/', '/home/', *filter(None, own)):
            self.assertNotIn(marker, text)
        with self.assertRaises(subprocess.CalledProcessError):      # only into an empty folder
            seed(a)


class DemoSamples(unittest.TestCase):
    def test_every_sample_still_replaces_a_name_of_the_site(self):
        """The table goes by name: a reader that is renamed in server.py must be renamed there too."""
        from avalon import edition
        with open(os.path.join(_util.CORE, 'hub-web', 'server.py'), encoding='utf-8') as f:
            text = f.read()
        for name in edition.demo_host(time.time):
            self.assertRegex(text, rf'(?m)^(def {name}\(|from \S+ import .*\b{name}\b|    .*\b{name}\b.*,)', name)


class DemoSite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='avalon-demo-site-')
        cls.origin = paths.DEFAULTS['ORIGIN'].split('://')[-1]
        cls.dir, cls.log = os.path.join(cls.tmp, 'demo'), os.path.join(cls.tmp, 'opened.log')
        seed(cls.dir, '--now', str(int(time.time())))
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            cls.port = s.getsockname()[1]
        env = _util.safe_env(os.path.join(cls.tmp, 'home'), AVALON_DEMO=cls.dir, HUB_WEB_PORT=str(cls.port),
                             AVALON_TESTS_RUNNING='1')
        for k in [k for k in env if k.startswith('AVALON_') and k not in ('AVALON_DEMO', 'AVALON_TESTS_RUNNING')]:
            del env[k]          # demo mode must stand on its own: no AVALON_CORE / AVALON_STATE pointing anywhere
        cls.proc = subprocess.Popen([sys.executable, '-c', WRAPPER, os.pathsep.join(FORBIDDEN), cls.log],
                                    cwd=os.path.join(_util.CORE, 'hub-web'), env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            try:
                socket.create_connection(('127.0.0.1', cls.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        cls.tearDownClass()
        raise RuntimeError('demo site did not start')

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, True)

    def get(self, path, data=None):
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', data=data, headers={
            'Content-Type': 'application/json', 'X-Avalon': '1', 'Origin': f'http://127.0.0.1:{self.port}'})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = r.status, r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            with e as r:
                out = r.code, r.read().decode('utf-8', 'replace')
        self.assertEqual(r.headers['Server'], 'Avalon')     # no version of anything
        for real in () if path == '/' else (     # the home page is private and not exported (docs/public-edition.md)
                self.dir, _util.CORE, _util.REAL_HOME, os.path.join(self.tmp, 'home'), self.origin, paths.DEFAULTS['LOCAL_MODEL']):
            self.assertFalse(real and real in out[1], f'{path} shows {real}')
        return out

    def test_routes_badge_read_only_and_no_real_paths(self):
        code, home = self.get('/')
        self.assertEqual(code, 200)
        self.assertIn('id="demo-badge"', home)
        self.assertIn('id="demo-badge"', self.get('/quests')[1])
        code, body = self.get('/api/quest-board')
        self.assertEqual(code, 200, body)
        titles = [c['title'] for lane in json.loads(body)['lanes'].values() for c in lane]
        self.assertIn('Offline mode for the shopping list', titles)
        qid = json.loads(body)['lanes']['parked'][0]['id']
        self.assertEqual(self.get(f'/api/quest/{qid}')[0], 200)
        code, body = self.get('/api/rule-engine')
        self.assertEqual(code, 200, body)
        self.assertTrue(any(r['last_hold'] for r in json.loads(body)['rules']))
        self.assertEqual(self.get('/api/quest-sky')[0], 200)
        code, body = self.get('/api/state')
        self.assertEqual(code, 200, body)
        st = json.loads(body)
        self.assertEqual(sorted(st['usage']), ['claude', 'gemini'])
        self.assertEqual([a['agent'] for a in st['agents']], ['builder', 'researcher'])
        self.assertEqual((st['host']['cpus'], st['host']['load1'], st['host']['mem_total'], st['host']['uptime_days']), (4, 0.6, 16 << 30, 12.0))
        self.assertEqual([s['name'] for s in st['schedules']], ['Scheduler', 'Quota reading', 'Site'])
        self.assertEqual((st['llm_loaded'], st['screen'], st['working']), (['sample-model:4b'], {'up': False, 'browser': False}, []))
        self.assertTrue(all(a['connected'] for a in st['agents']))
        self.assertEqual({p['plan'] for p in st['plan_labels'].values()}, {'Sample plan'})
        code, body = self.get('/api/me')
        self.assertEqual((code, {s['signed_in'] for s in json.loads(body)['guided_signins']}), (200, {True}))
        for path in ('/metrics', '/api/quota', '/api/quest-matrix', '/api/quest-rules', '/api/rule-proposals', '/api/talk'):
            self.assertEqual(self.get(path)[0], 200, path)
        self.assertEqual(self.get('/api/wt/diff?id=wt-0000000a')[0], 404)
        self.assertNotEqual(self.get('/grafana/')[0], 200)
        self.assertEqual(self.get('/vault')[0], 404)
        self.assertEqual(self.get('/api/talk', data=b'{}')[0], 403)      # every write is refused
        time.sleep(0.5)
        opened = open(self.log).read().split() if os.path.exists(self.log) else []
        self.assertEqual(sorted(set(opened)), [])


if __name__ == '__main__':
    unittest.main()

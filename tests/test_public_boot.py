"""The exported tree boots (docs/public-edition.md): the public file list (public_export's own functions, working copy) is written
to a temporary folder and the README demo commands and an install.sh-style site run from there, with an empty HOME. Every Python
process they start loads an audit hook that refuses (and records) any open or listing under this repo, the live folder or the real state."""
import _util
import base64
import http.client
import io
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

import demo
import paths
import public_export
from avalon import schedules
from test_board_schema import validate


class PipeConnection:
    """Carry serialized HTTP messages over pipes when the sandbox denies TCP."""

    def __init__(self, proc):
        self.proc = proc
        self.request = bytearray()

    def sendall(self, data):
        self.request.extend(data)

    def makefile(self, mode):
        # http.client sends the headers and body separately; the pipe expects one frame per request.
        self.proc.stdin.write(base64.b64encode(self.request) + b'\n')
        self.proc.stdin.flush()
        if not select.select([self.proc.stdout], [], [], 60)[0]:
            raise TimeoutError('waiting for the HTTP response')
        return io.BytesIO(base64.b64decode(self.proc.stdout.readline()))

    def close(self):
        pass  # the test owns the pipes and uses them for every request


GUARD = '''import datetime, os, sys, time
now = int(os.environ['BOOT_NOW'])
time.time = lambda: now
time.time_ns = lambda: now * 10**9
class FixedDateTime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(now, tz)
datetime.datetime = FixedDateTime

BAD, LOG = tuple(os.environ['BOOT_BAD'].split(os.pathsep)), os.open(os.environ['BOOT_LOG'], os.O_WRONLY | os.O_CREAT | os.O_APPEND)
def hook(ev, args):
    if ev in ('open', 'os.listdir', 'os.scandir') and isinstance(args[0], (str, bytes)):
        p = os.path.abspath(os.fsdecode(args[0]))
        if os.environ.get('BOOT_NO_PROC') and (p == '/proc' or p.startswith('/proc/')):
            raise FileNotFoundError(2, 'procfs unavailable', p)
        if any(p == b or p.startswith(b + os.sep) for b in BAD):
            os.write(LOG, (p + chr(10)).encode())
            raise PermissionError(13, 'outside the exported tree', p)
sys.addaudithook(hook)

if 'BOOT_READY_FD' in os.environ:
    from http import server

    def ready():
        fd = int(os.environ['BOOT_READY_FD'])
        os.write(fd, b'ready')
        os.close(fd)

    class ListeningServer(server.ThreadingHTTPServer):
        def server_activate(self):
            super().server_activate()
            ready()

    class PipeServer(server.ThreadingHTTPServer):
        def __init__(self, address, handler):
            class PipeHandler(handler):
                def setup(self):
                    self.rfile, self.wfile = self.request

                def finish(self):
                    pass

            self.server_name, self.server_port = address
            self.RequestHandlerClass = PipeHandler

        def serve_forever(self):
            import base64, io
            responses = sys.stdout.buffer
            sys.stdout = sys.stderr
            ready()
            for line in sys.stdin.buffer:
                request = io.BytesIO(base64.b64decode(line))
                response = io.BytesIO()
                self.finish_request((request, response), ('127.0.0.1', 0))
                responses.write(base64.b64encode(response.getvalue()) + bytes([10]))
                responses.flush()

    server.ThreadingHTTPServer = PipeServer if 'BOOT_HTTP_PIPES' in os.environ else ListeningServer
'''
# The background sweep also starts on other ports of an installed copy; 8790 may be in use here: load the site as on 8790 and run two rounds, no waiting
SWEEP = '''import importlib.util, sys
sys.path.insert(0, 'hub-web')
spec = importlib.util.spec_from_file_location('server', 'hub-web/server.py')
site = sys.modules['server'] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site)
assert site.PORT == 8790 and not site.TEST_MODE and not site.edition.DEMO
class Done(BaseException): pass
rounds = []
def sleep(s):
    if s == 60:
        rounds.append(s)
        if len(rounds) > 2: raise Done
site.time.sleep = sleep
site._clean_progress = lambda: None     # it cleans the shared /tmp
site.conductor_ledgers.prepare(site.STATE_DIR)
try: site.housekeeper()
except Done: print('two rounds done')
'''
real = lambda p: os.path.realpath(p.replace('~', _util.REAL_HOME, 1))      # noqa: E731
FORBIDDEN = sorted({os.path.abspath(_util.CORE), _util.CORE, _util.MAIN_CHECKOUT} | {real(paths.DEFAULTS[k]) for k in ('STATE', 'PRIVATE', 'GOAL_DATA')})


class PublicBoot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='avalon-boot-')
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.tree, cls.home, guard = (os.path.join(cls.tmp, d) for d in ('tree', 'home', 'guard'))
        os.makedirs(cls.home), os.makedirs(guard)
        cls.files = public_export.worktree_tree(_util.CORE)
        for rel, (_, data) in cls.files.items():
            dest = os.path.join(cls.tree, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, 'wb') as f:
                f.write(data)
        with open(os.path.join(guard, 'sitecustomize.py'), 'w') as f:
            f.write(GUARD)
        cls.log = os.path.join(cls.tmp, 'refused.log')
        cls.env = {'PATH': os.environ['PATH'], 'HOME': cls.home, 'TMPDIR': cls.tmp, 'LANG': 'C.UTF-8', 'PYTHONPATH': guard,
                   'BOOT_BAD': os.pathsep.join(FORBIDDEN), 'BOOT_LOG': cls.log, 'BOOT_NOW': str(demo.NOW),
                   'AVALON_TESTS_RUNNING': '1'}

    def run_site(self, name, headers=None, **env):
        """Start the site from the exported tree and return a function that sends HTTP requests."""
        pipes = False
        try:
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
        except PermissionError:
            print(f'{name}: testing serialized HTTP over pipes because the sandbox denies TCP', file=sys.stderr)
            pipes = True
            env['BOOT_HTTP_PIPES'] = '1'
            port = 8799
        out = os.path.join(self.tmp, name + '.log')
        self.output = lambda: Path(out).read_text(encoding='utf-8', errors='replace')
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, 'rb') as ready:
            try:
                with open(out, 'wb') as f:
                    proc = subprocess.Popen([sys.executable, 'hub-web/server.py'], cwd=self.tree, stderr=f,
                                            stdin=subprocess.PIPE if pipes else None, stdout=subprocess.PIPE if pipes else f,
                                            env=dict(self.env, HUB_WEB_PORT=str(port), BOOT_READY_FD=str(write_fd), **env),
                                            pass_fds=(write_fd,))
            finally:
                os.close(write_fd)
            if pipes:
                self.addCleanup(proc.stdout.close)
                self.addCleanup(proc.stdin.close)
            self.addCleanup(proc.wait, 10)
            self.addCleanup(proc.kill)
            self.assertTrue(select.select([ready], [], [], 30)[0], 'the site did not start:\n' + self.output())
            self.assertEqual(ready.read(len(b'ready')), b'ready', 'the site exited:\n' + self.output())

        def request(path, *, body=None, extra_headers=None):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
            try:
                if pipes:
                    conn.sock = PipeConnection(proc)
                request_headers = headers() if headers else {}
                if body is not None:
                    request_headers.update({'Origin': f'http://127.0.0.1:{port}', 'X-Avalon': '1', 'Content-Type': 'application/json'})
                request_headers.update(extra_headers or {})
                conn.request('GET' if body is None else 'POST', path, body=body, headers=request_headers)
                with conn.getresponse() as r:
                    return r.status, r.headers, r.read().decode('utf-8', 'replace')
            except OSError as exc:
                self.fail(f'{path}: {exc}\n{self.output()}')
            finally:
                conn.close()
        request.port, request.pipes = port, pipes
        return request

    def check_pages(self, get):
        for home in ('/', '/index.html'):
            code, head, _ = get(home)
            self.assertEqual((code, head['Location']), (302, '/quests/'), home)
        code, _, board = get('/quests/')
        self.assertEqual(code, 200)
        self.assertNotRegex(board, r'<a\b[^>]*href="/(?:vault|#)')      # no menu entry for a page this tree does not have
        for path in ('/api/state', '/api/me', '/talk', '/grail', '/metrics', '/api/quota'):
            code, _, body = get(path)
            self.assertEqual(code, 200, f'{path}: {body[:300]}\n{self.output()}')
        st = json.loads(get('/api/state')[2])
        self.assertFalse({'reboot', 'improve'} & set(st))
        self.assertNotRegex(json.dumps(st['issues']), r'(?i)vault|Permission scan|backup')
        for path in ('/vault', '/api/vault', '/screen'):
            self.assertEqual(get(path)[0], 404, path)
        self.assertNotIn('Traceback', self.output())
        self.assertNotIn('page file missing', self.output())
        self.assertEqual(Path(self.log).read_text(encoding='utf-8'), '', 'opened files outside the exported tree')
        return st

    def test_guard_refuses_the_repo(self):
        env = dict(self.env, BOOT_LOG=os.path.join(self.tmp, 'guard.log'))
        r = subprocess.run([sys.executable, '-c', 'import sys; open(sys.argv[1])', os.path.join(_util.CORE, 'install.sh')],
                           cwd=self.tree, env=env, capture_output=True, text=True)
        self.assertIn('outside the exported tree', r.stderr)

    def test_private_files_are_absent(self):
        for rel in ('hub-web/index.html', 'hub-web/avalon/vault_glue.py', 'orchestration/reboot.py', 'orchestration/improve.py', 'orchestration/paths_host.py',
                    'orchestration/schedules_host.json'):
            self.assertNotIn(rel, self.files)

    def test_a_file_that_was_left_out_has_no_class_page_or_link(self):
        """The list of classes in the copy has only the public groups, so the path of a file that was left out can match a default one."""
        known = ['hub-web/index.html', 'hub-web/vault.html', 'hub-web/screen.html', 'hub-web/avalon/vault_glue.py', 'orchestration/reboot.py', 'orchestration/improve.py',
                 'hub-web/reviews/x.md', 'docs/x.md']
        listed = subprocess.run(['git', '-C', _util.CORE, 'ls-files', '-z'], capture_output=True, text=True, check=True).stdout.split('\0')[:-1]
        gone = sorted({*known, *(p for p in listed if not os.path.exists(os.path.join(self.tree, p)))} - {'backlog/tasks.json', 'reference/agents.json'})     # an install has its own
        by_rule = public_export.classes(json.loads(self.files[public_export.OWNERS_FILE][1]), known)
        self.assertNotIn('private', by_rule.values())           # so the rules alone would show them
        ask = ("import json, sys; sys.path[:0] = ['hub-web', 'orchestration']; from avalon import edition as e\n"
               "print(json.dumps([[p for p in json.load(sys.stdin) if e.public_file(p) or e.doc_ok(p) or e.served_source(p)], e.public_file('hub-web/quest.html'), e.ROUTES]))")
        r = subprocess.run([sys.executable, '-c', ask], cwd=self.tree, env=dict(self.env, AVALON_EDITION='public'), input=json.dumps(gone), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        shown, page, routes = json.loads(r.stdout)
        self.assertEqual((shown, page), ([], True))
        self.install()
        owner = 'p' * 32
        get = self.run_site('installed-site-left-out', lambda: {'X-Avalon-Test': owner}, AVALON_TEST_OWNER=owner)      # signed in: the token may not read documents
        closed = [route.rstrip('*') for route, rel in routes if rel in gone and '#' not in route]
        self.assertTrue({'/vault', '/api/vault', '/screen'} <= set(closed))
        for path in closed + ['/api/doc?id=' + urllib.parse.quote(p) for p in gone if p.endswith('.md')]:
            self.assertEqual(get(path)[0], 404, path)
        self.assertEqual([d['id'] for d in json.loads(get('/api/state')[2])['docs'] if d['id'] not in self.files], [])
        for path in ('/quests/', '/talk', '/grail', '/next/kit'):
            code, _, body = get(path)
            links = set(re.findall(r'<a\b[^>]*\bhref="(/[\w/-]*)["#?]', body))
            self.assertEqual((code, bool(links), [x for x in links if get(x)[0] == 404]), (200, True, []), path)
            self.assertNotIn('href="/#', body)

    def test_demo_commands(self):
        readme = Path(self.tree, 'docs', 'demo-mode.md').read_text(encoding='utf-8')
        self.assertIn('python3 orchestration/demo.py seed /tmp/avalon-demo --now now\n', readme)
        self.assertIn('AVALON_DEMO=/tmp/avalon-demo HUB_WEB_PORT=8799 python3 hub-web/server.py\n', readme)
        demo = os.path.join(self.tmp, 'demo')
        r = subprocess.run([sys.executable, 'orchestration/demo.py', 'seed', demo, '--now', 'now'], cwd=self.tree,
                           env=dict(self.env, BOOT_NO_PROC='1'), capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        trip, called = os.path.join(self.tmp, 'tripwire'), os.path.join(self.tmp, 'called.log')
        os.makedirs(trip)
        for name in ('claude', 'codex', 'agy', 'grok', 'ollama', 'systemctl', 'launchctl', 'ps', 'find', 'git', 'tmux'):
            Path(trip, name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{called}"\n', encoding='utf-8')
            os.chmod(os.path.join(trip, name), 0o755)
        get = self.run_site('demo-site', AVALON_DEMO=demo, PATH=trip, BOOT_BAD=self.env['BOOT_BAD'] + os.pathsep + '/proc')     # a read of /proc is recorded
        state = self.check_pages(get)
        self.assertEqual(state['now'], int(self.env['BOOT_NOW']))
        self.assertEqual((state['host']['cpus'], state['host']['load1'], state['host']['uptime_days']), (4, 0.6, 12.0))     # docs/demo-mode.md
        self.assertNotRegex(json.dumps(state['issues']), r'offline|systemd|Scheduled job|Disk usage|free memory')     # nothing about this machine
        self.assertTrue(all(s['signed_in'] for s in json.loads(get('/api/me')[2])['guided_signins']))
        self.assertFalse(os.path.exists(called), 'demo mode ran a command')
        self.assertIn('id="demo-badge"', get('/quests/')[2])
        code, _, body = get('/api/quest-board')
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)['lanes']['queued'])

    def install(self):
        """What install.sh leaves behind → the local token header."""
        root = os.path.join(self.tmp, 'installed')      # the paths.json install.sh writes, with CORE = the exported tree
        conf, state = os.path.join(self.home, '.config', 'avalon'), os.path.join(root, 'state')
        os.makedirs(conf)
        with open(os.path.join(conf, 'paths.json'), 'w') as f:
            json.dump({'ROOT': root, 'CORE': self.tree, 'STATE': state, 'WORKTREES': root + '/worktrees', 'EDITION': 'public'}, f)
        self.addCleanup(shutil.rmtree, conf)
        self.addCleanup(shutil.rmtree, root, True)
        tasks = os.path.join(self.tree, 'backlog')
        os.makedirs(tasks)
        self.addCleanup(shutil.rmtree, tasks)
        with open(os.path.join(tasks, 'tasks.json'), 'w') as f:
            json.dump({'tasks': []}, f)
        return state, lambda: {paths.LOCAL_TOKEN_HEADER: Path(state, 'local-token').read_text(encoding='utf-8').strip()}

    def fake_systemctl(self, script):
        fake = tempfile.mkdtemp(dir=self.tmp)
        with open(os.path.join(fake, 'systemctl'), 'w') as f:
            f.write(script)
        os.chmod(f.name, 0o755)
        return fake

    def test_installed_site(self):
        folder, token = self.install()
        jobs = [r[1] for r in schedules.PUBLIC_SCHEDULES]       # what install.sh creates (tests/test_plugins.py compares the two)
        systemctl = f'''import json, sys
units = [u for u in sys.argv[1:] if u.endswith(('.timer', '.service'))]
if 'list-timers' in sys.argv:
    print(json.dumps([{{'unit': u}} for u in {[u for u in jobs if u.endswith('.timer')]!r}] if '--user' in sys.argv else []))
elif 'show' in sys.argv:
    print('\\n\\n'.join(f'Id={{u}}\\nResult=success\\n' + ('LoadState=loaded\\nActiveState=active' if u in {jobs!r} else 'LoadState=not-found\\nActiveState=inactive') for u in units))
'''
        fake = self.fake_systemctl(f'#!{sys.executable}\n{systemctl}')
        get = self.run_site('installed-site', token, BOOT_NO_PROC='1', PATH=fake + os.pathsep + self.env['PATH'])
        state = self.check_pages(get)
        self.assertEqual([r['unit'] for r in state['schedules']], jobs)     # a fresh install shows the jobs it created and no others
        self.assertFalse([i['text'] for i in state['issues'] if 'Scheduled job' in i['text']])
        self.assertEqual((state['host']['mem_avail'], state['host']['uptime_days']), (None, None))
        self.assertNotIn('Less than 1 GB of free memory', [i['text'] for i in state['issues']])
        code, _, body = get('/api/quest-board')         # before the first scheduler tick: an empty board, not an error
        self.assertEqual(code, 200, body)
        board = json.loads(body)
        _, schema_bytes = self.files['orchestration/specs/quest-board.schema.json']
        schema = json.loads(schema_bytes)
        self.assertEqual(validate(board, schema), [])
        self.assertTrue(all(not cards for cards in board['lanes'].values()))
        self.assertEqual(board['updated_at'], int(self.env['BOOT_NOW']))
        self.assertFalse(os.path.exists(os.path.join(folder, 'quest-board.json')))
        demo = os.path.join(self.tmp, 'demo-cards')      # then a board with cards, as the scheduler publishes it
        subprocess.run([sys.executable, 'orchestration/demo.py', 'seed', demo, '--now', 'now'], cwd=self.tree, env=self.env, check=True, capture_output=True)
        shutil.copy(os.path.join(demo, 'root', 'core', 'backlog', 'tasks.json'), os.path.join(self.tree, 'backlog'))
        self.assertEqual(get('/api/quest-board')[0], 503)       # tasks but no board yet: say so
        shutil.copy(os.path.join(demo, 'state', 'quest-board.json'), folder)
        card = json.loads(get('/api/quest-board')[2])['lanes']['queued'][0]['id']
        self.assertEqual(get('/api/quest/' + card)[0], 200)
        self.assertNotIn('Traceback', self.output())

    def test_installed_site_rejects_vault_actions_for_signed_in_owner(self):
        self.install()
        owner = 'p' * 32
        request = self.run_site('installed-site-owner', AVALON_TEST_OWNER=owner)
        for action in ('put', 'rollback', 'meta', 'remove'):
            code, _, body = request('/api/action', body=json.dumps({'action': 'vault.' + action}),
                                    extra_headers={'X-Avalon-Test': owner})
            self.assertEqual((code, body), (404, 'not available in this edition'), action)
        self.assertNotIn('Traceback', self.output())
        self.assertEqual(Path(self.log).read_text(encoding='utf-8'), '', 'opened files outside the exported tree')

    def test_avalon_open_signs_a_browser_in(self):
        folder, token = self.install()
        request = self.run_site('installed-site-browser')

        def avalon_open(*args):
            run = ['orchestration/avalon_cli.py']
            if request.pipes:                           # no TCP here: the command cannot ask the running site
                run = ['-c', 'import sys; sys.path.insert(0, "orchestration"); import avalon_cli as a; a._site_can_open = lambda p: True; sys.exit(a.main())']
            r = subprocess.run([sys.executable, *run, 'open', *args], cwd=self.tree, env=self.env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        code, _, page = request('/quests', extra_headers={'Accept': 'text/html'})
        self.assertEqual((code, 'avalon open' in page), (401, True))
        self.assertIn(f'avalon open --port {request.port}<', page)
        shown = avalon_open('--port', str(request.port))
        self.assertTrue(shown.startswith(f'http://127.0.0.1:{request.port}/open?code='), shown)
        code, head, _ = request(shown.split()[0].partition(f':{request.port}')[2])
        self.assertEqual((code, head['Location']), (303, '/quests'))
        cookie = {'Cookie': head['Set-Cookie'].partition(';')[0]}
        self.assertIn('AVALON', request('/quests', extra_headers=cookie)[2])
        self.assertTrue(json.loads(request('/api/me', extra_headers=cookie)[2])['can_write'])
        press = json.dumps({'auto': True})
        self.assertEqual(request('/api/quest-matrix/auto', body=press, extra_headers=cookie)[0], 200)
        self.assertEqual(request('/api/quest-matrix/auto', body=press, extra_headers={**cookie, 'Origin': 'http://evil.example'})[0], 403)
        avalon_open('--revoke')
        self.assertEqual(request('/api/me', extra_headers=cookie)[0], 401)
        self.assertNotIn(token()[paths.LOCAL_TOKEN_HEADER], shown + page + self.output() + Path(folder, 'browser-sessions.json').read_text())
        self.assertNotIn('Traceback', self.output())

    def test_background_sweep_on_the_default_port(self):
        self.install()
        fake = self.fake_systemctl('#!/bin/sh\nexit 1\n')       # the sweep asks systemctl about this machine's services
        r = subprocess.run([sys.executable, '-c', SWEEP], cwd=self.tree, capture_output=True, text=True, timeout=300,
                           env=dict(self.env, PATH=fake + os.pathsep + self.env['PATH'], BOOT_NO_PROC='1'))
        self.assertEqual((r.returncode, r.stdout.strip().splitlines()[-1:]), (0, ['two rounds done']), r.stderr)
        self.assertNotIn('Traceback', r.stdout + r.stderr)
        self.assertEqual(Path(self.log).read_text(encoding='utf-8'), '', 'opened files outside the exported tree')


if __name__ == '__main__':
    unittest.main()

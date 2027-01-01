"""avalon update that does not end the normal way (Ctrl-C, closed terminal, full disk, killed) or runs behind a proxy:
the old version comes back, whole, and the next run says the truth."""
import _util  # noqa: F401
import errno, fcntl, http.server, json, os, select, signal, subprocess, sys, threading, unittest
from unittest.mock import patch

import avalon_update as au
import paths
from test_avalon_update import REL, Base, fake_github, sh

RUN = '''import sys; sys.path[:0] = {path!r}
import avalon_update as au, time
def slow(core):
    print("checking", flush=True); time.sleep(30); return True, "ok"
health = {health}
sys.exit(au.main(["--yes", "--to", "v0.2.0"], core={core!r}, config="/nonexistent", doctor=lambda c: (True, "ok"), health=health,
                 fetch=lambda u: [{{"tag_name": "v0.2.0", "body": ""}}]))'''


class Stopped(Base):
    ok = staticmethod(lambda core: (True, 'fake ok'))

    def update(self):
        return self.run_main(['--yes'], fetch=fake_github(REL), doctor=self.ok, health=self.ok)

    def run_update(self, health):
        p = subprocess.Popen([sys.executable, '-c', RUN.format(path=sys.path[:6], core=self.core, health=health)], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, env=dict(os.environ, AVALON_GITHUB_REPO='example/avalon'))
        self.addCleanup(p.stdout.close)
        return p

    def start(self):
        p = self.run_update('slow')
        for line in p.stdout:
            if line.startswith('checking'):
                break
        self.assertEqual(self.version(), 'v0.1.0')         # the scheduler and the site never see a version that is still being checked
        return p

    def release(self, **files):
        """v0.2.0 again, with more files (a_b__c = a/b.c)."""
        for name, text in files.items():
            path = os.path.join(self.origin, name.replace('__', '.').replace('_', '/'))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                f.write(text)
        sh(self.origin, 'git', 'add', '-A'), sh(self.origin, 'git', 'commit', '-q', '--allow-empty', '-m', 'more'), sh(self.origin, 'git', 'tag', '-f', 'v0.2.0')
        sh(self.core, 'git', 'tag', '-d', 'v0.2.0')

    def assertOld(self, out=''):
        self.assertEqual((self.version(), sh(self.core, 'git', 'describe', '--tags'), sh(self.core, 'git', 'branch', '--show-current'),
                          sh(self.core, 'git', 'status', '--porcelain')), ('v0.1.0', 'v0.1.0', 'main', ''), out)
        self.assertEqual(sh(self.core, 'git', 'worktree', 'list').count('\n'), 0)
        self.assertFalse(os.path.exists(self.core + '/.git/avalon-update'))

    def fifo(self, name):
        path = os.path.join(self.tmp, name)
        os.mkfifo(path)
        return path

    def hook(self, body):
        """A git hook that runs at the end of the switch, when git has moved HEAD but has not ended. Not in the folder of the check."""
        path = os.path.join(self.core, '.git', 'hooks', 'post-checkout')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(f'#!/bin/sh\n[ "$(pwd -P)" = "{os.path.realpath(self.core)}" ] || exit 0\n{body}\n')
        os.chmod(path, 0o755)

    def test_ctrl_c_and_closed_terminal_bring_the_old_version_back(self):
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            with self.subTest(sig=sig.name):
                p = self.start()
                p.send_signal(sig), p.send_signal(sig)      # twice: an impatient owner does not stop the way back
                out = p.stdout.read()
                self.assertNotEqual(p.wait(timeout=20), 0)
                self.assertEqual(self.version(), 'v0.1.0', out)
                self.assertOld(out)
                self.assertNotIn('Traceback', out)

    def test_stopped_during_the_switch(self):
        self.release(NEW='x', dir_new='x')
        self.hook('kill -HUP $(ps -o ppid= -p $PPID); while kill -0 $PPID 2>/dev/null; do sleep 0.05; done')     # ends with its git
        p = self.run_update('lambda c: (True, "ok")')
        out = p.stdout.read()
        self.assertEqual(p.wait(timeout=20), 1)
        self.assertIn('rolled back to v0.1.0', out)
        self.assertOld(out)

    def test_git_that_outlives_a_killed_update_keeps_the_locks(self):
        at, go = self.fifo('at'), self.fifo('go')
        self.hook(f'echo x > {at}; read _ < {go}')
        p = self.run_update('lambda c: (True, "ok")')
        with open(at) as f:
            f.read()                                        # git is in the middle of the switch
        p.kill(), p.wait(timeout=20)
        self.assertEqual(self.run_main(['--check'], fetch=fake_github(REL)), (1, au.BUSY + '\n'))
        with open(os.path.join(paths.STATE, 'scheduler.lock'), 'a') as f:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with open(go, 'w') as g:
                g.write('x\n')
            fcntl.flock(f, fcntl.LOCK_EX)                   # git has ended
        with open(self.core + '/.git/avalon-update.lock') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
        self.assertEqual(sh(self.core, 'git', 'describe', '--tags'), 'v0.2.0')
        rc, out = self.run_main(['--check'], fetch=fake_github(REL))
        self.assertIn('newer: v0.2.0', out)
        self.assertOld(out)

    def test_site_under_test_ends_with_a_killed_update(self):
        up = self.fifo('up')
        self.release(**{'hub-web_server__py': f'import time\nf = open({up!r}, "w"); print("up", file=f, flush=True); time.sleep(300)\n'})
        p = self.run_update('au.health_check')
        with open(up) as f:
            self.assertEqual(f.readline(), 'up\n')
            p.kill(), p.wait(timeout=20)
            self.assertTrue(select.select([f], [], [], 20)[0], 'the site still runs')
            self.assertEqual(f.read(), '')                  # its end is closed: it is gone
        self.run_main(['--check'], fetch=fake_github(REL))
        self.assertOld()

    def test_card_added_during_the_check_stays(self):
        os.makedirs(self.core + '/backlog')
        tasks = self.core + '/backlog/tasks.json'
        def add(ok):
            def health(core):
                with open(tasks, 'w') as f:
                    f.write('new card')
                return ok, 'checked'
            return health
        with open(tasks, 'w') as f:
            f.write('[]')
        sh(self.core, 'git', 'add', '-f', 'backlog/tasks.json'), sh(self.core, 'git', 'commit', '-qm', 'tasks')
        sh(self.core, 'git', 'push', '-q', '-f', 'origin', 'HEAD:refs/heads/old')
        sh(self.origin, 'git', 'reset', '-q', '--hard', 'old')
        old = sh(self.core, 'git', 'rev-parse', 'HEAD')
        for text, ok, want in (('[]', False, 'v0.1.0'), ('[]', True, 'v0.2.0'), ('[1]', True, 'v0.1.0')):   # last: the release changes it too
            with self.subTest(text=text, ok=ok):
                self.release(VERSION='v0.2.0', backlog_tasks__json=text)
                sh(self.core, 'git', 'reset', '-q', '--hard', old)
                rc, out = self.run_main(['--yes'], fetch=fake_github(REL), doctor=self.ok, health=add(ok))
                self.assertEqual((self.version(), rc), (want, int(want == 'v0.1.0')), out)
                with open(tasks) as f:
                    self.assertEqual(f.read(), 'new card')

    def test_commit_made_during_the_check_stays(self):
        def health(core):
            sh(self.core, 'git', 'commit', '-q', '--allow-empty', '-m', 'mine')
            return True, 'ok'
        self.assertFalse(au.update(self.core, 'v0.2.0', say=lambda m: None, doctor=self.ok, health=health))
        self.assertEqual(sh(self.core, 'git', 'log', '-1', '--format=%s'), 'mine')

    def test_check_that_overlaps_an_update(self):
        started = []
        def fetch(url):                                     # the update starts while --check reads the list
            started.append(self.start())
            return [dict(r) for r in REL]
        self.assertEqual(self.run_main(['--check'], fetch=fetch), (1, au.BUSY + '\n'))
        started[0].terminate(), started[0].stdout.read(), started[0].wait(timeout=20)

    def test_killed_update_is_undone_by_the_next_run(self):
        p = self.start()
        p.kill(), p.wait(timeout=20)
        rc, out = self.run_main(['--check'], fetch=fake_github(REL))
        self.assertEqual((rc, self.version()), (0, 'v0.1.0'))
        self.assertIn('did not finish', out)
        self.assertIn('newer: v0.2.0', out)                # was: up to date (v0.2.0), a version nobody checked
        self.assertEqual((self.update()[0], self.version()), (0, 'v0.2.0'))

    def test_folder_moved_on_after_a_kill_stays(self):
        p = self.start()
        p.kill(), p.wait(timeout=20)
        sh(self.core, 'git', 'commit', '-q', '--allow-empty', '-m', 'mine')
        head = sh(self.core, 'git', 'rev-parse', 'HEAD')
        _, out = self.run_main(['--check'], fetch=fake_github(REL))
        self.assertEqual(sh(self.core, 'git', 'rev-parse', 'HEAD'), head, out)

    def test_second_run_during_the_check_does_not_call_it_up_to_date(self):
        p = self.start()
        rc, out = self.run_main(['--check'], fetch=fake_github(REL))
        p.terminate(), p.stdout.read(), p.wait(timeout=20)
        self.assertEqual((rc, out.strip(), self.version()), (1, au.BUSY, 'v0.1.0'))

    def test_exception_in_a_check(self):
        with self.assertRaises(ZeroDivisionError):
            au.update(self.core, 'v0.2.0', say=lambda m: None, doctor=self.ok, health=lambda c: 1 / 0)
        self.assertEqual((self.version(), sh(self.core, 'git', 'status', '--porcelain')), ('v0.1.0', ''))

    def test_switch_that_breaks_half_way(self):
        self.release(NEW='x')
        real, full = au.git, []
        def full_disk(core, *args, **kw):                   # writes one file, then no space is left, and it stays so
            if full and args[0] != 'rev-parse' and kw.get('check', True):
                raise RuntimeError(f'git {args[0]}: No space left on device')
            if args[0] == 'checkout' and 'v0.2.0' in args:
                for cut in ('VERSION', 'NEW', '.git/index.lock'):
                    open(os.path.join(core, cut), 'w').close()
                full.append(1)
                raise RuntimeError('git checkout: No space left on device')
            return real(core, *args, **kw)
        with patch.object(au, 'git', full_disk):
            rc, out = self.update()
        self.assertEqual(rc, 1)
        self.assertIn('No space left', out)
        self.assertOld(out)
        self.assertEqual((self.update()[0], self.version()), (0, 'v0.2.0'))      # nothing left behind that blocks the next one

    def test_disk_that_stays_full_is_finished_by_the_next_run(self):
        self.release(VERSION='v0.1.1', A_old='old')
        old = sh(self.origin, 'git', 'rev-parse', 'HEAD')
        sh(self.core, 'git', 'fetch', '-q', '--tags')
        sh(self.origin, 'git', 'rm', '-q', 'A/old'), self.release(VERSION='v0.2.0')
        for moved in (False, True):                         # git stopped among the files, or its switch was whole
            with self.subTest(moved=moved):
                sh(self.core, 'git', 'reset', '-q', '--hard', old)
                with open(self.core + '/VERSION') as f:
                    before = f.read()
                real, mkdir = au.git, os.makedirs
                def git(core, *args, **kw):
                    if args[0] == 'update-ref':
                        raise RuntimeError('git update-ref:\nNo space left on device')
                    if args[0] == 'checkout' and not moved:
                        open(core + '/VERSION', 'w').close(), os.remove(core + '/A/old'), os.rmdir(core + '/A')
                    elif args[0] == 'checkout':
                        real(core, *args, **kw)
                    if args[0] == 'checkout':
                        raise RuntimeError('git checkout: No space left on device')
                    return real(core, *args, **kw)
                def makedirs(path, *args, **kw):
                    if path == self.core + '/A':
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    return mkdir(path, *args, **kw)
                with patch.object(au, 'git', git), patch.object(os, 'makedirs', makedirs):
                    for run in (self.update, lambda: self.run_main(['--check'], fetch=fake_github(REL))):    # the second: still no room
                        rc, out = run()
                        self.assertEqual((rc, out.count('not back yet'), 'rolled back' in out), (1, 1, False), out)
                        self.assertIn('No space left on device); make room', out.splitlines()[-1])
                        self.assertTrue(os.path.exists(self.core + '/.git/' + au.MARK))
                        if not moved:
                            with open(self.core + '/VERSION') as f:
                                self.assertEqual(f.read(), before)       # the cut file is back, though A comes before it
                rc, out = self.run_main(['--check'], fetch=fake_github(REL))
                self.assertIn('rolled back', out)
                self.assertEqual((rc, sh(self.core, 'git', 'rev-parse', 'HEAD'), sh(self.core, 'git', 'status', '--porcelain')), (0, old, ''), out)
                self.assertFalse(os.path.exists(self.core + '/.git/' + au.MARK))

    def test_no_tick_starts_while_the_version_may_be_taken_back(self):
        def health(core):
            with open(os.path.join(paths.STATE, 'scheduler.lock'), 'a') as f, self.assertRaises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)      # what scheduler.tick does first
            return True, 'ok'
        self.assertTrue(au.update(self.core, 'v0.2.0', say=lambda m: None, doctor=self.ok, health=health))

    def test_a_tick_that_runs_ends_first(self):
        os.makedirs(paths.STATE, exist_ok=True)
        tick, said = open(os.path.join(paths.STATE, 'scheduler.lock'), 'a'), []
        self.addCleanup(tick.close)
        fcntl.flock(tick, fcntl.LOCK_EX)
        def say(msg):
            said.append(msg)
            if msg.startswith('waiting'):
                self.assertEqual(self.version(), 'v0.1.0')
                sh(self.core, 'git', 'reset', '-q', '--hard', 'v0.1.1')       # the tick's last act: a merge
                tick.close()
        self.assertFalse(au.update(self.core, 'v0.2.0', say=say, doctor=self.ok, health=lambda c: (False, 'bad')))
        self.assertEqual((said[0][:7], self.version()), ('waiting', 'v0.1.1'))      # back to what the tick left, not to before it

    def test_success_says_how_to_restart_the_site(self):
        for platform, want in (('linux', 'try-restart avalon-site.service'), ('darwin', 'kickstart -k gui/')):
            sh(self.core, 'git', 'reset', '-q', '--hard', 'v0.1.0')
            with patch.object(sys, 'platform', platform):
                rc, out = self.update()
            self.assertEqual((rc, want in out), (0, True), out)

    def test_network_answers_with_a_page_and_no_terminal(self):
        for page in ('<html>sign in</html>', '{"message": "sign in"}'):
            rc, out = self.run_main(['--check'], fetch=lambda u: json.loads(page))
            self.assertEqual((rc, 'nothing changed' in out), (1, True))
        with patch('builtins.input', side_effect=EOFError):
            rc, out = self.run_main([], fetch=fake_github(REL))
        self.assertEqual((rc, '--yes' in out, self.version()), (1, True, 'v0.1.0'))
        sh(self.core, 'git', 'remote', 'set-url', 'origin', self.tmp + '/gone')
        rc, out = self.run_main(['--yes'], fetch=fake_github(REL))
        self.assertEqual((rc, 'git fetch' in out, self.version()), (1, True, 'v0.1.0'))


class Proxy(Base):
    def test_health_check_does_not_ask_the_proxy(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(self.server.code), self.end_headers()
            def log_message(self, *a): pass
        proxy = http.server.HTTPServer(('127.0.0.1', 0), H)
        self.addCleanup(proxy.server_close), self.addCleanup(proxy.shutdown)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        os.makedirs(os.path.join(self.core, 'hub-web'))
        server = os.path.join(self.core, 'hub-web', 'server.py')
        env = {'http_proxy': f'http://127.0.0.1:{proxy.server_port}', 'no_proxy': '', 'NO_PROXY': ''}
        for proxy.code, body, want in ((503, 'import http.server as h, os\nclass H(h.BaseHTTPRequestHandler):\n'
                                             '    def do_GET(self): self.send_response(401); self.end_headers()\n'
                                             "h.HTTPServer(('127.0.0.1', int(os.environ['HUB_WEB_PORT'])), H).serve_forever()\n", True),
                                       (403, 'raise SystemExit(3)\n', False)):       # a broken site, and a proxy that answers for it
            with self.subTest(proxy=proxy.code), patch.dict(os.environ, env):
                with open(server, 'w') as f:
                    f.write(body)
                ok, msg = au.health_check(self.core)
                self.assertEqual(ok, want, msg)


if __name__ == '__main__':
    unittest.main()

"""Actions after the merge and the live URL check: orchestration/post_merge.py, the scheduler's post step, `live` in the deploy check."""
import _util  # noqa: F401  replaces HOME first
import http.client, http.server, json, os, shutil, subprocess, tempfile, threading, unittest
from unittest import mock

import deploy_guard as dg
import paths
import post_merge as pm
import quest_runner as qr
import scheduler
from test_quest_runner import Base, CONTRACT, NOW, WT, task


class Validate(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        os.makedirs(f'{self.repo}/host/systemd-user')
        os.makedirs(f'{self.repo}/scripts')
        for f in ('host/systemd-user/good.timer', 'host/systemd-user/good.service', 'host/systemd-user/half.timer', 'scripts/once.sh', 'scripts/loose.sh'):
            open(f'{self.repo}/{f}', 'w').write('#\n')
        g = lambda *a: subprocess.run(['git', '-C', self.repo, *a], capture_output=True, check=True)
        g('init', '-q'); g('add', 'scripts/once.sh')

    def bad(self, **c):
        return pm.validate(c, self.repo)

    def test_accepts_whitelisted(self):
        self.assertEqual(self.bad(post_merge=[{'action': 'install_user_timer', 'name': 'good'},
                                              {'action': 'run_once', 'argv': ['scripts/once.sh', '--x']}],
                                  live_checks=[{'path': '/tasks', 'status': 302, 'location': '/quests'}]), [])

    def test_rejects(self):
        for c in ({'post_merge': [{'action': 'shell', 'cmd': 'rm -rf /'}]},
                  {'post_merge': [{'action': 'install_user_timer', 'name': 'a/b'}]},
                  {'post_merge': [{'action': 'install_user_timer', 'name': '..'}]},
                  {'post_merge': [{'action': 'install_user_timer', 'name': 'missing'}]},
                  {'post_merge': [{'action': 'install_user_timer', 'name': 'half'}]},
                  {'post_merge': [{'action': 'install_user_timer', 'name': 'good', 'extra': 1}]},
                  {'post_merge': [{'action': 'run_once', 'argv': ['/bin/sh', 'x']}]},
                  {'post_merge': [{'action': 'run_once', 'argv': ['../outside.sh']}]},
                  {'post_merge': [{'action': 'run_once', 'argv': ['scripts/loose.sh']}]},       # not tracked by git
                  {'post_merge': [{'action': 'run_once', 'argv': ['env', 'scripts/once.sh']}]},   # not a tracked script of the repository
                  {'live_checks': [{'path': 'http://example.com/', 'status': 200}]},
                  {'live_checks': [{'path': '/x', 'status': '200'}]},
                  {'live_checks': [{'path': '/x', 'status': 200, 'follow': True}]}):
            self.assertTrue(self.bad(**c), c)


class Apply(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        os.makedirs(f'{self.repo}/host/systemd-user')
        os.makedirs(f'{self.repo}/bin')
        for s in ('timer', 'service'):
            open(f'{self.repo}/host/systemd-user/nightly-x.{s}', 'w').write(s)
        self.log = f'{self.repo}/calls'
        with open(f'{self.repo}/bin/systemctl', 'w') as f:     # fake systemctl: records the arguments and whether the files were already copied
            f.write(f'#!/bin/sh\necho "$* $(ls $HOME/.config/systemd/user 2>/dev/null | tr "\\n" " ")" >> {self.log}\n')
        os.chmod(f'{self.repo}/bin/systemctl', 0o755)
        p = mock.patch.dict(os.environ, PATH=f'{self.repo}/bin:' + os.environ['PATH'])
        p.start(); self.addCleanup(p.stop)
        shutil.rmtree(os.path.expanduser('~/.config/systemd'), ignore_errors=True)

    def calls(self):
        return open(self.log).read().splitlines() if os.path.exists(self.log) else []

    def test_install_user_timer_copies_reloads_enables_and_undo_disables(self):
        out = []
        rc = pm.apply({'post_merge': [{'action': 'install_user_timer', 'name': 'nightly-x'}]}, self.repo, out.append)
        self.assertEqual(rc, 0)
        self.assertEqual([e[:2] for e in pm.installed('\n'.join(out))], [['nightly-x', 'new']])
        c = self.calls()
        self.assertEqual([l.split(' nightly-x.service')[0] for l in c], ['--user daemon-reload', '--user enable --now nightly-x.timer'])
        self.assertIn('nightly-x.timer', c[0])                         # copied before daemon-reload
        pm.undo(['nightly-x'])
        self.assertIn('--user disable --now nightly-x.timer', self.calls()[2])
        self.assertFalse(os.listdir(os.path.expanduser('~/.config/systemd/user')))

    def test_reinstall_over_existing_enabled_timer_restores_it_on_undo(self):
        d = os.path.expanduser('~/.config/systemd/user')
        os.makedirs(d)
        for s in ('timer', 'service'):
            open(f'{d}/nightly-x.{s}', 'w').write('old ' + s)
        out = []
        self.assertEqual(pm.apply({'post_merge': TIMER}, self.repo, out.append), 0)
        self.assertEqual(open(f'{d}/nightly-x.timer').read(), 'timer')
        self.assertEqual([e[:2] for e in pm.installed('\n'.join(out))], [['nightly-x', 'enabled']])   # the fake systemctl is-enabled returns 0
        pm.undo(pm.installed('\n'.join(out)))
        self.assertEqual(open(f'{d}/nightly-x.timer').read(), 'old timer')            # the original timer is still there
        self.assertEqual(open(f'{d}/nightly-x.service').read(), 'old service')
        c = [l.split(' nightly-x')[0] for l in self.calls()]
        self.assertFalse(any('disable' in l for l in c))
        self.assertEqual(c[-2:], ['--user daemon-reload', '--user restart'])

    def test_two_installs_over_enabled_timer_both_undone_in_any_order_restore_original(self):
        d = os.path.expanduser('~/.config/systemd/user')
        for order in ((0, 1), (1, 0)):
            shutil.rmtree(d, ignore_errors=True); shutil.rmtree(pm._backup_dir(), ignore_errors=True)
            os.makedirs(d)
            for s in ('timer', 'service'):
                open(f'{d}/nightly-x.{s}', 'w').write('old ' + s)
            logs = []
            for v in ('A', 'B'):                                    # two cards install the same timer, which was enabled before
                for s in ('timer', 'service'):
                    open(f'{self.repo}/host/systemd-user/nightly-x.{s}', 'w').write(v + s)
                out = []
                self.assertEqual(pm.apply({'post_merge': TIMER}, self.repo, out.append), 0)
                logs.append(pm.installed('\n'.join(out)))
            self.assertEqual(open(f'{d}/nightly-x.timer').read(), 'Btimer')
            notes = pm.undo(logs[order[0]]) + pm.undo(logs[order[1]])
            self.assertEqual(open(f'{d}/nightly-x.timer').read(), 'old timer', order)
            self.assertEqual(open(f'{d}/nightly-x.service').read(), 'old service', order)
            self.assertFalse(any('missing' in n for n in notes), notes)
            self.assertEqual(self.calls()[-1].split(' nightly-x')[0], '--user restart')   # it was enabled before: it stays enabled after the reload

    def test_install_user_service_enables_service_and_undo_restores_backup(self):
        open(f'{self.repo}/host/systemd-user/obs-x.service', 'w').write('new svc')
        self.assertEqual(pm.validate({'post_merge': [{'action': 'install_user_service', 'name': 'obs-x'}]}, self.repo), [])
        self.assertTrue(pm.validate({'post_merge': [{'action': 'install_user_service', 'name': 'nightly-x'}]}, self.repo))  # has a .timer
        self.assertTrue(pm.validate({'post_merge': [{'action': 'install_user_service', 'name': 'nope'}]}, self.repo))
        d = os.path.expanduser('~/.config/systemd/user')
        for prior in ('new', 'enabled'):
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            if prior == 'enabled':
                open(f'{d}/obs-x.service', 'w').write('old svc')
            out = []
            self.assertEqual(pm.apply({'post_merge': [{'action': 'install_user_service', 'name': 'obs-x'}]}, self.repo, out.append), 0)
            got = pm.installed('\n'.join(out))
            self.assertEqual([e[:2] + e[3:] for e in got], [['obs-x', prior, 'service']])
            self.assertEqual(open(f'{d}/obs-x.service').read(), 'new svc')
            self.assertFalse(os.path.exists(f'{d}/obs-x.timer'))
            self.assertIn('--user enable --now obs-x.service', self.calls()[-1])
            notes = pm.undo(got)
            c = [l.split(' obs-x.service')[0] + (' obs-x.service' if ' obs-x.service' in l else '') for l in self.calls()]
            if prior == 'new':
                self.assertFalse(os.listdir(d))
                self.assertIn('--user disable --now obs-x.service', c[-2:][0])
            else:
                self.assertEqual(open(f'{d}/obs-x.service').read(), 'old svc')
                self.assertEqual(c[-1], '--user restart obs-x.service')
            self.assertFalse(any('missing' in n for n in notes), notes)

    def test_shape_only_validate_accepts_files_added_later_and_apply_fails_clearly(self):
        c = {'post_merge': [{'action': 'install_user_timer', 'name': 'later-x'}, {'action': 'run_once', 'argv': ['scripts/later.sh']}]}
        self.assertTrue(pm.validate(c, self.repo))
        self.assertEqual(pm.validate(c, self.repo, check_files=False), [])
        self.assertTrue(pm.validate({'post_merge': [{'action': 'install_user_timer', 'name': 'a/b'}]}, self.repo, check_files=False))
        out = []
        self.assertEqual(pm.apply(c, self.repo, out.append), 1)
        self.assertIn('must exist after merge', out[-1])
        self.assertEqual(self.calls(), [])

    def test_shape_only_accepts_root_script_added_later(self):
        c = {'post_merge': [{'action': 'run_once', 'argv': ['./later.sh']}]}
        self.assertEqual(pm.validate(c, self.repo, check_files=False), [])
        self.assertTrue(pm.validate({'post_merge': [{'action': 'run_once', 'argv': ['env', 'x']}]}, self.repo, check_files=False))
        self.assertTrue(pm.validate(c, self.repo))
        self.assertTrue(pm.validate({'post_merge': [{'action': 'run_once', 'argv': ['../x.sh']}]}, self.repo, check_files=False))
        out = []
        self.assertEqual(pm.apply(c, self.repo, out.append), 1)
        self.assertIn('must exist after merge', out[-1])

    def test_run_once_failure_stops(self):
        open(f'{self.repo}/fail.sh', 'w').write('#!/bin/sh\nexit 3\n')
        os.chmod(f'{self.repo}/fail.sh', 0o755)
        out = []
        self.assertEqual(pm.apply({'post_merge': [{'action': 'run_once', 'argv': ['./fail.sh']},
                                                  {'action': 'install_user_timer', 'name': 'nightly-x'}]}, self.repo, out.append), 1)
        self.assertIn('exited 3', out[-1])
        self.assertEqual(self.calls(), [])

    def test_run_once_uses_repo_file_not_path_command(self):
        open(f'{self.repo}/env', 'w').write(f'#!/bin/sh\necho "$@" >> {self.log}\n')
        os.chmod(f'{self.repo}/env', 0o755)
        subprocess.run(['git', '-C', self.repo, 'init', '-q'], check=True)
        subprocess.run(['git', '-C', self.repo, 'add', 'env'], check=True)
        c = {'post_merge': [{'action': 'run_once', 'argv': ['env', 'sh', '-c', 'echo x']}]}
        self.assertEqual(pm.validate(c, self.repo), [])
        self.assertEqual(pm.apply(c, self.repo, lambda s: None), 0)
        self.assertEqual(self.calls(), ['sh -c echo x'])

    def test_validate_rejects_dotdot_and_outside_symlink(self):
        os.symlink('/bin/sh', f'{self.repo}/lnk')
        subprocess.run(['git', '-C', self.repo, 'init', '-q'], check=True)
        subprocess.run(['git', '-C', self.repo, 'add', 'lnk'], check=True)
        for p in ('../x', 'lnk'):
            self.assertTrue(pm.validate({'post_merge': [{'action': 'run_once', 'argv': [p]}]}, self.repo), p)


class Live(unittest.TestCase):
    def setUp(self):
        paths.local_token(create=True)    # live() calls the local site with a token; when this file runs alone, the test HOME has no such file yet

    def serve(self, status, loc=None):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                loc and self.send_header('Location', loc)
                self.end_headers()
            log_message = lambda *a: None
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    CHECK = [{'path': '/tasks', 'status': 302, 'location': '/quests'}]

    def test_redirect_passes_and_200_fails(self):
        self.assertEqual(pm.live(self.CHECK, self.serve(302, '/quests')), [])
        port = self.serve(302, '/x')
        with mock.patch.object(http.client.HTTPResponse, 'getheader', return_value=f'http://127.0.0.1:{port}/quests'):
            self.assertEqual(pm.live(self.CHECK, port), [])
        self.assertTrue(pm.live(self.CHECK, self.serve(302, 'https://example.com/quests')))   # another domain does not count
        self.assertTrue(pm.live(self.CHECK, self.serve(302, '/elsewhere')))
        self.assertIn('answered 200', pm.live(self.CHECK, self.serve(200))[0])


class Guard(unittest.TestCase):
    def test_live_regression_even_if_failing_at_baseline(self):
        self.assertTrue(dg.decide(True, ['live'], {'live': (False, 'x')}, ['live'])[0])
        self.assertFalse(dg.decide(True, ['site'], {'site': (False, 'x')})[0])

    def test_wanted_checks_unchanged_without_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('DEPLOY_LIVE_CHECKS', None); os.environ.pop('DEPLOY_CHECKS', None)
            self.assertEqual(dg.wanted_checks(), dg.DEFAULT_CHECKS)
            os.environ['DEPLOY_LIVE_CHECKS'] = ''
            self.assertEqual(dg.wanted_checks(), dg.DEFAULT_CHECKS)
            os.environ['DEPLOY_LIVE_CHECKS'] = '[]'
            self.assertEqual(dg.wanted_checks(), dg.DEFAULT_CHECKS + ('live',))

    def test_deploy_rollback_verify_drops_live_checks(self):
        sh = open(f'{_util.CORE}/hub-web/deploy.sh').read()
        self.assertIn('restart_and_wait && DEPLOY_LIVE_CHECKS= $GUARD verify "$base" 1', sh)


TIMER = [{'action': 'install_user_timer', 'name': 'nightly-x'}]


class Runner(Base):
    def to_verify(self, t, files=('orchestration/foo.py',)):
        self.built()
        self.set_state(step='merge', wt=WT, files=list(files))
        self.step(t)
        self.finish('t1', 0, 'OK')
        return self.step(t)

    def test_live_gate_refuses_bad_fields(self):
        why = scheduler.live_gate(task(contract=dict(CONTRACT, post_merge=[{'action': 'shell'}])), self.cfg, 0, set())
        self.assertIn('post-merge contract rejected', why)
        self.assertIsNone(scheduler.live_gate(task(), self.cfg, 0, set()))

    def test_post_failure_reverts_parks_and_disables_timer(self):
        t = task(contract=dict(CONTRACT, post_merge=TIMER))
        self.assertEqual(self.to_verify(t)['step'], 'post')
        a = self.step(t)
        self.assertEqual(a['action'], 'post')
        self.assertIn('orchestration/post_merge.py apply', self.launches[-1]['sh'])
        self.finish('t1', 1, 'installed: nightly-x\nFAILED: RuntimeError: run_once x exited 1\n')
        with mock.patch.object(pm, 'undo', return_value=['removed timer nightly-x']) as undo:
            a = self.step(t)
        undo.assert_called_once_with([['nightly-x', 'new']])
        self.assertTrue(a['rolled_back'])
        self.assertIn(['git', '-C', qr.MAIN, 'revert', '--no-edit', '-m', '1', '2226035'], self.cmds)
        self.assertIn('cannot be undone', a['reason'])

    def test_post_success_then_live_checks_without_deploy(self):
        t = task(contract=dict(CONTRACT, post_merge=TIMER, live_checks=[{'path': '/tasks', 'status': 302}]))
        self.to_verify(t); self.step(t)
        self.finish('t1', 0, 'installed: nightly-x\n')
        with mock.patch.object(pm, 'live', return_value=['/tasks: answered 200, expected 302']), \
                mock.patch.object(pm, 'undo', return_value=[]) as undo:
            a = self.step(t)
        self.assertTrue(a['rolled_back'])
        undo.assert_called_once_with([['nightly-x', 'new']])
        events = [h['event'] for h in json.load(open(qr._path('t1', ('parked',))))['history']]
        self.assertIn('post-applied', events)
        self.assertIn('live-failed', events)

    def test_post_success_goes_to_deploy_with_live_env(self):
        t = task(contract=dict(CONTRACT, post_merge=TIMER, live_checks=[{'path': '/tasks', 'status': 302}]))
        self.to_verify(t, files=['hub-web/index.src.html']); self.step(t)
        self.finish('t1', 0, 'installed: nightly-x\n')
        self.assertEqual(self.step(t)['step'], 'deploy')
        self.step(t)
        self.assertIn('DEPLOY_LIVE_CHECKS=', self.launches[-1]['sh'])
        self.assertIn('deploy.sh', self.launches[-1]['sh'])

    def test_deploy_rollback_undoes_installed_timer(self):
        t = task(contract=dict(CONTRACT, post_merge=TIMER))
        self.to_verify(t, files=['hub-web/index.src.html']); self.step(t)
        self.finish('t1', 0, 'installed: nightly-x new\n')
        self.assertEqual(self.step(t)['step'], 'deploy')
        self.step(t)
        self.finish('t1', 4, 'ROLLED BACK')
        with mock.patch.object(pm, 'undo', return_value=['removed timer nightly-x']) as undo:
            a = self.step(t)
        undo.assert_called_once_with([['nightly-x', 'new']])
        self.assertTrue(a['rolled_back'])

    def test_install_record_found_after_long_run_once_output(self):
        t = task(contract=dict(CONTRACT, post_merge=TIMER + [{'action': 'run_once', 'argv': ['tests/run.sh', '-v']}],
                               live_checks=[{'path': '/tasks', 'status': 302}]))
        self.to_verify(t, files=['hub-web/index.src.html']); self.step(t)
        self.finish('t1', 0, 'installed: nightly-x enabled abc123\n' + 'test ... ok\n' * 1751 + 'ran tests/run.sh\n')
        self.assertEqual(self.step(t)['step'], 'deploy')
        self.step(t)
        self.finish('t1', 4, 'FAIL /tasks: answered 200, expected 302\nROLLED BACK')
        with mock.patch.object(pm, 'undo', return_value=['restored the previous nightly-x (enabled)']) as undo:
            a = self.step(t)
        undo.assert_called_once_with([['nightly-x', 'enabled', 'abc123']])
        self.assertTrue(a['rolled_back'])

    def test_deploy_rollback_reopens_closed_card_whose_merge_was_reverted(self):
        t = task(contract=dict(CONTRACT, live_checks=[{'path': '/tasks', 'status': 302}]))
        self.to_verify(t, files=['hub-web/index.src.html'])
        x = dict(qr.load('t1'), id='t2', step='done', merge_sha='bbb2222' + 'f' * 33, post_timers=[['nightly-x', 'enabled', 'abc123']])
        with open(qr._path('t2', ('done',)), 'w') as f:            # the card that changes orchestration/checks.py and installs the timer is closed
            json.dump(x, f)
        json.dump({'tasks': [task(), task(id='t2', status='done')]}, open(self.backlog, 'w'))
        self.step(t)
        self.finish('t1', 4, 'ROLLED BACK')
        dg.write_reverted([x['merge_sha'], '2226035' + 'f' * 33], NOW + 1)
        with mock.patch.object(pm, 'undo', return_value=['restored the previous nightly-x (enabled)']) as undo:
            a = self.step(t)
        undo.assert_called_once_with([['nightly-x', 'enabled', 'abc123']])
        self.assertIn('t2', a['reason'])
        self.assertFalse(os.path.exists(qr._path('t2', ('done',))))
        self.assertEqual(json.load(open(qr._path('t2', ('parked',))))['step'], 'parked')
        b = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        self.assertEqual(b['t2']['status'], 'paused')
        self.assertIn('結案後被上線退回撤銷', b['t2']['paused_reason'])

    def test_pause_during_post_reverts_merge_and_undoes_timer(self):
        t = task(contract=dict(CONTRACT, post_merge=TIMER))
        self.to_verify(t); self.step(t)
        self.finish('t1', 0, 'installed: nightly-x enabled\n')      # `apply` had installed the timer while the board was paused
        with mock.patch.object(pm, 'undo', return_value=['restored the previous nightly-x (enabled)']) as undo:
            a = qr.park(qr.load('t1'), 'paused by Arthur', NOW)
        undo.assert_called_once_with([['nightly-x', 'enabled']])
        self.assertIn(['git', '-C', qr.MAIN, 'revert', '--no-edit', '-m', '1', '2226035'], self.cmds)
        self.assertTrue(a['rolled_back'])
        self.assertIn('paused by Arthur during post-merge actions', a['reason'])

    def test_deploy_runs_live_checks_of_other_merged_cards_and_waits_for_verify(self):
        t = task(contract=dict(CONTRACT))
        self.to_verify(t, files=['hub-web/index.src.html'])
        b = dict(qr.load('t1'), id='t9', step='verify', pid=None, live_checks=[{'path': '/tasks', 'status': 302}])
        qr.save(b)
        self.assertEqual(self.step(t)['action'], 'wait')                  # B is still being verified on main: not deployed together
        qr.save(dict(b, step='deploy', started=b.get('started', 0) + 1))
        self.step(t)
        self.assertIn('DEPLOY_LIVE_CHECKS=', self.launches[-1]['sh'])      # A deploys B as well, so B's checks run too
        self.assertIn('/tasks', self.launches[-1]['sh'])

    def test_cards_without_fields_unchanged(self):
        self.assertEqual(self.to_verify(task())['step'], 'done')

    def test_hub_web_cards_without_fields_deploy_as_before(self):
        self.assertEqual(self.to_verify(task(), files=['hub-web/index.src.html'])['step'], 'deploy')
        self.step()
        self.assertNotIn('DEPLOY_LIVE_CHECKS', self.launches[-1]['sh'])


if __name__ == '__main__':
    unittest.main()

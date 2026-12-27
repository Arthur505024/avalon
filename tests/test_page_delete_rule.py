"""The contract for deleting a page and the version deployed on the live site, checked in a temporary repository."""
import _util  # noqa: F401
import os, shutil, subprocess, tempfile, unittest
from unittest import mock

import deploy_guard as dg
import quest_runner as qr

SERVES = "    def _page(self, filename, body=None):\n        pass\n    if p == '/a':\n        return self._page('a.html')\n" \
         "    if p == '/':\n        return self._page('index.html')\n"
REDIRECT = SERVES.replace("return self._page('a.html')", "self.send_response(302)")
REAL_LIVE_REVS = dg.recorded_live_revs
WHY = '刪頁面要先上線轉址,下一張卡再刪檔:'
NOW = 1_000_000


class PageDelete(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.enterContext(mock.patch.object(qr, 'MAIN', self.d))
        clock = self.enterContext(mock.patch.object(qr, 'time', wraps=qr.time))
        clock.time.return_value = NOW
        git_date = f'@{NOW} +0000'
        self.enterContext(mock.patch.dict(os.environ, GIT_AUTHOR_DATE=git_date, GIT_COMMITTER_DATE=git_date))
        self.g('init', '-q', '-b', 'main')
        self.g('config', 'user.email', 'a@b'), self.g('config', 'user.name', 'a')
        os.mkdir(f'{self.d}/hub-web')
        self.w('hub-web/server.py', SERVES)
        self.w('hub-web/a.html', '<p>a</p>\n')
        self.w('hub-web/index.src.html', '<p>i</p>\n')
        self.w('hub-web/notes.html', '<p>not served</p>\n')
        self.commit('base')
        self.st = {'wt': 'wt-x', 'step': 'scope', 'round': 0, 'history': []}
        self.live = 'main'           # the version the live site runs; by default main is live as soon as it is merged
        self.enterContext(mock.patch.object(dg, 'recorded_live_revs', lambda: self.live and [self.g('rev-parse', self.live).strip()]))

    def g(self, *a):
        return subprocess.run(['git', '-C', self.d, *a], capture_output=True, text=True, check=True).stdout

    def w(self, name, text):
        with open(f'{self.d}/{name}', 'w') as f:
            f.write(text)

    def commit(self, m):
        self.g('add', '-A'), self.g('commit', '-qm', m)

    def branch(self, *rm):
        self.g('checkout', '-q', '-b', 'avalon/wt-x')
        for f in rm:
            self.g('rm', '-q', f)
        self.commit('branch')
        self.g('checkout', '-q', 'main')

    def main_redirects(self):
        self.w('hub-web/server.py', REDIRECT); self.commit('redirect /a')

    def check(self, **c):
        return qr.page_delete_check(self.st, {'contract': c})

    def test_delete_unlisted_fails(self):
        self.branch('hub-web/a.html')
        self.assertEqual(self.check(), WHY + 'a.html')

    def test_listed_but_main_still_serves_fails(self):
        self.branch('hub-web/a.html')
        self.assertEqual(self.check(removes_pages=['hub-web/a.html']), WHY + 'a.html')

    def test_listed_and_main_redirects_passes(self):
        self.branch('hub-web/a.html')
        self.main_redirects()
        self.assertIsNone(self.check(removes_pages=['hub-web/a.html']))
        self.assertIsNone(self.check(removes_pages=['a.html']))

    def test_main_redirects_but_unlisted_fails(self):
        self.branch('hub-web/a.html')
        self.main_redirects()
        self.assertEqual(self.check(), WHY + 'a.html')

    def test_rename_counts(self):
        self.g('checkout', '-q', '-b', 'avalon/wt-x')
        self.g('mv', 'hub-web/a.html', 'hub-web/b.html'); self.commit('mv')
        self.g('checkout', '-q', 'main')
        self.assertEqual(self.check(), WHY + 'a.html')

    def test_src_html_of_served_page(self):
        self.branch('hub-web/index.src.html')
        self.assertEqual(self.check(removes_pages=['index.src.html']), WHY + 'index.src.html')

    def test_content_edit_passes(self):
        self.g('checkout', '-q', '-b', 'avalon/wt-x')
        self.w('hub-web/a.html', '<p>new</p>\n'); self.commit('edit')
        self.g('checkout', '-q', 'main')
        self.assertIsNone(self.check())
        self.assertEqual(self.st['history'], [])

    def test_unserved_file_passes(self):
        self.branch('hub-web/notes.html')
        self.assertIsNone(self.check())

    def test_parse_failure_passes_and_notes(self):
        self.branch('hub-web/a.html')
        self.w('hub-web/server.py', 'nothing here\n'); self.commit('broken')
        self.assertIsNone(self.check())
        self.assertEqual(self.st['history'][-1]['event'], 'page-guard-skipped')

    def test_redirect_merged_but_live_not_restarted_fails(self):
        # The redirect is merged, but a running job delayed the restart, so the live site is still the old version: the page may not be deleted.
        self.branch('hub-web/a.html')
        self.live = self.g('rev-parse', 'main').strip()
        self.main_redirects()
        self.assertEqual(self.check(removes_pages=['a.html']), WHY + 'a.html')
        self.live = 'main'           # after the restart the live site redirects too
        self.assertIsNone(self.check(removes_pages=['a.html']))

    def test_live_version_unknown_holds(self):
        self.branch('hub-web/a.html')
        self.main_redirects()
        self.live = None
        self.assertEqual(self.check(removes_pages=['a.html']), '讀不到正式站正在跑的版本,無法確認舊網址已轉址,先不刪檔:a.html')

    def test_branch_after_redirect_live_unlisted_fails(self):
        # The clean-up branch starts after the redirect is live and the contract does not list the page: send the card back to add it.
        self.main_redirects()
        self.branch('hub-web/a.html')
        self.assertEqual(self.check(), WHY + 'a.html')
        self.assertIsNone(self.check(removes_pages=['a.html']))

    def test_step_sends_back_branch_after_redirect(self):
        self.main_redirects()
        self.branch('hub-web/a.html')
        rt, pk, _ = self.scope()
        self.assertEqual(rt.call_args[0][3], WHY + 'a.html'); pk.assert_not_called()

    def scope(self, source=None, **c):
        task = {'id': 't', 'source': source, 'contract': {'allowed_paths': ['hub-web/'], **c}}
        st = dict(self.st, grade='simple', max_diff=100, id='t')
        with mock.patch.object(qr, 'scope_check', return_value=(None, ['hub-web/a.html'])), \
             mock.patch.object(qr, 'removed_tests', return_value=[]), \
             mock.patch.object(qr, '_retry', return_value={'a': 'retry'}) as rt, \
             mock.patch.object(qr, 'park', return_value={'a': 'park'}) as pk, \
             mock.patch.object(qr, 'launch'), mock.patch.object(qr, 'save'):
            qr._step_scope(st, task, {}, None, 0)
        return rt, pk, st

    def test_step_sends_back_to_fix_round(self):
        self.branch('hub-web/a.html')
        rt, pk, _ = self.scope()
        self.assertEqual(rt.call_args[0][3], WHY + 'a.html'); pk.assert_not_called()

    def test_step_passes_when_redirected(self):
        self.branch('hub-web/a.html')
        self.main_redirects()
        rt, pk, st = self.scope(removes_pages=['a.html'])
        rt.assert_not_called(); pk.assert_not_called()
        self.assertEqual(st['step'], 'test')


class LiveRecordAfterDelayedRestart(unittest.TestCase):
    """The version recorded as live is HEAD at the moment the process started (start time + the log of HEAD moves).
    Neither a merge during the check nor another deploy that runs at the same time with a delayed restart may change that."""
    setUp0, g, w, commit, branch, main_redirects, check = (PageDelete.setUp, PageDelete.g, PageDelete.w, PageDelete.commit,
                                                           PageDelete.branch, PageDelete.main_redirects, PageDelete.check)

    def setUp(self):
        self.setUp0()
        import types
        self.dg = dg
        sd = tempfile.mkdtemp()            # state files live outside the repository: git add -A and checkout do not carry them along
        self.addCleanup(shutil.rmtree, sd, True)
        self.since, self.deploy, self.hist = None, 'A', []
        self.mark(-100)                    # HEAD at the beginning
        for k, v in (('REPO', self.d), ('LAST_GOOD', f'{sd}/state/last-good-deploy'), ('rollback', lambda: (True, [])),
                     ('served_since', lambda: self.since), ('head_history', lambda n=500: list(self.hist)),
                     ('_deploy_id', lambda: self.deploy), ('time', types.SimpleNamespace(time=lambda: NOW, sleep=lambda s: None))):
            self.enterContext(mock.patch.object(dg, k, v))
        self.enterContext(mock.patch.dict(os.environ, {'DEPLOY_CHECKS': '', 'DEPLOY_LIVE_CHECKS': '', 'DEPLOY_SETTLE': '0'}))
        self.enterContext(mock.patch.object(dg, 'recorded_live_revs', REAL_LIVE_REVS))
        self.out = self.enterContext(mock.patch('sys.stdout', new_callable=__import__('io').StringIO))

    def mark(self, dt):
        """HEAD moves to the current commit at NOW+dt (newest first)."""
        self.hist.insert(0, (self.g('rev-parse', 'HEAD').strip(), NOW + dt))
        return self.hist[0][0]

    def guard(self, *cmd):
        self.out.seek(0), self.out.truncate()
        self.assertEqual(self.dg.main(['deploy_guard.py', *cmd]), 0)
        return self.out.getvalue().strip()

    def deploy_ok(self, base):
        self.guard('verify', base, '1'); self.guard('record')

    def test_deferred_deploy_does_not_overwrite_running_verify(self):
        # Manual deploy A restarts the old version while a redirect is merged and deploy B waits for a job: A still records the old version.
        old = self.hist[0][0]
        base_a = self.guard('baseline')
        self.since = NOW                                  # A restarts: it loads old
        self.main_redirects(); new = self.mark(30)
        self.deploy = 'B'; self.guard('baseline')         # B stops at the check before its restart (the second look for running jobs)
        self.deploy = 'A'; self.deploy_ok(base_a)
        self.assertEqual(self.dg.read_last(), {'commit': old, 'ts': NOW, 'failing': []})
        self.branch('hub-web/a.html')
        self.assertEqual(self.check(removes_pages=['a.html']), WHY + 'a.html')
        self.deploy = 'B'; self.since = NOW + 60; base_b = self.guard('baseline'); self.deploy_ok(base_b)   # allowed only after B really restarted
        self.assertEqual(self.dg.read_last()['commit'], new)
        self.assertIsNone(self.check(removes_pages=['a.html']))

    def test_redirect_merged_before_restart_is_recorded_live(self):
        # The redirect is merged before the restart loads it: record the new version, and the clean-up card that lists the page goes on.
        base = self.guard('baseline')
        self.main_redirects(); new = self.mark(10)
        self.since = NOW + 20
        self.deploy_ok(base)
        self.assertEqual(self.dg.read_last(), {'commit': new, 'ts': NOW, 'failing': []})
        self.branch('hub-web/a.html')
        self.assertIsNone(self.check(removes_pages=['a.html']))

    def test_merge_in_the_same_second_as_restart_holds(self):
        old = self.hist[0][0]
        base = self.guard('baseline')
        self.main_redirects(); new = self.mark(20)
        self.since = NOW + 20.5                           # within the resolution of the clock both versions are possible
        self.deploy_ok(base)
        self.assertEqual((self.dg.read_last()['commit'], self.dg.read_last()['maybe']), (new, [old]))
        self.branch('hub-web/a.html')
        self.assertEqual(self.check(removes_pages=['a.html']), WHY + 'a.html')

    def test_start_time_unknown_counts_every_version_since_baseline(self):
        old = self.hist[0][0]
        base = self.guard('baseline')
        self.main_redirects(); new = self.mark(10)
        self.deploy_ok(base)                              # start time unreadable: record the version before the restart, later ones as possible
        self.assertEqual((self.dg.read_last()['commit'], self.dg.read_last()['maybe']), (old, [new]))
        self.branch('hub-web/a.html')
        self.assertEqual(self.check(removes_pages=['a.html']), WHY + 'a.html')

    def test_rollback_marks_the_reverted_version(self):
        base = self.guard('baseline')
        self.main_redirects()                # the new commit made by the rollback
        reverted = self.g('rev-parse', 'HEAD').strip()
        self.assertEqual(self.dg.main(['deploy_guard.py', 'rollback']), 0)
        self.deploy_ok(base)
        self.assertEqual(self.dg.read_last()['commit'], reverted)

    def test_record_without_verify_uses_running_version(self):
        self.since = NOW
        self.guard('record')
        self.assertEqual(self.dg.read_last()['commit'], self.hist[0][0])

    def test_old_baseline_format_still_accepted(self):
        self.assertEqual(self.dg.parse_baseline('["site"]'), (['site'], None))
        self.assertEqual(self.dg.parse_baseline(''), ([], None))


if __name__ == '__main__':
    unittest.main()

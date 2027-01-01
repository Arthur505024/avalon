"""Git integration: remote_branch pushes the branch and waits until it is in the target branch (local bare repository); local mode as usual."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import forge
import quest_runner as qr
import rescue
from steps import merge_verify

NOW = 1_800_000_000
WT = 'wt-gitint01'
BR = f'avalon/{WT}'


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


def git(cwd, *args):
    return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True).stdout.strip()


def setup_ident(cwd):
    for k, v in (('user.name', 't'), ('user.email', 't@example.invalid'), ('commit.gpgsign', 'false')):
        git(cwd, 'config', k, v)


class GitIntegration(unittest.TestCase):
    PROJECT = {'test': 'tests/run.sh', 'default_branch': 'trunk', 'integration': 'remote_branch', 'remote': 'up'}

    def setUp(self):
        shutil.rmtree(os.path.expanduser(_util.PATH_DEFAULTS['STATE']), ignore_errors=True)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.enterContext(mock.patch.dict(os.environ, AVALON_ROOT=d, AVALON_WORKTREES=os.path.join(d, 'worktrees')))
        self.bare, self.repo, self.wt, self.other = (os.path.join(d, n) for n in ('remote.git', 'repo', WT, 'other'))
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'trunk', self.bare], check=True)
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'trunk')
        setup_ident(self.repo)
        self.commit(self.repo, 'a.txt', 'one\n')
        git(self.repo, 'remote', 'add', 'up', self.bare)
        git(self.repo, 'push', '-q', 'up', 'trunk')
        git(self.repo, 'worktree', 'add', '-q', '-b', BR, self.wt)
        self.commit(self.wt, 'b.txt', 'branch\n')
        subprocess.run(['git', 'clone', '-q', self.bare, self.other], check=True, capture_output=True)
        setup_ident(self.other)
        self.backlog = os.path.join(d, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': 't1', 'title': 'x', 'status': 'todo'}]}, f)
        self.launches, self.merges = [], 0
        real_run = qr.run

        def run(cmd, **kw):
            if cmd[0] == qr.DISPATCH:                # stand-in for `dispatch wt merge`
                self.merges += 1
                card = cmd[cmd.index('--request') + 1]
                return real_run(['git', '-C', self.repo, 'merge', '-q', '--no-ff',
                                 '-m', f'Merge {card}: x', '-m', f"Merge branch '{BR}'", BR], **kw)
            return real_run(cmd, **kw)

        def popen(args, **kw):
            self.launches.append(kw.get('cwd'))
            return FakeProc(_util.NO_PID + len(self.launches))

        for p in (mock.patch.object(qr, 'run', side_effect=run), mock.patch.object(qr, 'Popen', side_effect=popen),
                  mock.patch.object(qr, '_alive', return_value=True), mock.patch.object(qr, '_kill'),
                  mock.patch.object(qr, 'BACKLOG', self.backlog),
                  mock.patch.object(qr, '_proj', return_value=dict(self.PROJECT))):
            p.start()
            self.addCleanup(p.stop)
        qr.save({'id': 't1', 'step': 'merge', 'round': 1, 'wt': WT, 'wt_path': self.wt, 'repo': self.repo, 'pid': None,
                 'files': ['b.txt'], 'history': [], 'started': NOW, 'step_started': NOW, 'agent': 'claude'})

    def commit(self, cwd, name, text):
        with open(os.path.join(cwd, name), 'w') as f:
            f.write(text)
        git(cwd, 'add', name)
        git(cwd, 'commit', '-qm', f'edit {name}')

    def step(self):
        return qr.advance(qr.load('t1'), {'id': 't1', 'title': 'x'}, {}, {}, NOW)

    def push_and_sync(self):
        a = self.step()
        git(self.other, 'fetch', '-q', 'origin')
        return a

    def test_push_waits_without_local_merge(self):
        before = git(self.repo, 'rev-parse', 'trunk')
        a = self.push_and_sync()
        sha = git(self.wt, 'rev-parse', 'HEAD')
        self.assertEqual(git(self.bare, 'rev-parse', BR), sha)
        self.assertIn(f'waiting to land: pushed {sha[:12]} to up/{BR}', a['reason'])
        self.assertEqual((self.merges, git(self.repo, 'rev-parse', 'trunk')), (0, before))
        a = self.step()
        self.assertEqual((a['action'], qr.load('t1')['step']), ('wait', 'landing'))
        self.assertIn('waiting to land', a['reason'])

    def test_landed_by_merge(self):
        self.push_and_sync()
        git(self.other, 'merge', '-q', '--no-ff', '-m', 'merge pr', f'origin/{BR}')
        git(self.other, 'push', '-q', 'origin', 'trunk')
        a = self.step()
        self.assertEqual(a['action'], 'close')
        self.assertIn('landed in up/trunk', a['reason'])
        self.assertEqual(self.launches, [])                       # no test after the merge on this machine, and no deploy

    def test_squash_heuristic(self):
        self.push_and_sync()
        with open(os.path.join(self.other, 'b.txt'), 'w') as f:   # squash: the same content in a different new commit
            f.write('branch\n')
        git(self.other, 'add', 'b.txt')
        git(self.other, 'commit', '-qm', 'squashed pr')
        git(self.other, 'push', '-q', 'origin', 'trunk', f':{BR}')
        a = self.step()
        self.assertEqual(a['action'], 'close')
        self.assertIn('squash heuristic', a['reason'])

    def test_deleted_without_landing_parks(self):
        self.push_and_sync()
        git(self.other, 'push', '-q', 'origin', f':{BR}')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('was deleted', a['reason'])

    def test_new_commits_rerun_scope_and_tests(self):
        self.push_and_sync()
        git(self.other, 'checkout', '-q', '-b', BR, f'origin/{BR}')
        self.commit(self.other, 'c.txt', 'review fix\n')
        git(self.other, 'push', '-q', 'origin', BR)
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step']), ('advance', 'scope'))
        self.assertEqual(git(self.wt, 'rev-parse', 'HEAD'), git(self.bare, 'rev-parse', BR))
        self.assertEqual(st['refreshed'], st['round'])            # pushed again once the tests pass, without a new review

    def test_target_merged_into_branch_retests_and_repushes(self):
        _util.hub_folder(self)
        self.push_and_sync()                                      # the target branch on the remote moves by 900 lines, the local trunk does not
        git(self.other, 'checkout', '-q', 'trunk')
        self.commit(self.other, 'up.txt', 'x\n' * 900)
        git(self.other, 'push', '-q', 'origin', 'trunk')
        git(self.other, 'checkout', '-q', '-b', BR, f'origin/{BR}')
        git(self.other, 'merge', '-q', '--no-ff', '-m', 'sync trunk', 'origin/trunk')
        git(self.other, 'push', '-q', 'origin', BR)
        task = {'id': 't1', 'title': 'x', 'contract': {'allowed_paths': ['b.txt'], 'max_diff_lines': 400}}
        qr.save(dict(qr.load('t1'), max_diff=400))
        self.assertEqual(self.step()['action'], 'advance')        # fast forward → scope
        a = qr.advance(qr.load('t1'), task, {}, {}, NOW)
        st = qr.load('t1')
        self.assertNotIn(a['action'], ('park', 'escalate'), a['reason'])
        self.assertEqual((st['step'], st['files']), ('test', ['b.txt']))
        with open(st['log'] + '.rc', 'w') as f:                   # the tests pass
            f.write('0')
        self.assertEqual(qr.advance(st, task, {}, {}, NOW)['action'], 'advance')
        a = qr.advance(qr.load('t1'), task, {}, {}, NOW)          # no new review; push the new head again
        head = git(self.wt, 'rev-parse', 'HEAD')
        self.assertIn(f'waiting to land: pushed {head[:12]}', a['reason'])
        self.assertEqual((git(self.bare, 'rev-parse', BR), qr.load('t1')['step']), (head, 'landing'))

    def test_adapter_without_capability_falls_back_to_git(self):
        self.push_and_sync()
        git(self.other, 'merge', '-q', '--no-ff', '-m', 'merge pr', f'origin/{BR}')
        git(self.other, 'push', '-q', 'origin', 'trunk')
        with mock.patch.object(forge, 'get', return_value=forge.Adapter()):
            self.assertEqual(self.step()['action'], 'close')

    def test_base_branch_reads_default_branch(self):
        self.assertEqual(qr._base({}), 'trunk')
        self.assertEqual(qr._changed_names(qr.load('t1')), ['b.txt'])


def branch_repo(case, base, change, wt='wt-0000000b'):
    """A repository whose branch avalon/<wt> changes files: {name: text, bytes, (mode, bytes) or None = deleted}. Written straight into git, because
    not every disk can hold these names. A byte in a name that is not UTF-8 is written as Python does ('\\udcff'). Returns the state of a card."""
    repo = case.enterContext(tempfile.TemporaryDirectory())
    run = lambda *a, data=None: subprocess.run(['git', '-C', repo, *a], input=data, check=True, capture_output=True).stdout.strip().decode()  # noqa: E731
    subprocess.run(['git', 'init', '-q', '-b', 'main', repo], check=True)
    setup_ident(repo)
    for i, files in enumerate((base, change)):
        rows = b''
        for name, x in files.items():
            mode, data = x if isinstance(x, tuple) else ('100644', x.encode() if isinstance(x, str) else x)
            sha = run('hash-object', '-w', '--stdin', data=data) if data is not None else '0' * 40
            rows += f'{mode if data is not None else 0} {sha}\t{name}\0'.encode('utf-8', 'surrogateescape')
        run('update-index', '-z', '--index-info', data=rows)
        tip = run('commit-tree', '-m', 'x', *(('-p', 'main') if i else ()), run('write-tree'))
        run('update-ref', f'refs/heads/avalon/{wt}' if i else 'refs/heads/main', tip)
    if attributes := change.get('.gitattributes'):                     # git reads this file in the checkout
        with open(os.path.join(repo, '.gitattributes'), 'w') as f:
            f.write(attributes)
    return {'id': 'q1', 'kind': 'change', 'step': 'scope', 'round': 1, 'wt': wt, 'repo': repo, 'max_diff': 50, 'history': []}


class RealNames(unittest.TestCase):
    """The checks see the name a file really has: accents, quotes, tabs, line breaks, bytes that are not UTF-8."""
    ODD = ['說明.md', 'é.md', 'a "b".md', 'a\tb.md', 'a\nb.md', 'a\rb.md', 'x\\y.md', ' a .md', '\udcff.md', ':(glob)*.md', 'q b/z.md']

    def setUp(self):
        shutil.rmtree(os.path.expanduser(_util.PATH_DEFAULTS['STATE']), ignore_errors=True)
        self.enterContext(mock.patch.object(qr, '_proj', return_value={'default_branch': 'main'}))

    def scope(self, st, allowed, **task):
        """What the scope step does: 'advance', or 'park: <reason>', 'retry: ...', 'climb: ...'."""
        stops = {n: mock.patch.object(qr, f, side_effect=lambda st, *a, n=n, at=at, **k: f'{n}: {a[at]}')
                 for n, f, at in (('park', 'park', 0), ('retry', '_retry', 2), ('climb', 'climb', 2))}
        with stops['park'], stops['retry'], stops['climb'] as self.climbs, mock.patch.object(qr, '_with_cpu', return_value='advance'):
            return qr._step_scope(st, {'id': 'q1', 'contract': {'allowed_paths': allowed} if allowed else {}, **task}, {}, {}, NOW)

    def test_names_and_line_counts_are_the_real_ones(self):
        st = branch_repo(self, {'keep': ''}, {f: 'x\n' * (i + 1) for i, f in enumerate(self.ODD)})
        self.assertEqual(sorted(qr._changed_names(st, True)), sorted(self.ODD))
        self.assertEqual({f: a for f, (a, *_) in qr.line_counts(st).items()}, {f: i + 1 for i, f in enumerate(self.ODD)})
        why, files = qr.scope_check(st, ['docs/'])
        self.assertEqual(sorted(files), sorted(self.ODD))
        self.assertEqual(len(why.splitlines()), 1)
        self.assertIn('說明.md, ', why)

    def test_names_inside_the_scope_pass_and_their_lines_count(self):
        change = {f'docs/{f}': 'x\n' for f in self.ODD}
        st = branch_repo(self, {'keep': ''}, change)
        self.assertEqual(self.scope(st, ['docs/']), 'advance')
        self.assertEqual(len(st['files']), len(self.ODD))
        self.assertIn('docs/說明.md', st['files'])
        self.assertIn('docs/\ufffd[FF].md', st['files'])                      # no JSON file can hold that byte
        self.assertEqual(st['files'], qr._changed_names(st))                 # the rescue compares the two
        json.dumps(st, ensure_ascii=False).encode()
        self.assertEqual([len(h['detail'].splitlines()) for h in st['history']], [1])
        self.assertEqual(self.scope(branch_repo(self, {'keep': ''}, {'說明.md': 'x\n'}), ['說明.md']), 'advance')
        for f in ('app/[id]/é.tsx', 'a[1].md', *self.ODD):                    # named exactly in the contract, also with characters of a pattern
            self.assertIsNone(qr.scope_check(branch_repo(self, {'keep': ''}, {f: 'x\n'}), [f])[0], f)
        for f in self.ODD:
            st = branch_repo(self, {'keep': ''}, {f'docs/{f}': 'x\n' * 51})
            self.assertIn('51', qr.scope_check(st, ['docs/'])[0] or '', f)

    def test_a_renamed_file_counts_its_edits(self):
        body = [f'line {i}\n' for i in range(200)]
        st = branch_repo(self, {'docs/a.md': ''.join(body)}, {'docs/a.md': None, 'docs/é.md': ''.join(body[60:])})
        self.assertIn(' 60 ', qr.scope_check(st, ['docs/'])[0])

    def test_locked_names_stop_every_kind_of_card(self):
        kinds = {'ordinary': ({}, ['notes.md'], {}), 'adopted': ({'source': 'adopted'}, [], {}), 'heal': ({}, ['notes.md'], {'source': 'heal'}),
                 'api': ({}, ['docs/', 'notes.md'], {'source': 'api', 'api': {'trust': 'owner'}})}
        for f in ('.claude/skills/é/SKILL.md', '.claude/a\nb.json', '.claude/\udcff.json', '.claude/"x".json', '.Claude/settings.json', '.CLAUDE/設定.json',
                  'Policies/a.md', 'claude.md', 'docs/a\nsecret.txt', 'docs/Ключ.PEM', 'docs/.Codex/設定.toml', 'docs/說\u2028明.pem', 'orchestration/heal.py\n'):
            for kind, (state, allowed, task) in kinds.items():
                with self.subTest(f=f, kind=kind):
                    st = dict(branch_repo(self, {'keep': ''}, {f: 'x\n', 'notes.md': 'x\n'}), **state)
                    got = self.scope(st, allowed, **task)
                    self.assertTrue(got.startswith('park: '), got)
                    self.assertEqual(len(got.splitlines()), 1, got)
                    self.climbs.assert_not_called()

    def test_two_names_never_look_the_same(self):
        names = ['\udcff.md', '\\xff.md', '\ufffd[FF].md', '\ufffd.md', 'a\nb', 'a\\nb', 'a\\\nb', '\x85', '\udc85']
        for write in (qr.storable, qr.shown):
            self.assertEqual(len({write(f) for f in names}), len(names))
        self.assertEqual([qr.storable(f) for f in names[1:2] + names[3:8]], names[1:2] + names[3:8])

    def test_a_name_that_no_contract_can_hold_is_not_added_to_it(self):
        self.assertIn('not UTF-8: \ufffd[FF].md', self.scope(branch_repo(self, {'keep': ''}, {'\udcff.md': 'x\n'}), ['docs/']))
        self.assertTrue(self.scope(branch_repo(self, {'keep': ''}, {'é.md': 'x\n'}), ['docs/']).startswith('climb: '))
        self.assertEqual(self.climbs.call_args.kwargs['files'], ['é.md'])

    def test_relaxed_files_are_checked_whatever_the_attributes_and_line_ends_say(self):
        bad = 'run(["su' + 'do"])'
        for f, extra in (('orchestration/heal.py', {'.gitattributes': '*.py -diff\n'}), ('skills/dispatch/é.py', {}), ('skills/dispatch/wt.py', {})):
            for text in (f'x = 1\n{bad}\n', f'x = 1\r{bad}\n', f'x = "\0"\n{bad}\n'):
                st = branch_repo(self, {'keep': ''}, {f: text, **extra})
                self.assertTrue(qr._relaxed_added(st, qr._changed_names(st, True)), (f, text))
        st = branch_repo(self, {'keep': ''}, {'skills/dispatch/é.py': 'x = 1\n'})
        self.assertEqual(qr._relaxed_added(st, qr._changed_names(st, True)), [])

    def test_deleted_tests_and_pages_are_seen_by_their_real_name(self):
        st = branch_repo(self, {'tests/test_é.py': 'def test_a():\n    pass\n', 'hub-web/é.html': 'x', 'hub-web/server.py': "_page('é.html')\n"},
                         {'tests/test_é.py': None, 'hub-web/é.html': None})
        self.assertEqual(qr.removed_tests(st, {}), ['test_a', 'tests/test_é.py'])
        self.assertEqual(qr.removed_tests(st, {'contract': {'removes_tests': ['tests/test_é.py']}}), [])
        self.assertIn('é.html', qr.page_delete_check(st, {}) or '')
        self.assertIn('tests/test_é.py', qr.related_test_check(st, ['tests/test_é.py'], [], ['tests/test_é.py'])[0] or '')


class LocalUnchanged(GitIntegration):
    PROJECT = {'test': 'tests/run.sh'}

    def test_push_waits_without_local_merge(self):
        git(self.repo, 'branch', 'main')                       # the name without default_branch
        a = self.step()
        self.assertEqual((a['action'], self.merges, qr.load('t1')['step']), ('merge', 1, 'verify'))
        self.assertEqual(qr.load('t1')['merge_sha'], git(self.repo, 'rev-parse', 'HEAD'))
        self.assertNotIn(BR, git(self.bare, 'branch', '--list'))
        self.assertEqual(qr._base({}), 'main')

    test_landed_by_merge = test_squash_heuristic = test_deleted_without_landing_parks = None
    test_new_commits_rerun_scope_and_tests = test_adapter_without_capability_falls_back_to_git = None
    test_target_merged_into_branch_retests_and_repushes = None
    test_base_branch_reads_default_branch = None


class SuiteInACopy(unittest.TestCase):
    """Tests on main run in a temporary work copy; here the test command of the project really runs."""
    PROJECT = {'test': 'bash t.sh', 'default_branch': 'trunk'}
    WRITES = 'echo x > made.txt; echo x >> a.txt; mkdir ro; touch ro/f; chmod 500 ro; '     # a read-only folder: git cannot remove it
    commit, step = GitIntegration.commit, GitIntegration.step

    def setUp(self):
        GitIntegration.setUp(self)
        _util.hub_folder(self)
        self.copy = os.path.join(qr.paths.WORKTREES, 'main-t1')

        def popen(args, **kw):                                    # runs to its end at once
            self.launches.append(kw['cwd'])
            return subprocess.run(args, **kw) and FakeProc(_util.NO_PID)
        for p in (mock.patch.object(qr, 'Popen', side_effect=popen), mock.patch.object(qr, '_sweep'),
                  mock.patch.object(qr.wt_git, '_repos', return_value=[self.repo])):
            p.start()
            self.addCleanup(p.stop)

    def started(self, script, **st):
        self.commit(self.wt, 't.sh', script + '\n')
        qr.save(dict(qr.load('t1'), **st))
        return self.step()

    def assert_clean(self):
        self.assertEqual((git(self.repo, 'status', '--porcelain'), os.path.exists(self.copy)), ('', False))
        self.assertNotIn('main-t1', git(self.repo, 'worktree', 'list'))

    def no_copy(self, times):
        real, left = qr._detached_wt, [None] * times
        return mock.patch.object(qr, '_detached_wt', side_effect=lambda st, tag, rev=None: (self.copy, 'disk full') if rev and left and not left.pop() else real(st, tag, rev))

    def test_a_suite_that_writes_passes_and_leaves_the_main_folder_alone(self):
        self.started(self.WRITES + 'test -f b.txt')
        self.assertEqual((self.launches, os.path.exists(self.copy + '/made.txt')), ([self.copy], True))
        self.assertEqual(self.step()['step'], 'done')
        self.assert_clean()

    def test_a_merge_that_breaks_a_test_is_undone(self):
        self.started(self.WRITES + 'test ! -f b.txt')
        self.assertTrue(self.step()['rolled_back'])
        self.assertFalse(os.path.exists(self.repo + '/b.txt'))
        self.assert_clean()

    def test_the_record_of_a_full_pass_counts_and_a_tested_tree_is_not_tested_again(self):
        os.mkdir(self.wt + '/tests')
        self.commit(self.wt, 'tests/run.sh', 'echo x >> a.txt\n')
        os.chmod(self.wt + '/tests/run.sh', 0o755)
        git(self.wt, 'commit', '-qam', 'mode')
        with mock.patch.object(qr, '_proj', return_value={'test': 'tests/run.sh', 'default_branch': 'trunk'}), mock.patch.dict(os.environ, {'AVALON_CORE': self.repo}):
            self.step()
            self.step()
        st, tree = qr.load('t1'), git(self.repo, 'rev-parse', 'HEAD^{tree}')
        self.assertEqual((st['step'], st['main_tree']), ('done', [tree, st['merge_sha']]))
        st.update(step='merge', full_tree=[1, log := self.backlog + '.log'])
        for ext, text in (('.tree', tree), ('.rc', '0')):
            with open(log + ext, 'w') as f:
                f.write(text)
        merge_verify._merged(st, st['merge_sha'], NOW + 5, None)
        self.assertEqual((len(self.launches), qr._step_verify(st, {}, {}, {}, NOW + 6)['step']), (1, 'done'))
        self.assert_clean()

    def test_no_copy_once_is_tried_again_and_twice_is_an_environment_problem(self):
        with self.no_copy(1):
            self.assertEqual((a := self.started('true'))['action'], 'merge')
            self.assertIn('retrying once', a['reason'])
            self.assertEqual((self.step()['action'], self.step()['step']), ('verify', 'done'))
        self.assert_clean()

    def test_no_copy_twice_is_undone_as_an_environment_problem(self):
        with self.no_copy(2):
            self.started('true')
            a = self.step()
        self.assertTrue(a['rolled_back'])
        self.assertIn('environment', a['reason'])
        self.assertIn('no temporary work copy', a['reason'])
        self.assertNotIn('failed', a['reason'])
        self.assertEqual((a['cause'], self.launches), ('timeout', []))
        self.assert_clean()

    def test_timed_out_gone_or_parked_leaves_no_copy(self):
        with mock.patch.object(qr, 'Popen', return_value=FakeProc(_util.NO_PID)):    # never ends
            self.started('true')
            st = qr.load('t1')
            for name in ('timed out', 'gone', 'parked'):
                with self.subTest(name), mock.patch.object(qr, '_alive', return_value=name != 'gone'), mock.patch.object(qr, '_undo_merge', return_value={}):
                    qr.save(st)
                    qr._detached_wt(st, 'main', 'HEAD')
                    qr._kill.reset_mock()
                    if name == 'parked':
                        qr.park(qr.load('t1'), 'stopped by hand', NOW)
                        qr._kill.assert_called_once()
                    else:
                        lost = dict(qr.load('t1'), verify_env_retry='suite')         # it was started again once already
                        qr._step_verify(lost, {}, {}, {}, NOW + (10 * qr.TEST_S if name == 'timed out' else 1))
                    self.assert_clean()

    def test_suite_before_a_deploy_and_overall_check(self):
        self.commit(self.repo, 't.sh', self.WRITES)
        st = dict(qr.load('t1'), step='deploy')
        qr._deploy_tests(st, {}, NOW, 'tree')
        self.assertEqual((self.launches, os.path.exists(self.copy)), ([self.copy], True))
        qr._deploy_tests_done(st, NOW + 1)
        self.assertIsNone(st['pid'])
        self.assert_clean()
        final, t = dict(st, step='final', children=['k'], log=None), {'id': 't1', 'contract': {'verify': 'bash t.sh passes'}}
        with self.no_copy(1):
            self.assertEqual(qr._step_final(final, t, {}, {}, NOW + 2)['action'], 'wait')
            qr._step_final(final, t, {}, {}, NOW + 3)
        self.assertEqual(self.launches, [self.copy] * 2)
        self.assertEqual(qr._step_final(final, t, {}, {}, NOW + 4)['action'], 'close')
        self.assert_clean()

    def test_the_rerun_and_the_comparison_get_copies_that_go_away_too(self):
        # fails in the suite and in the rerun, passes on the version before the merge: undone
        self.commit(self.repo, 't.sh', self.WRITES + 'test ! -f b.txt || { echo "ERROR: test_x (test_other.T.test_x)"; exit 1; }\n')
        before = git(self.repo, 'rev-parse', 'HEAD')
        git(self.wt, 'rebase', 'trunk')
        self.assertEqual(self.step()['action'], 'merge')
        self.assertEqual((self.step()['action'], qr.load('t1')['verify_phase']), ('verify', 'rerun'))
        self.assertEqual((self.launches, os.path.exists(self.copy + '/made.txt')), ([self.copy] * 2, True))
        self.assertEqual(self.step()['action'], 'verify')
        st = qr.load('t1')
        self.assertEqual((st['verify_phase'], st['baseline_sha'], qr._rc(st)), ('baseline', before, 0))
        baseline = os.path.join(qr.paths.WORKTREES, 'baseline-t1')
        self.assertEqual(self.launches[-1], baseline)
        self.assertTrue(os.path.isfile(os.path.join(baseline, 'made.txt')))
        self.assertTrue(self.step()['rolled_back'])
        self.assertFalse(os.path.exists(baseline))
        self.assertNotIn(baseline, git(self.repo, 'worktree', 'list'))
        self.assert_clean()

    def test_failed_timed_out_or_gone_before_a_deploy_and_in_the_overall_check_leaves_no_copy(self):
        self.commit(self.repo, 't.sh', self.WRITES + 'exit 1')
        base, t = dict(qr.load('t1'), children=['k'], log=None), {'id': 't1', 'contract': {'verify': 'bash t.sh passes'}}
        for step, go, end in (('deploy', lambda s: qr._deploy_tests(s, {}, NOW, 'tree'), qr._deploy_tests_done),
                              ('final', lambda s: qr._step_final(s, t, {}, {}, NOW), lambda s, now: qr._step_final(s, t, {}, {}, now))):
            for name in ('failed', 'timed out', 'gone'):
                with self.subTest(step=step, outcome=name), mock.patch.object(qr, 'write_fix_child', return_value='f1'), \
                        mock.patch.object(qr, '_alive', return_value=name == 'timed out'):
                    qr.save(s := dict(base, step=step))
                    go(s)
                    self.assertTrue(os.path.exists(self.copy))
                    if name != 'failed':
                        os.remove(s['log'] + '.rc')               # it never wrote its exit code
                    end(s, NOW + (10 * qr.TEST_S if name == 'timed out' else 1))
                    self.assertNotIn('main_copy', s)
                    self.assert_clean()

    def test_no_copy_before_a_deploy_or_the_overall_check_parks_without_a_failed_test(self):
        self.commit(self.repo, 't.sh', 'true')
        st, t = dict(qr.load('t1'), children=['k'], log=None), {'id': 't1', 'contract': {'verify': 'bash t.sh passes'}}
        for step, go in (('deploy', lambda s: qr._deploy_tests(s, {}, NOW, 'tree')), ('final', lambda s: qr._step_final(s, t, {}, {}, NOW))):
            with self.subTest(step), self.no_copy(2):
                qr.save(s := dict(st, step=step))
                self.assertEqual([go(s)['action'], (a := go(s))['action'], a['cause']], ['wait', 'park', 'timeout'])
                self.assertIn('environment problem, no temporary work copy', a['reason'])
                self.assertEqual((s.get('final_fails'), self.launches), (None, []))
                self.assertEqual(bool(rescue.DEPLOY_ONLY.match(a['reason'])), step == 'deploy')      # resumed at deploy


if __name__ == '__main__':
    unittest.main()

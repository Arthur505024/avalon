import _util  # noqa: F401  replaces HOME first
import json, os, re, shlex, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'orchestration'))
import paths, post_merge, projects, quest_requests, quest_runner, scheduler, wt_git
from test_quest_runner import Base, task, CFG as task_cfg_base


class ProjectsTest(unittest.TestCase):
    def test_core_matches_quest_runner(self):
        c = projects.get('core')
        self.assertEqual(c['repo'], quest_runner.MAIN)
        self.assertEqual((c['test'], c['build'], c['deploy']), ('tests/run.sh', 'python3 hub-web/build.py', 'hub-web/deploy.sh'))
        self.assertEqual(set(c['build_outputs']), quest_runner.BUILD_OUTPUTS)
        self.assertEqual(c['default_allowed'], [])

    def test_default_is_core(self):
        core = projects.get('core')
        self.assertEqual(projects.for_task({}), dict(core, test=['tests/run.sh'], build=['python3', 'hub-web/build.py'],
                                                     deploy=['hub-web/deploy.sh']))
        self.assertEqual(projects.for_task(None), projects.for_task({}))
        self.assertEqual(projects.get('core'), core)    # changing the list does not change the string from get()

    def test_for_task_splits_quotes_and_keeps_missing_commands(self):
        other = {'repo': '/tmp/other-repo', 'test': "sh -c 'a b'", 'build': None}
        with mock.patch.object(projects, 'load', return_value={'other': other}):
            self.assertEqual(projects.for_task({'project': 'other'}), dict(other, test=['sh', '-c', 'a b']))

    def test_unknown_raises(self):
        with self.assertRaises(ValueError) as cm:
            projects.for_task({'project': 'nope'})
        self.assertIn('nope', str(cm.exception))
        self.assertIn('core', str(cm.exception))

    def test_repo_follows_env(self):
        with mock.patch.dict(os.environ, {'AVALON_CORE': '/tmp/other-core'}):
            self.assertEqual(projects.get('core')['repo'], '/tmp/other-core')


class TrueFolder(unittest.TestCase):
    """macOS opens a folder in any letter case and git writes the letters of the disk. This disk tells the letters apart, so a link stands for the
    other spelling, realpath leaves it as typed (as on a Mac), and fcntl answers like F_GETPATH there."""
    def setUp(self):
        d = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        self.true, self.typed, self.wt = f'{d}/x/code/app', f'{d}/x/Code/app', f'{d}/wts/wt-aaaaaaaa'
        os.makedirs(self.true)
        os.symlink(f'{d}/x/code', f'{d}/x/Code')
        git = lambda *a: subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@localhost', '-C', self.true, *a], check=True, capture_output=True, timeout=60)  # noqa: E731
        git('init', '-q', '-b', 'main')
        git('commit', '-q', '--allow-empty', '-m', 'x')
        git('worktree', 'add', '-q', '-b', 'avalon/wt-aaaaaaaa', self.wt)
        self.file = f'{d}/projects.json'
        self.register(self.typed)
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_WORKTREES': f'{d}/wts'}))
        self.enterContext(mock.patch.object(projects, '_raw', side_effect=lambda path=None: json.load(open(self.file))))

    def register(self, repo):
        with open(self.file, 'w') as f:
            json.dump({'app': {'repo': repo}}, f)

    def mac(self, answer=None):
        real, keep = os.path.realpath, lambda p, **kw: p if str(p).startswith(self.typed) else real(p, **kw)
        answer = answer or (lambda fd, cmd, arg: os.readlink(f'/proc/self/fd/{fd}').encode().ljust(len(arg), b'\0') if cmd == 50 else self.fail(cmd))
        self.enterContext(mock.patch.object(os, 'uname', return_value=mock.Mock(sysname='Darwin')))
        self.enterContext(mock.patch.object(os.path, 'realpath', keep))
        self.enterContext(mock.patch.object(paths.fcntl, 'F_GETPATH', 50, create=True))
        self.enterContext(mock.patch.object(paths.fcntl, 'fcntl', side_effect=answer))

    def test_a_job_in_the_true_folder_gets_the_language_of_the_project(self):
        import language
        with open(self.file, 'w') as f:
            json.dump({'app': {'repo': self.typed, 'work_language': 'ja'}}, f)
        self.enterContext(mock.patch.object(projects, '_saved_projects', return_value=None))
        self.mac()
        self.assertEqual(language.dir_language(self.true), 'ja')

    def test_other_letters_on_a_mac_are_the_same_project(self):
        self.mac()
        self.assertIn('does not point to its project', wt_git.problem(self.wt, self.typed))      # what went wrong
        repo = projects.get('app')['repo']
        self.assertEqual(repo, self.true)
        self.assertIsNone(wt_git.problem(self.wt, repo))
        self.assertIsNone(wt_git.problem(self.wt))                       # looked up among all projects

    def test_a_card_that_started_with_other_letters_goes_on(self):
        self.mac()
        st = {'id': 't1', 'project': 'app', 'repo': self.typed}          # noted before the projects had their true path; Resume keeps it
        self.assertIsNone(wt_git.problem(self.wt, quest_runner._repo(st)))

    def test_missing_folder_file_and_error_keep_the_path(self):
        self.mac()
        for given in ('/nonexistent/Code/app', self.file, 'a\0b'):
            self.register(given)
            self.assertEqual(projects.get('app')['repo'], given)
        self.register(self.typed)
        with mock.patch.object(paths.fcntl, 'fcntl', side_effect=OSError(22, 'Invalid argument')):
            self.assertEqual(projects.get('app')['repo'], self.typed)

    def test_linux_keeps_a_link_as_written(self):
        with mock.patch.object(paths.fcntl, 'fcntl', side_effect=AssertionError('asked')):
            self.assertEqual(projects.get('app')['repo'], self.typed)
        self.assertIsNone(wt_git.problem(self.wt, self.typed))


# Every Popen / run of build → scope → test → review → merge → verify as it was before cards could name a repository;
# <MAIN> = quest_runner.MAIN, @ = logs/t1. in the state folder. The only change allowed is one more --dir <MAIN> in the build's dispatch ask.
OLD_LAUNCHES = [
    ('<MAIN>/skills/dispatch/dispatch ask claude --from scheduler --mode work --request t1 --kind write --model sonnet --timeout 900 --title-stdin --worktree -- - <@build.r1.1800000000.in >@build.r1.1800000000.log 2>&1; echo $? >@build.r1.1800000000.log.rc.tmp; mv -f @build.r1.1800000000.log.rc.tmp @build.r1.1800000000.log.rc',
     '<MAIN>'),
    ('bash -c tests/run.sh </dev/null >@test.r1.1800000000.log 2>&1; echo $? >@test.r1.1800000000.log.rc.tmp; mv -f @test.r1.1800000000.log.rc.tmp @test.r1.1800000000.log.rc',
     '/tmp/wtpath'),
    ('<MAIN>/skills/dispatch/dispatch ask claude --model sonnet --from scheduler --mode read --kind review --request t1 --dir /tmp/wtpath --timeout 840 --title-stdin -- - <@review.r1.1800000000.in >@review.r1.1800000000.log 2>&1; echo $? >@review.r1.1800000000.log.rc.tmp; mv -f @review.r1.1800000000.log.rc.tmp @review.r1.1800000000.log.rc',
     '<MAIN>'),
    ('tests/run.sh </dev/null >@verify.r1.1800000000.log 2>&1; echo $? >@verify.r1.1800000000.log.rc.tmp; mv -f @verify.r1.1800000000.log.rc.tmp @verify.r1.1800000000.log.rc',
     '<COPY>'),
]
SHOW = ('-M', '--no-ext-diff', '--no-textconv', '--no-color',
        '--src-prefix=a/', '--dst-prefix=b/', '--ignore-submodules=none',
        '--submodule=short', '--diff-algorithm=myers', '--inter-hunk-context=0')
OLD_RUNS = [
    ['git', '-C', '<MAIN>', 'diff', '--numstat', 'main...avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'diff', '--name-only', '--no-renames', '-z', '--ignore-submodules=none', 'main...avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'diff', '--name-only', '--no-renames', '-z', '--ignore-submodules=none', 'main', 'avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'diff', '--numstat', '-z', *SHOW, 'main...avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', '-c', 'core.quotePath=off', 'diff', '--text', '--no-ext-diff', '--no-textconv', '--no-color', '-M', '-U0',
     '--src-prefix=a/', '--dst-prefix=b/', 'main...avalon/wt-1234abcd'],        # secret scan of the added lines, before any test
    ['git', '-C', '<MAIN>', 'show', 'avalon/wt-1234abcd:orchestration/foo.py'],
    ['git', '-C', '<MAIN>', 'merge-base', 'main', 'avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'show', 'main:orchestration/foo.py'],
    ['git', '-C', '<MAIN>', 'merge-base', 'main', 'avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'diff', '--diff-filter=D', '--name-only', '-z', 'main...avalon/wt-1234abcd', '--', 'tests/'],
    ['git', '-C', '<MAIN>', 'diff', '--find-renames', '--diff-filter=DR', '--name-status', '-z', 'main...avalon/wt-1234abcd', '--', 'hub-web/'],
    ['git', '-C', '<MAIN>', 'diff', '--name-only', '--no-renames', '-z', '--ignore-submodules=none', 'main...avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'diff', '--name-only', '--no-renames', '-z', '--ignore-submodules=none', 'main', 'avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'diff', '--numstat', '-z', *SHOW, 'main...avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', '-c', 'core.quotePath=off', 'diff', '-U3', *SHOW, 'main...avalon/wt-1234abcd'],      # the text for the review
    ['git', '-C', '<MAIN>', 'rev-parse', '-q', '--verify', 'avalon/wt-1234abcd'],   # the commit an accepting review saw
    ['git', '-C', '<MAIN>', 'diff', '--name-only', '--no-renames', '-z', '--ignore-submodules=none', 'main...avalon/wt-1234abcd'],     # git hooks, asked again
    ['git', '-C', '<MAIN>', 'diff', '--name-only', '--no-renames', '-z', '--ignore-submodules=none', 'main', 'avalon/wt-1234abcd'],
    ['git', '-C', '<MAIN>', 'rev-parse', 'HEAD'],
    ['git', '-C', '<MAIN>', 'merge-base', 'abc1234', 'avalon/wt-1234abcd'],     # before the merge: is the branch behind main?
    ['<MAIN>/skills/dispatch/dispatch', 'wt', 'merge', 'wt-1234abcd', '--dir', '<MAIN>', '--request', 't1'],
    ['git', '-C', '<MAIN>', 'log', '--merges', '--first-parent', '--reverse', '--format=%H', "--grep=^Merge branch 'avalon/wt-1234abcd'$", 'abc1234..HEAD'],
    ['git', '-C', '<MAIN>', 'worktree', 'remove', '--force', '--force', '<COPY>'],       # the tests after the merge: in a copy, gone at the end
    ['git', '-C', '<MAIN>', 'worktree', 'add', '--detach', '--force', '<COPY>', '2226035'],
    ['git', '-C', '<MAIN>', 'worktree', 'remove', '--force', '--force', '<COPY>'],
]


class CardRepoTest(Base):
    def setUp(self):                            # the folders here are made up; what a project's folder must look like: test_own_project.py
        super().setUp()
        p = mock.patch.object(quest_runner, 'folder_wait', return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def _flow(self, t):
        self.built_with(t)
        self.finish('t1', 0, 'OK'); self.step(t, quota={'codex': False})
        self.finish('t1', 0, 'VERDICT: ACCEPT'); self.step(t); self.step(t)
        self.finish('t1', 0, 'OK')
        return self.step(t)

    def built_with(self, t):
        quest_runner.start(t, self.cfg, 1_800_000_000)
        self.finish('t1', 0, 'done\n\nworktree:wt-1234abcd(路徑 /tmp/wtpath,分支 avalon/wt-1234abcd)\n')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n',
                    'diff': '+x\n', 'rev-parse': 'abc1234\n', 'log': '2226035\n9999999\n'}
        self.step(t); self.step(t)

    def norm(self, x):
        return json.loads(json.dumps(x).replace(os.path.expanduser(paths.DEFAULTS['STATE'] + '/quest-runs/logs/t1.'), '@')
                          .replace(os.path.join(paths.WORKTREES, 'main-t1'), '<COPY>').replace(quest_runner.MAIN, '<MAIN>'))

    def test_no_project_card_runs_same_commands_as_before(self):
        a = self._flow(task())
        self.assertEqual((a['action'], a['step']), ('advance', 'done'))
        st = quest_runner.load('t1')
        self.assertEqual((st['project'], st['repo']), ('core', quest_runner.MAIN))
        record = r"\( \{ \S+ <MAIN>/orchestration/test_loops\.py tree \S+ @(?:test|verify)\.r1\.1800000000\.log\.tree; true; \} && (.*?) \)(?= </dev/null)"
        got = [(re.sub(record, r'\1', sh), cwd) for sh, cwd in self.norm([[l['sh'], l['cwd']] for l in self.launches])]
        self.assertEqual([' tree ' in l['sh'] for l in self.launches], [False, True, False, True])    # whole suite: the engine notes the tree first
        self.assertEqual(len(got), len(OLD_LAUNCHES))
        build, *rest = got
        self.assertEqual(build[0].count(' --dir <MAIN> '), 1)
        self.assertEqual((build[0].replace(' --dir <MAIN>', '', 1), build[1]), OLD_LAUNCHES[0])
        self.assertEqual(rest, OLD_LAUNCHES[1:])
        self.assertEqual(self.norm(self.cmds), OLD_RUNS)
        self.assertEqual(os.path.realpath(quest_runner.MAIN), os.path.realpath(paths.CORE))   # the default of dispatch --dir

    def test_old_state_without_repo_uses_main(self):
        self.assertEqual(quest_runner._repo({'id': 'x'}), quest_runner.MAIN)

    def test_other_project_uses_its_repo(self):
        other = dict(projects.get('core'), repo='/tmp/other-repo')
        with mock.patch.object(projects, 'load', return_value={'core': projects.get('core'), 'other': other}):
            self._flow(task(project='other'))
        self.assertIn('--dir /tmp/other-repo ', self.launches[0]['sh'])
        self.assertIn(' --worktree --branch main -- - ', self.launches[0]['sh'])
        self.assertIn([quest_runner.DISPATCH, 'wt', 'merge', 'wt-1234abcd', '--dir', '/tmp/other-repo', '--request', 't1', '--branch', 'main'], self.cmds)
        self.assertEqual(self.launches[-1]['cwd'], os.path.join(paths.WORKTREES, 'main-t1'))
        self.assertEqual([c for c in self.cmds if c[0] == 'git' and c[2] != '/tmp/other-repo'], [])

    def test_unknown_project_parks_before_build(self):
        a = quest_runner.start(task(project='nope'), self.cfg, 1_800_000_000)
        self.assertEqual(a['action'], 'park')
        self.assertIn('unknown project nope', a['reason'])
        self.assertEqual(self.launches, [])
        self.assertFalse(any('ask' in c for c in self.cmds))
        self.assertEqual(self.backlog_task()['status'], 'paused')
        self.assertIn('unknown project nope', self.backlog_task()['paused_reason'])

    def _residue(self):
        """The project does not exist and the park cannot be written: the state file stays among the running ones, without a repository."""
        with mock.patch.object(quest_runner, 'finish_task', side_effect=OSError('disk full')), self.assertRaises(OSError):
            quest_runner.start(task(project='other'), self.cfg, 1_800_000_000)
        self.assertNotIn('repo', quest_runner.load('t1'))
        self.set_state(step='build')            # what is left is a build that can be resumed

    def _tick(self, n):
        return quest_runner.advance_all({'t1': task(project='other')}, self.cfg, {}, 1_800_000_000 + 60 * n)

    def test_unfinished_park_of_unknown_project_never_builds_in_core(self):
        self._residue()
        with mock.patch.object(quest_runner, 'finish_task', side_effect=OSError('disk full')):
            for n in (1, 2):                    # the work list is still broken: wait, and raise nothing that would stop other cards
                self.assertEqual([a['action'] for a in self._tick(n)], ['wait'])
        self.assertEqual([a['action'] for a in self._tick(3)], ['park'])
        self.assertEqual(self.launches, [])
        self.assertIsNone(quest_runner.load('t1'))
        self.assertEqual(self.backlog_task()['status'], 'paused')
        self.assertIn('unknown project other', self.backlog_task()['paused_reason'])

    def test_unfinished_park_starts_in_its_own_repo_once_project_is_back(self):
        self._residue()
        with self._other():
            self.assertEqual([a['action'] for a in self._tick(1)], ['wait'])
            self.assertIsNone(quest_runner.load('t1'))      # the leftover is removed and the card is back in the queue
            self.assertEqual(self.launches, [])
            quest_runner.start(task(project='other'), self.cfg, 1_800_000_120)
        self.assertEqual(len(self.launches), 1)
        self.assertIn('--dir /tmp/other-repo ', self.launches[0]['sh'])

    def test_adopted_branch_without_repo_continues_in_its_own_repo(self):
        with mock.patch.object(quest_runner, 'finish_task', side_effect=OSError('disk full')), self.assertRaises(OSError):
            quest_runner.adopt(task(project='other'), 'wt-1234abcd', self.cfg, 1_800_000_000, wt_path='/tmp/wtpath')
        with self._other():
            self._tick(1)
        self.assertTrue(self.cmds)
        self.assertEqual([c for c in self.cmds if c[0] == 'git' and c[2] == quest_runner.MAIN], [])

    def _other(self, **kw):
        core = projects.get('core')
        other = dict(core, repo='/tmp/other-repo', **kw)
        return mock.patch.object(projects, 'load', return_value={'core': core, 'other': other})

    def test_manual_start_of_unknown_project_is_refused_and_parked(self):
        now, t = 1_800_000_000, task(project='nope', added=1_800_000_000 - 1000)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [t]}, f)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        snap = {'now': now, 'running': [], 'data_at': now, 'taipei_hm': '11:00', 'quota_ok': {'claude': True}, 'unmerged_count': 0,
                'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests([t])}
        tasks, busy = {'t1': dict(t)}, set()
        rid = quest_requests.submit(d, 'start', 't1', now=now)[1]
        with mock.patch.object(scheduler, 'quota_gate', return_value=None), \
                mock.patch.object(quest_requests, 'KEEP_S', float('inf')):     # answer files carry the real clock, not the fixed now
            acts = quest_requests.process(d, snap, self.cfg, tasks, busy, now, self.backlog)
        answer = quest_requests.status(d, rid)
        self.assertFalse(answer['ok'])
        self.assertIn('unknown project nope', answer['msg'])
        self.assertNotIn('undo_s', answer)
        self.assertEqual([a['action'] for a in acts], ['park'])
        self.assertEqual((snap['quests'][0]['state'], snap['running'], busy, self.launches), ('parked', [], set(), []))
        self.assertEqual((tasks['t1']['status'], self.backlog_task()['status']), ('paused', 'paused'))

    def _post_repo(self, body):
        """Another project with its own tracked checks/run.sh; runs what the post step starts and returns (repo, result of the advance)."""
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo, True)
        os.makedirs(os.path.join(repo, 'checks'))
        script = os.path.join(repo, 'checks', 'run.sh')
        with open(script, 'w') as f:
            f.write(f'#!/bin/sh\n{body}\n')
        os.chmod(script, 0o755)
        for a in (['init', '-q'], ['add', '.']):
            subprocess.run(['git', '-C', repo, *a], check=True, capture_output=True)
        t = task(project='other')
        t['contract']['post_merge'] = [{'action': 'run_once', 'argv': ['checks/run.sh', 'x']}]
        core = projects.get('core')
        with mock.patch.object(projects, 'load', return_value={'core': core, 'other': dict(core, repo=repo, deploy=None, build=None)}):
            self.assertIsNone(scheduler.live_gate(t, self.cfg, 0))      # the start gate does not look for this script in core
            self.assertEqual(self._flow(t)['step'], 'post')
            self.step(t)
            job, st = self.launches[-1], quest_runner.load('t1')
            self.assertEqual(job['cwd'], repo)
            subprocess.run(['bash', '-c', job['sh']], cwd=job['cwd'], check=True, timeout=60)
            with open(st['log']) as f:
                log = f.read()
            return repo, self.step(t), log

    def test_post_merge_script_runs_in_its_own_project(self):
        self.assertFalse(post_merge._tracked('checks/run.sh', quest_runner.MAIN))
        repo, a, log = self._post_repo('echo "$1" >ran.txt')
        self.assertEqual((a['action'], a['step']), ('advance', 'done'), log)
        with open(os.path.join(repo, 'ran.txt')) as f:
            self.assertEqual(f.read(), 'x\n')

    def test_failing_post_merge_script_still_rolls_back_its_own_project(self):
        repo, a, log = self._post_repo('exit 3')
        self.assertEqual((a['action'], a.get('rolled_back')), ('park', True), log)
        self.assertIn('run_once checks/run.sh exited 3', log)
        self.assertEqual([c[2] for c in self.cmds if c[0] == 'git' and c[3] == 'revert'], [repo])

    def test_core_scope_and_deploy_strings_unchanged(self):
        st = {'id': 'x'}
        self.assertEqual(quest_runner._proj(st)['test'], 'tests/run.sh')
        self.assertTrue(quest_runner._deploys({'files': ['hub-web/server.py']}))
        self.assertFalse(quest_runner._deploys({'files': ['orchestration/foo.py']}))
        self.git = {'diff --name-only': 'hub-web/index.src.html\nhub-web/index.html\n',
                    'diff --numstat': '3\t1\thub-web/index.src.html\n9\t9\thub-web/index.html\n'}
        quest_runner.start(task(), self.cfg, 1_800_000_000)
        self.finish('t1', 0, 'done\n\nworktree:wt-1234abcd(路徑 /tmp/wtpath,分支 avalon/wt-1234abcd)\n')
        self.step(task()); self.step(task())
        sh = self.launches[-1]['sh']
        parts = [shlex.split(p) for p in sh.split(' </dev/null')[0].removeprefix('( ').removesuffix(' )').split(' && ')]
        self.assertEqual((parts[0], parts[-1]), (['bash', '-c', 'python3 hub-web/build.py'], ['bash', '-c', 'tests/run.sh']))
        self.assertEqual(parts[1][1:], [f'{quest_runner.HERE}/wt_git.py', '/tmp/wtpath', quest_runner.MAIN, 'hub-web', 'build hub-web'])
        st = {'id': 'x', 'repo': quest_runner.MAIN}
        script = os.path.join(quest_runner._repo(st), quest_runner._proj(st)['deploy'])
        self.assertEqual((script, os.path.dirname(script)), (f'{quest_runner.MAIN}/hub-web/deploy.sh', f'{quest_runner.MAIN}/hub-web'))

    def test_project_without_deploy_or_build_is_done_after_verify(self):
        with self._other(deploy=None, build=None):
            a = self._flow(task(project='other'))
        self.assertEqual((a['action'], a['step']), ('advance', 'done'))
        self.assertFalse(any('deploy' in l['sh'] for l in self.launches))
        self.assertFalse(any('build.py' in l['sh'] for l in self.launches))

    def test_empty_build_outputs_makes_generated_html_out_of_scope(self):
        files = 'hub-web/index.html\n'
        self.git = {'diff --name-only': files, 'diff --numstat': '2\t0\thub-web/index.html\n'}
        st = {'id': 'x', 'wt': 'wt-1234abcd', 'max_diff': 150}
        self.assertIsNone(quest_runner.scope_check(st, ['orchestration/'])[0])
        with self._other(build_outputs=[]):
            st['project'] = 'other'
            why, _ = quest_runner.scope_check(st, ['orchestration/'])
        self.assertIn('outside allowed_paths', why or '')
FAKE_DISPATCH = r'''#!/bin/bash
a=("$@"); dir=""; for i in "${!a[@]}"; do [ "${a[$i]}" = --dir ] && dir="${a[$((i+1))]}"; done
if [ "$1" = wt ] && [ "$2" = merge ]; then
  exec git -C "$dir" merge --no-ff --no-edit -m "Merge branch 'avalon/$3'" "avalon/$3"
elif [ "$1" = ask ] && [[ " $* " == *" --kind review "* ]]; then echo "VERDICT: ACCEPT"
elif [ "$1" = ask ]; then
  wt=wt-deadbeef; p="$FAKE_WT_ROOT/$wt"
  git -C "$dir" worktree add -q -b "avalon/$wt" "$p" main && echo hello >"$p/demo.txt" && git -C "$p" add demo.txt && git -C "$p" commit -qm "add demo.txt"
  echo "done"; echo; echo "worktree:$wt(路徑 $p,分支 avalon/$wt)"
else exit 2; fi
'''


class DemoProjectE2E(unittest.TestCase):

    def git(self, *a, repo=None):
        return subprocess.run(['git', '-C', repo or self.repo, *a], capture_output=True, text=True, check=True).stdout.strip()

    def setUp(self):
        _util.hub_folder(self)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.repo = os.path.join(d, 'demo')
        os.makedirs(self.repo)
        env = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
               'FAKE_WT_ROOT': os.path.join(d, 'wts')}
        mock.patch.dict(os.environ, env).start(); self.addCleanup(mock.patch.stopall)
        self.git('init', '-q', '-b', 'main')
        open(os.path.join(self.repo, 'ok.sh'), 'w').write('exit 0\n')
        self.git('add', '.'); self.git('commit', '-qm', 'init')
        self.dispatch = os.path.join(d, 'dispatch')
        open(self.dispatch, 'w').write(FAKE_DISPATCH); os.chmod(self.dispatch, 0o755)
        self.backlog = os.path.join(d, 'tasks.json')
        t = self.task = task(project='demo', contract={'done_when': 'demo.txt exists', 'allowed_paths': ['demo.txt'], 'max_diff_lines': 10,
                                           'verify': 'ok', 'not_doing': 'none', 'hardcode_guard': False})
        json.dump({'tasks': [t]}, open(self.backlog, 'w'))
        shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
        demo = dict(projects.get('core'), repo=self.repo, test='sh ok.sh', build=None, deploy=None, build_outputs=[])
        for q in (mock.patch.object(projects, 'load', return_value={'core': projects.get('core'), 'demo': demo}),
                  mock.patch.object(quest_runner, 'DISPATCH', self.dispatch), mock.patch.object(quest_runner, 'BACKLOG', self.backlog),
                  mock.patch.object(paths, 'WORKTREES', os.path.join(d, 'wts'), create=True)):
            q.start()

    def test_card_walks_every_step_and_merges_into_demo_main(self):
        core_before, cfg = self.git('rev-parse', 'HEAD', repo=quest_runner.MAIN),  dict(task_cfg_base, live_grades=['simple'], ladder={'models': {}, 'vendors': [], 'max_diff': {'simple': 200}})
        quest_runner.start(self.task, cfg, time.time()); steps, deadline = ['build'], time.time() + 60
        while quest_runner.load('t1') and time.time() < deadline:
            quest_runner.advance(quest_runner.load('t1'), self.task, cfg, {}, time.time())
            st = quest_runner.load('t1')
            steps += [st['step']] if st and st['step'] != steps[-1] else []
            time.sleep(0.05)
        self.assertEqual(steps, ['build', 'scope', 'test', 'review', 'merge', 'verify', 'done'])    # 1. all steps, in order
        self.assertIn("Merge branch 'avalon/wt-deadbeef'", self.git('log', '--merges', '--format=%s', 'main'))   # 2.
        self.assertEqual(self.git('rev-parse', 'HEAD', repo=quest_runner.MAIN), core_before)               # 3.
        logs = os.listdir(quest_runner.state_dir('logs'))
        self.assertEqual([n for n in logs if '.deploy.' in n or '.post.' in n], [])                        # 4. no deploy


if __name__ == '__main__':
    unittest.main()

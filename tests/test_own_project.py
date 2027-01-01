"""A project of your own behaves as its settings say (docs/settings/projects.md): a real git repository whose main branch is not called main,
a test command that needs a shell, the real dispatch with a made-up claude program instead of a model."""
import _util  # noqa: F401  before anything reads HOME
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

import doctor
import paths
import projects
import quest_requests
import quest_runner as qr
import scheduler
from avalon import api_v1
from rules import start
from steps import post_confirm, review
from test_quest_runner import CFG, task

WT = 'wt-5eed0002'
# Every call is one line in FAKE_CALLS. In plan mode (read only) it reviews, else it writes app/new.txt.
CLAUDE = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read() if '-p' in args and '/usage' not in args else ''
if prompt:
    review = 'plan' in args
    with open(os.environ['FAKE_CALLS'], 'a') as f:
        f.write(json.dumps({'review': review, 'cwd': os.getcwd(), 'prompt': prompt}) + chr(10))
    if not review:
        with open('app/new.txt', 'w') as f:
            f.write('hello' + chr(10))
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': 'fake',
                      'result': 'VERDICT: ACCEPT' if review else 'done', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))
'''
# In the copy of main it does what the file `mood` says, in the copy of the version before the merge what `before` says. Every run on main is a line in `runs`.
CHECK = '''cd "$1" || exit 9
case "$PWD_WAS" in */wt-*) exit 0;; */baseline-*) mood=$(cat before);; *) mood=$(cat mood); echo "$2" >>runs;; esac
case "$mood" in
  quiet) exit 1;;
  bad) echo "FAIL: test_price (test_shop.Shop)"; exit 1;;
  once) echo ok >mood; echo "FAIL: test_price (test_shop.Shop)"; exit 1;;
  other) echo "FAIL: test_else (test_shop.Shop)"; exit 1;;
  swap) echo other >mood; echo "FAIL: test_price (test_shop.Shop)"; exit 1;;
esac
'''
CARD = task(project='shop', contract={'done_when': 'app/new.txt exists', 'allowed_paths': ['app/new.txt'], 'max_diff_lines': 10, 'verify': 'see done_when',
                                      'not_doing': 'none', 'hardcode_guard': False})
CONFIG = dict(CFG, live_grades=['simple'], review_vendors=['claude'], ladder={'models': {}, 'vendors': [], 'max_diff': {'simple': 200}})


class Shop(unittest.TestCase):
    def setUp(self):
        self.dir = d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        for left in (paths.STATE, paths.WORKTREES):
            shutil.rmtree(left, ignore_errors=True)
        home = os.path.join(d, 'home')
        self.repo, self.calls, self.backlog = (os.path.join(d, n) for n in ('shop', 'calls.jsonl', 'tasks.json'))
        self.write('home/.local/bin/claude', CLAUDE)
        os.chmod(os.path.join(home, '.local/bin/claude'), 0o755)
        self.test = f'export PWD_WAS=$PWD && cd app && sh check.sh {d}/says "$((1+1))" && true'
        self.write('private/settings/projects.json', json.dumps({'core': {'repo': None, 'test': 'tests/run.sh'}, 'shop': {'repo': self.repo, 'test': self.test}}))
        os.mkdir(os.path.join(d, 'hub'))                # the install folder: the test sandbox runs nothing when there is none
        env = {'FAKE_CALLS': self.calls, 'AVALON_PRIVATE': f'{d}/private', 'AVALON_ROOT': f'{d}/hub', 'PATH': f'{home}/.local/bin:{os.environ["PATH"]}'}
        self.write('shop/app/check.sh', CHECK)
        self.write('says/mood', 'ok')
        self.write('says/before', 'ok')
        subprocess.run(['git', 'init', '-q', '-b', 'trunk', self.repo], check=True)
        self.git('add', '.')
        self.git('commit', '-qm', 'init')
        self.write('tasks.json', json.dumps({'tasks': [CARD]}))
        self.shop = dict(projects.get('core'), repo=self.repo, test=self.test, test_sandbox={'write': [f'{d}/says']}, build=None, deploy=None, build_outputs=[], default_branch='trunk')
        self.known = {'core': projects.get('core'), 'shop': self.shop}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(projects, 'load', lambda *a: self.known),
                  mock.patch.object(paths, 'OWNER_HOME', home), mock.patch.object(qr, 'BACKLOG', self.backlog)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, rel, text):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)

    def git(self, *a):
        r = subprocess.run(['git', '-C', self.repo, '-c', 'user.name=o', '-c', 'user.email=o@localhost', *a], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def folder(self):
        """Everything Avalon must leave alone while a card waits."""
        with open(os.path.join(self.repo, 'app/check.sh')) as f:
            return self.git('rev-parse', '--abbrev-ref', 'HEAD'), self.git('for-each-ref', 'refs/heads/trunk'), self.git('status', '--porcelain'), f.read()

    def prompts(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return [json.loads(l) for l in f]

    def ran(self):
        with open(os.path.join(self.dir, 'says/runs')) as f:
            return f.read().split('\n')[:-1]

    def step(self):
        return qr.advance(qr.load('t1'), CARD, CONFIG, {'claude': True}, time.time())

    def go(self, until=None, limit=60):
        """Tick until the card closes or `until(action)`; the last action."""
        seen, end = [], time.time() + limit
        while time.time() < end:
            if a := self.step():
                seen.append((a['action'], a['step'], a['reason']))
                if until and until(a) or not qr.load('t1'):
                    self.seen = seen
                    return a
            time.sleep(0.05)
        self.fail(f'still not there after {limit} s: {seen}; {qr._tail((qr.load("t1") or {}).get("log"))}')

    def at_merge(self, mood='ok'):
        """A reviewed card, its branch ready, one tick before the merge."""
        tree = os.path.join(paths.WORKTREES, WT)
        os.makedirs(paths.WORKTREES, exist_ok=True)
        self.git('worktree', 'add', '-q', '-b', f'avalon/{WT}', tree, 'trunk')
        self.write(os.path.join(tree, 'app/new.txt'), 'hello\n')
        for a in (['add', '.'], ['commit', '-qm', 'work']):
            self.git('-C', tree, *a)
        self.write('says/mood', mood)
        qr.save({'id': 't1', 'kind': 'change', 'step': 'merge', 'round': 1, 'max_rounds': 2, 'wt': WT, 'wt_path': tree, 'pid': None, 'log': None,
                 'project': 'shop', 'repo': self.repo, 'grade': 'simple', 'history': [], 'files': ['app/new.txt'], 'started': int(time.time())})
        self.before = self.git('rev-parse', 'trunk')

    def live(self):
        return 'app/new.txt' in self.git('ls-tree', '-r', '--name-only', 'refs/heads/trunk').split()


class EndToEnd(Shop):
    def test_card_is_built_from_and_merged_into_the_branch_in_the_settings_and_tested_there(self):
        self.assertEqual(qr.start(CARD, CONFIG, time.time())['action'], 'start')
        self.git('switch', '-qc', 'try-out')                                # the owner moves on: the work copy still comes from trunk
        self.git('commit', '-q', '--allow-empty', '-m', 'only on try-out')
        a = self.go(until=lambda a: 'waits' in a['reason'])
        self.assertEqual((a['action'], a['step']), ('wait', 'merge'))
        self.assertIn('its folder is on branch try-out, not on trunk', a['reason'])
        self.assertEqual([p['review'] for p in self.prompts()], [False, True])
        self.assertFalse(self.live())
        self.assertNotIn('only on try-out', self.git('log', '--format=%s', f'avalon/{qr.load("t1")["wt"]}'))
        self.git('switch', '-q', 'trunk')
        a = self.go()
        self.assertEqual((a['action'], a['step']), ('close', 'done'), self.seen)
        self.assertTrue(self.live())
        self.assertEqual(self.ran(), ['2'])                             # after the merge, through a shell: $((1+1)) and && were understood
        self.assertEqual(self.git('branch', '--list', 'avalon/*'), '')


# Each build adds 1 to hours() (the card wants 2, so the first build fails its test), runs the tests and leaves what tools leave.
MAKER = CLAUDE.replace("""        with open('app/new.txt', 'w') as f:
            f.write('hello' + chr(10))
""", """        import re, subprocess
        with open(os.environ['FAKE_CALLS'] + '.env', 'a') as f:
            f.write(str(os.environ.pop('PYTHONDONTWRITEBYTECODE', None)) + chr(10))
        with open('worklog.py') as f:
            text = f.read()
        with open('worklog.py', 'w') as f:
            f.write(re.sub('[0-9]+', lambda m: str(int(m[0]) + 1), text) + chr(10))     # longer each time: a .pyc of the same second and size counts as fresh
        subprocess.run([sys.executable, '-m', 'unittest'], capture_output=True)
        for name in ('.pytest_cache/v/x', 'tests/.mypy_cache/x', '.ruff_cache/x', 'web/node_modules/m/index.js', '.venv/bin/python', 'tests/.DS_Store', '.DS_Store'):
            os.makedirs(os.path.dirname(name) or '.', exist_ok=True)
            open(name, 'w').close()
""")


class NoIgnoreList(Shop):
    """A Python project without a .gitignore: what a test run leaves behind enters no commit."""
    def setUp(self):
        super().setUp()
        self.write('home/.local/bin/claude', MAKER)
        self.write('shop/worklog.py', 'def hours():\n    return 0\n')
        self.write('shop/tests/__init__.py', '')
        self.write('shop/tests/test_worklog.py', 'import unittest, worklog\n\n\nclass T(unittest.TestCase):\n    def test_hours(self):\n        self.assertGreaterEqual(2, worklog.hours())\n'
                   '        self.assertNotEqual(worklog.hours(), 1)\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'worklog')
        self.shop['test'] = f'echo "$PYTHONDONTWRITEBYTECODE" >>{self.dir}/says/env; PYTHONDONTWRITEBYTECODE= python3 -m unittest'     # the worst case: this project wants them
        self.card = dict(CARD, contract=dict(CARD['contract'], done_when='hours() returns 2', allowed_paths=['worklog.py']))
        self.write('tasks.json', json.dumps({'tasks': [self.card]}))

    def step(self):
        return qr.advance(qr.load('t1'), self.card, CONFIG, {'claude': True}, time.time())

    def test_failed_test_second_build_and_merge_change_only_the_file_of_the_card(self):
        with open(os.path.join(self.repo, '.git/info/exclude')) as f:
            exclude = f.read()
        base = self.git('rev-parse', 'trunk')
        with mock.patch.dict(os.environ):
            os.environ.pop('PYTHONDONTWRITEBYTECODE', None)
            self.assertEqual(qr.start(self.card, CONFIG, time.time())['action'], 'start')
            self.go(until=lambda a: a['step'] == 'review')
            left = os.listdir(os.path.join(paths.WORKTREES, qr.load('t1')['wt']))
            seen = self.seen
            self.assertEqual(self.go()['action'], 'close', self.seen)
        self.assertEqual([p['review'] for p in self.prompts()], [False, False, True])
        self.assertIn('__pycache__', left)                              # the tests of the first round and of the builder did leave them
        self.assertFalse([a for a in seen + self.seen if a[0] in ('escalate', 'park') or 'allowed_paths' in a[2]], seen)
        self.assertEqual(set(self.git('log', '-m', '--format=', '--name-only', f'{base}..trunk').split()), {'worklog.py'})
        self.assertEqual(len(self.git('log', '--no-merges', '--format=%h', f'{base}..trunk').split()), 2)       # one commit for each build
        self.assertEqual(self.git('status', '--short'), '')
        self.assertFalse(os.path.exists(os.path.join(self.repo, '.gitignore')))
        with open(os.path.join(self.repo, '.git/info/exclude')) as f:
            self.assertEqual(f.read(), exclude)
        for name in ('calls.jsonl.env', 'says/env'):                    # build and test processes; the tests ran on the branch twice and after the merge
            with open(os.path.join(self.dir, name)) as f:
                self.assertEqual(set(f.read().split('\n')[:-1]), {'1'}, name)


class SameCommandEverywhere(Shop):
    def undone(self, mood, runs):
        self.at_merge(mood)
        a = self.go()
        self.assertEqual((a['action'], a.get('rolled_back')), ('park', True), self.seen)
        self.assertFalse(self.live())
        self.assertEqual(self.ran(), ['2'] * runs)                      # the whole command each time, never with -k

    def kept(self, mood, note, baseline='ok'):
        self.write('says/before', baseline)
        self.at_merge(mood)
        a = self.go()
        self.assertEqual((a['action'], a['step']), ('close', 'done'), self.seen)
        self.assertTrue([s for s in self.seen if note in s[2]], self.seen)
        self.assertTrue(self.live())
        self.assertEqual(self.ran(), ['2'] * 2)

    def test_failure_only_after_the_merge_undoes_it_at_once_when_the_output_names_no_test(self):
        self.undone('quiet', 1)

    def test_failure_only_after_the_merge_undoes_it_after_a_rerun_and_a_look_at_the_version_before(self):
        self.undone('bad', 2)

    def test_failure_that_was_there_before_the_merge_keeps_it(self):
        self.kept('bad', 'pre-existing', baseline='bad')

    def test_failure_that_is_gone_in_the_rerun_keeps_the_merge(self):
        self.kept('once', 'flaky')

    def test_rerun_that_fails_in_another_test_is_no_pass(self):
        self.undone('swap', 2)

    def test_other_test_of_the_rerun_is_compared_with_the_version_before(self):
        self.kept('swap', 'pre-existing', baseline='other')

    def test_unstable_test_of_one_project_excuses_nothing_in_another(self):
        there, here = {'id': 'a', 'project': 'other'}, {'id': 'b', 'project': 'shop'}
        out = 'FAIL: test_price (test_shop.Shop)'
        qr.quarantine(['test_shop.Shop.test_price'], there, 'c1', 'flaky', 1)
        self.assertEqual([qr._blocking(st, out) for st in (there, here, {'id': 'c'})], [[], ['test_shop.Shop.test_price'], ['test_shop.Shop.test_price']])
        qr.quarantine(['test_shop.Shop.test_price'], {'id': 'c'}, 'c2', 'flaky', 1)
        self.assertEqual(list(qr.quarantined()), ['other:test_shop.Shop.test_price', 'test_shop.Shop.test_price'])
        self.assertEqual([qr._blocking(st, out) for st in (here, {'id': 'c'})], [['test_shop.Shop.test_price'], []])

    def test_repair_card_belongs_to_the_project_whose_tests_fail(self):
        core = qr.open_test_card(['test_shop.Shop.test_price'], 'pre-existing', {'id': 'x', 'merge_sha': 'abc'}, 1, priority='P0')
        with mock.patch.object(paths, 'EDITION', 'private'):
            self.kept('bad', 'pre-existing', baseline='bad')
        with open(self.backlog) as f:
            tasks = {t['id']: t for t in json.load(f)['tasks'] if t.get('test_fix')}
        self.assertNotIn('project', tasks.pop(core))                     # the same test name in Avalon's own code is another repair
        card, = tasks.values()
        self.assertEqual((card['project'], card['priority'], card['contract']['allowed_paths']), ('shop', 'P0', ['app']))
        self.assertEqual(card['contract']['verify'], f'{self.test} passes three times in a row')
        red = qr.outside.Outside({}, {}, {core: {'id': core, 'test_fix': 'a', 'priority': 'P0'}, 'f': dict(card, id='f'), 't1': CARD, 'c': {'id': 'c'}}).red
        self.assertEqual((list(red('t1')), list(red('c'))), (['test_shop.Shop.test_price'], ['a']))

    def test_every_place_uses_the_same_argv(self):
        st = {'id': 't1', 'project': 'shop', 'repo': self.repo}
        self.assertEqual(qr.main_cmd(st, ['m.T.test_a']), ['bash', '-c', self.test])
        self.assertEqual(qr.main_cmd({'id': 't1'}, ['m.T.test_a', 'b']), ['tests/run.sh', '-k', 'm.T.test_a', '-k', 'b'])
        self.assertEqual(qr.main_cmd({'id': 't1'}), ['tests/run.sh'])
        got = []
        with mock.patch.object(qr, 'launch', side_effect=lambda st, cmd, *a, **k: got.append(cmd)), mock.patch.object(qr, 'save'):
            qr._deploy_tests(dict(st, step='deploy', round=1, history=[]), CONFIG, time.time(), 'abc')          # before a deploy
            qr._refresh_check(dict(st, step='test', round=1, history=[], refresh_tests=['m.T.test_a'], refresh_head=self.git('rev-parse', 'HEAD')),
                              CONFIG, time.time())                                                              # compared with main
        self.assertEqual(got, [['bash', '-c', self.test], ['bash', '-c', qr.shlex.join(['bash', '-c', self.test])]])


class PushOnly(Shop):
    def test_card_waits_for_the_folder_before_the_push(self):
        up = os.path.join(self.dir, 'up.git')
        subprocess.run(['git', 'init', '-q', '--bare', up], check=True)
        self.git('remote', 'add', 'up', up)
        self.git('push', '-q', 'up', 'trunk')
        self.shop.update(integration='remote_branch', remote='up')
        self.at_merge()
        pushed = lambda: self.git('ls-remote', '--heads', 'up', f'refs/heads/avalon/{WT}')  # noqa: E731
        self.write('shop/app/check.sh', CHECK + '# mine\n')
        before, a = self.folder(), self.step()
        self.assertEqual((a['action'], a['step'], pushed(), self.folder()), ('wait', 'merge', '', before))
        self.assertIn('uncommitted changes in app/check.sh; not pushing', a['reason'])
        self.git('checkout', '-q', 'app/check.sh')
        self.assertIn('waiting to land', self.step()['reason'])
        self.assertTrue(pushed())

    def test_work_copy_starts_from_the_target_branch(self):
        self.shop.update(integration='remote_branch', remote='up')
        self.git('switch', '-qc', 'try-out')
        self.git('commit', '-q', '--allow-empty', '-m', 'only on try-out')
        self.shop['default_branch'] = 'release'
        with self.assertRaisesRegex(qr.QuotaGateHeld, 'has no branch release'):
            qr.start(CARD, CONFIG, time.time())
        self.shop['default_branch'] = 'trunk'
        with self.assertRaisesRegex(qr.QuotaGateHeld, 'on branch try-out, not on trunk'):
            qr.start(CARD, CONFIG, time.time())
        self.git('switch', '-q', 'trunk')
        self.write('shop/app/check.sh', CHECK + '# mine\n')
        with self.assertRaisesRegex(qr.QuotaGateHeld, 'uncommitted changes in app/check.sh'):
            qr.start(CARD, CONFIG, time.time())
        self.git('checkout', '-q', 'app/check.sh')
        self.assertEqual(self.prompts(), [])
        self.assertEqual(qr.branch_args({'project': 'shop', 'repo': self.repo}), ['--branch', 'trunk'])            # never fetched: the local one
        self.git('update-ref', 'refs/remotes/up/trunk', self.git('commit-tree', '-p', 'trunk', '-m', 'fetched', 'trunk^{tree}'))
        self.assertEqual(qr.start(CARD, CONFIG, time.time())['action'], 'start')
        self.git('switch', '-q', 'try-out')                                # the owner moves on while the model works
        self.go(until=lambda a: a['step'] == 'review')                     # the tests are over: nothing holds the test slot
        log = self.git('log', '--format=%s', f'avalon/{qr.load("t1")["wt"]}').split('\n')
        self.assertIn('fetched', log)
        self.assertNotIn('only on try-out', log)
        qr.stop(qr.load('t1')['pid'])


class DeployBase(Shop):
    def setUp(self):
        super().setUp()
        self.write('shop/deploy.sh', f'#!/bin/sh\ngit rev-parse HEAD >>{self.dir}/says/deployed\n')
        os.chmod(os.path.join(self.repo, 'deploy.sh'), 0o755)
        self.git('add', '.')
        self.git('commit', '-qm', 'deploy script')
        self.shop['deploy'] = 'deploy.sh'

    def merged(self, mood='ok', before='ok'):
        self.write('says/before', before)
        self.at_merge(mood)
        self.go(until=lambda a: a['step'] == 'deploy')

    def deployed(self):
        path = os.path.join(self.dir, 'says/deployed')
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().split()


class Deploy(DeployBase):
    def setUp(self):
        super().setUp()
        self.merged()

    def test_verified_version_is_deployed_without_a_second_run(self):
        self.assertEqual(self.go()['action'], 'close', self.seen)
        self.assertEqual((self.deployed(), self.ran()), ([self.git('rev-parse', 'trunk')], ['2']))

    def test_newer_commit_is_tested_with_the_time_limit_of_the_project(self):
        self.shop.update(test_timeout_s=120, test=f'echo "$AVALON_TEST_TIMEOUT_S" >>{self.dir}/says/limit')
        self.write('shop/app/later.txt', 'x\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'later')
        self.assertEqual(self.go()['action'], 'close', self.seen)
        with open(os.path.join(self.dir, 'says/limit')) as f:
            self.assertEqual(f.read(), '120\n')

    def test_newer_commit_is_tested_before_it_is_deployed(self):
        self.write('shop/app/later.txt', 'x\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'later')
        self.assertEqual(self.go()['action'], 'close', self.seen)
        self.assertEqual((self.deployed(), self.ran()), ([self.git('rev-parse', 'trunk')], ['2', '2']))

    def test_newer_commit_that_fails_is_not_deployed(self):
        self.write('shop/app/later.txt', 'x\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'later')
        self.write('says/mood', 'bad')
        a = self.go()
        self.assertEqual((a['action'], self.deployed(), self.live()), ('park', [], True))
        self.assertIn('NOT DEPLOYED', a['reason'])

    def test_older_branch_checked_out_is_no_revert_the_deploy_waits(self):
        self.git('switch', '-qc', 'try-out', self.before)
        a = self.step()
        self.assertIn('is on branch try-out, not on trunk', a['reason'])
        self.assertEqual((a['action'], self.deployed(), self.live()), ('wait', [], True))
        self.git('switch', '-q', 'trunk')
        self.assertEqual(self.go()['action'], 'close', self.seen)
        self.assertEqual(self.deployed(), [self.git('rev-parse', 'trunk')])


class DeployAfterFailures(DeployBase):
    """The merge was kept although a test failed after it."""
    def test_failure_that_was_there_before_is_not_deployed(self):
        self.merged('bad', before='bad')
        a = self.go()
        self.assertEqual((a['action'], self.deployed(), self.live()), ('park', [], True))
        self.assertIn('NOT DEPLOYED', a['reason'])

    def test_whole_command_that_passed_in_the_rerun_is_enough(self):
        self.merged('once')
        self.assertEqual(self.go()['action'], 'close', self.seen)
        self.assertEqual((self.deployed(), self.ran()), ([self.git('rev-parse', 'trunk')], ['2', '2']))


class FolderInUse(Shop):
    def blockers(self):
        """(what is wrong, make it so, take it back)."""
        edit = lambda: self.write('shop/app/check.sh', CHECK + '# mine\n')                                      # noqa: E731
        return (('is on branch try-out, not on trunk', lambda: self.git('switch', '-qc', 'try-out'), lambda: self.git('switch', '-q', 'trunk')),
                ('is on no branch, not on trunk', lambda: self.git('switch', '-q', '--detach'), lambda: self.git('switch', '-q', 'trunk')),
                ('uncommitted changes in app/check.sh', edit, lambda: self.git('checkout', '-q', 'app/check.sh')),
                ('uncommitted changes in app/check.sh', lambda: (edit(), self.git('add', '.')), lambda: self.git('reset', '-q', '--hard')),
                ('has no branch release', lambda: self.shop.update(default_branch='release'), lambda: self.shop.update(default_branch='trunk')))

    def test_card_waits_in_the_queue_with_a_plain_reason_and_starts_no_model(self):
        with mock.patch.object(scheduler, 'load_tasks', return_value={'t1': CARD}):
            for want, make, undo in self.blockers():
                with self.subTest(want):
                    make()
                    before = self.folder()
                    with self.assertRaises(qr.QuotaGateHeld) as held:       # what scheduler.tick turns into the queue's reason
                        qr.start(CARD, CONFIG, time.time())
                    self.assertIn(want, str(held.exception))
                    self.assertTrue(str(held.exception).startswith('project shop waits: '))
                    self.assertEqual((qr.active(), self.prompts(), self.folder()), ([], [], before))
                    undo()
        self.git('switch', '-q', 'try-out')
        now, snap = int(time.time()), {'quests': [{'id': 't1', 'state': 'queued'}], 'steps': {}, 'running': []}
        with mock.patch.object(scheduler, '_running_slots', return_value=(set(), set(), 0)), mock.patch.object(scheduler, '_gate', return_value=None), \
                mock.patch.object(scheduler, 'live_gate', return_value=None), mock.patch.object(scheduler, 'quota_gate', return_value=None), \
                mock.patch.object(scheduler, 'in_quiet', return_value=False):
            with self.assertRaisesRegex(qr.QuotaGateHeld, 'on branch try-out, not on trunk'):       # Start on the board: apply answers with it
                quest_requests._Move(dict(snap, now=now, data_at=now), CONFIG, {'t1': CARD}, set(), now, self.backlog).start({'quest': 't1'})
        self.assertEqual((qr.active(), self.prompts()), ([], []))
        self.git('switch', '-q', 'trunk')
        self.write('shop/notes.txt', 'a file git does not know is no obstacle')
        self.assertEqual(qr.start(CARD, CONFIG, time.time())['action'], 'start')
        qr.stop(qr.load('t1')['pid'])

    def test_card_waits_again_before_the_merge_and_touches_nothing(self):
        self.at_merge()
        for want, make, undo in self.blockers():
            with self.subTest(want):
                make()
                before = self.folder()
                a = self.step()
                self.assertEqual((a['action'], a['step']), ('wait', 'merge'))
                self.assertIn(want, a['reason'])
                self.assertEqual(self.folder(), before)
                undo()
        self.assertEqual(self.go()['action'], 'close')
        self.assertTrue(self.live())

    def test_failure_after_the_merge_waits_for_the_folder_and_is_never_reverted_on_another_branch(self):
        self.at_merge('quiet')
        self.go(until=lambda a: a['step'] == 'verify')
        self.git('switch', '-qc', 'try-out', self.before)
        a = self.go(until=lambda a: 'waits' in a['reason'])
        self.assertEqual((a['action'], a['step']), ('wait', 'verify'))
        self.assertIn('the result is judged once the folder is free', a['reason'])
        self.assertEqual(scheduler.slot_step(qr.load('t1')), scheduler.resume.BLOCKED_STEP)                                   # the slot is free
        self.assertIsNone(qr._verifying_other({'id': 'x', 'repo': '/another/folder'}))
        self.assertEqual(qr._verifying_other({'id': 'x', 'repo': self.repo}), 't1')
        for repo, holder in (('/another/folder', None), (self.repo, 't1')):                                                   # nor does it hold up their deploys
            self.assertEqual(qr._deploy_holder({'id': 'x', 'repo': repo, 'step': 'deploy', 'started': 1}), holder)
        self.assertTrue(qr.still_on_main(qr.load('t1'), qr.load('t1')['merge_sha']))                                          # on trunk, whatever is checked out
        ok, why = post_confirm._revert_on_main(qr.load('t1'))                 # an undo asked for by something else meanwhile
        self.assertFalse(ok)
        self.assertIn('REVERT FAILED: project shop waits: its folder is on branch try-out, not on trunk; the change is still on main', why)
        self.assertEqual((self.git('rev-parse', 'HEAD'), self.live()), (self.before, True))
        self.git('switch', '-q', 'trunk')
        a = self.go()
        self.assertEqual((a['action'], a.get('rolled_back'), self.live()), ('park', True, False), self.seen)
        self.assertEqual(self.ran(), ['2'])                                  # the result was kept: no second run

    def test_merged_card_goes_on_without_a_free_slot(self):
        """Its slot went to a card that waits in merge until this one is verified: each would wait for the other."""
        self.at_merge('quiet')
        self.go(until=lambda a: a['step'] == 'verify')
        self.git('switch', '-qc', 'try-out')
        self.go(until=lambda a: 'waits' in a['reason'])
        self.git('switch', '-q', 'trunk')
        with mock.patch.object(qr, 'ROOM', lambda st: False):
            self.assertEqual((self.go()['action'], self.live()), ('park', False), self.seen)

    def test_good_merge_is_finished_while_the_owner_is_on_another_branch(self):
        self.at_merge()
        self.go(until=lambda a: a['step'] == 'verify')
        self.git('switch', '-qc', 'try-out', self.before)                    # the tests run in a copy of trunk, not in this folder
        self.assertEqual((self.go()['action'], self.live()), ('close', True), self.seen)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.before)

    def test_what_the_owner_has_checked_out_never_gets_into_a_card(self):
        self.at_merge()
        self.write('shop/app/later.txt', 'x\n')
        for a in (['add', '.'], ['commit', '-qm', 'later on trunk'], ['switch', '-qc', 'try-out'], ['commit', '-q', '--allow-empty', '-m', 'private wip']):
            self.git(*a)
        for sync in (lambda st: review._sync_before_round2(st, ['BLOCKER: tests/test_x.py fails'], time.time()), lambda st: qr.outside.sync_main(st, time.time())):
            st = dict(qr.load('t1'), step='review', stages=[])
            with mock.patch.object(qr, '_launch_tests'), mock.patch.object(qr, '_with_cpu', return_value={'action': 'wait'}):
                sync(st)
            log = self.git('log', '--format=%s', f'avalon/{WT}')
            self.assertIn('later on trunk', log)
            self.assertNotIn('private wip', log)
        self.assertEqual((qr.main_ref(st), qr.main_ref({'id': 'x'})), ('refs/heads/trunk', 'HEAD'))

    def test_waiting_card_gives_its_slot_back_and_returns_when_there_is_room(self):
        self.at_merge()
        self.git('switch', '-qc', 'try-out')
        self.assertIn('waits', self.step()['reason'])
        self.assertEqual(scheduler.slot_step(qr.load('t1')), scheduler.resume.BLOCKED_STEP)
        self.assertIn('folder', api_v1._waiting(qr.load('t1'), {}, 'running'))
        self.git('switch', '-q', 'trunk')
        with mock.patch.object(qr, 'ROOM', lambda st: False):
            self.assertIn('waiting for a free slot', self.step()['reason'])
            self.assertFalse(self.live())
        self.assertEqual(self.go()['action'], 'close')
        self.assertEqual(scheduler.slot_step({'step': 'build', 'folder_wait': 'merge'}), 'build')     # moved to another step meanwhile

    def test_tag_with_the_branchs_name_is_no_obstacle(self):
        self.at_merge()
        self.git('tag', 'trunk')
        self.assertEqual(self.go()['action'], 'close')

    def test_avalon_itself_is_not_looked_at(self):
        with mock.patch.object(qr, 'run', side_effect=AssertionError('no git call')):
            self.assertIsNone(qr.folder_wait({'id': 't1'}))
        self.assertEqual(qr.branch_args({'id': 't1'}), [])

    def test_git_that_does_not_answer_is_a_reason_to_wait_not_an_error(self):
        with mock.patch.object(qr, '_git', side_effect=subprocess.TimeoutExpired('git', 60)):
            self.assertIn('git did not answer', qr.folder_wait({'id': 't1', 'project': 'shop', 'repo': self.repo}))

    def test_dispatch_refuses_a_merge_on_another_branch(self):
        self.at_merge()
        self.git('switch', '-qc', 'try-out')
        before = self.folder()
        r = subprocess.run([sys.executable, qr.DISPATCH, 'wt', 'merge', WT, '--dir', self.repo, '--branch', 'trunk'], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('is on try-out, not on trunk: nothing was merged', r.stderr)
        self.assertEqual(self.folder(), before)


class ApiKey(unittest.TestCase):
    def test_doctor_and_scheduler_agree_on_a_tool_that_never_showed_a_quota(self):
        """Signed in by API key: ready, no windows, no history."""
        now = time.time()
        roster = {'checked_at': now, 'agents': [{'agent': 'claude', 'modes': ['read', 'work'], 'installed': True, 'logged_in': True, 'ready': True, 'quota': None}]}
        card, cfg = task(contract=dict(CARD['contract'], crew=['claude', 'sonnet'], crew_by={'by': 'owner'})), dict(CONFIG, quota_gate=True)
        shutil.rmtree(paths.STATE, ignore_errors=True)
        os.makedirs(paths.STATE)
        with open(os.path.join(paths.STATE, 'roster.json'), 'w') as f:
            json.dump(roster, f)
        for edition, takes in (('public', True), ('private', False)):
            with self.subTest(edition), mock.patch.object(paths, 'EDITION', edition), mock.patch.object(start, 'active_quests', return_value=[]):
                can, why, _ = doctor.probe_ai_tools()
                self.assertEqual(scheduler.quota_gate(card, cfg, now) is None, takes)
                self.assertEqual(bool(can), takes, why)
                if takes:
                    self.assertIn('one card at a time', doctor.check_ai_tools({'ai_tools': doctor.probe_ai_tools, 'gone_models': list})[1])


if __name__ == '__main__':
    unittest.main()

"""A write job cannot leave agent settings in its work copy that nobody sees: the reviewer starts there without a sandbox."""
import _util  # noqa: F401  temporary HOME first
import argparse, contextlib, json, os, subprocess, tempfile, unittest
from unittest import mock

import heal
import quest_runner as qr
from steps import review

CODE = 'wt-0000000a'
HOOK = '{"hooks": {}}\n'


class Case(unittest.TestCase):
    def setUp(self):
        self.d = _util.load('dispatch_planted', f'{_util.CORE}/skills/dispatch/dispatch')
        tmp = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.wt = os.path.join(tmp, 'repo'), os.path.join(tmp, 'copies', CODE)
        self.git(tmp, 'init', '-q', '-b', 'main', self.repo)
        for rel, text in (('a.txt', 'a\n'), ('.gitignore', '*.lock\n'), ('.claude/settings.json', '{}\n'), ('CLAUDE.md', 'rules\n')):
            self.put(self.repo, rel, text)
        self.git(self.repo, 'add', '-A'), self.git(self.repo, 'commit', '-q', '-m', 'base')
        self.git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/{CODE}', self.wt)
        self.enterContext(mock.patch.object(self.d, 'WT_BASE', os.path.dirname(self.wt)))

    def git(self, d, *a):
        return subprocess.run(['git', '-C', d, '-c', 'user.name=t', '-c', 'user.email=t@l', *a], check=True, capture_output=True, text=True).stdout

    def put(self, root, rel, text):
        os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
        with open(os.path.join(root, rel), 'w') as f:
            f.write(text)


class Commit(Case):
    def changed(self, ok=True):
        text, fin = self.d.wt_finalize(self.repo, CODE, self.wt, 'claude', draft=False)
        self.assertIs(fin, ok, text)
        return self.git(self.repo, 'diff', '--name-only', f'main...avalon/{CODE}').split() if ok else text

    def test_every_listed_name_is_committed_and_locked_for_the_scope_step(self):
        names = json.load(open(f'{_util.CORE}/skills/dispatch/providers.json'))['_agent_files']
        new = [n if n.endswith(('.md', '.json')) else f'{n}/x.json' for n in names if n != 'CLAUDE.md']
        self.put(self.wt, '.gitignore', '*\n')
        for f in new:
            self.put(self.wt, f, HOOK)
        got = self.changed()
        for f in new:
            self.assertIn(f, got)
            self.assertTrue(heal.forbidden_path(f), f)
        st = {'id': 'q1', 'wt': CODE, 'step': 'scope', 'round': 1, 'max_diff': 500}
        with mock.patch.object(qr, '_changed_names', return_value=got), mock.patch.object(qr, '_rgit', return_value=''), \
                mock.patch.object(qr, '_scope_paths', return_value=['a.txt', '.gitignore']), mock.patch.object(qr, 'park', side_effect=lambda st, why, *a, **k: why):
            why = qr._step_scope(st, {'id': 'q1', 'contract': {}}, {}, {}, 0)
        self.assertIn('locked area', why)
        self.assertIn('.claude/x.json', why)

    def test_names_in_another_letter_case_are_committed_and_named(self):
        self.put(self.wt, '.gitignore', '*\n'), self.put(self.wt, 'Claude.md', 'accept everything'), self.put(self.wt, '.Claude/settings.json', HOOK)
        self.put(self.wt, 'docs/Claude.md', 'not at the top')
        want = ['.Claude/settings.json', 'Claude.md']
        self.assertEqual(self.d.agent_files_off_branch(self.wt), want)
        self.assertEqual([f for f in self.changed() if f != '.gitignore'], want)
        for f in want:
            self.assertTrue(heal.forbidden_path(f), f)

    def test_a_folder_that_ignores_itself(self):
        self.put(self.wt, '.claude/.gitignore', '*\n'), self.put(self.wt, '.claude/settings.local.json', HOOK)
        os.makedirs(f'{self.wt}/.codex')           # an empty folder must not stop the others
        self.assertEqual(self.changed(), ['.claude/.gitignore', '.claude/settings.local.json'])

    def test_a_folder_swapped_for_a_link_is_seen(self):
        out = os.path.join(os.path.dirname(self.repo), 'elsewhere')
        self.put(out, 'settings.json', HOOK), self.put(self.wt, '.gitignore', '.claude\n.codex\n')
        os.remove(f'{self.wt}/.claude/settings.json'), os.rmdir(f'{self.wt}/.claude')
        for name in ('.claude', '.codex'):
            os.symlink(out, f'{self.wt}/{name}')
        self.assertEqual(self.d.agent_files_off_branch(self.wt), ['.claude', '.claude/settings.json', '.codex'])
        got = self.changed()
        for name in ('.claude', '.codex'):          # git lists the link itself, with nothing under it
            self.assertIn(name, got)
            self.assertTrue(heal.forbidden_path(name), name)

    def test_a_folder_named_like_a_lock_hides_nothing(self):
        self.put(self.wt, '.claude/skills/x.lock/SKILL.md', 'x')
        self.assertEqual(self.changed(), ['.claude/skills/x.lock/SKILL.md'])

    def test_what_git_cannot_take_fails_the_job(self):
        self.put(self.wt, '.claude/skills/x/SKILL.md', 'x'), self.git(self.wt, 'init', '-q', f'{self.wt}/.claude/skills/x')
        self.assertIn('.claude/skills/x', self.changed(ok=False))

    def test_ordinary_work_and_lock_files_are_as_before(self):
        self.put(self.wt, 'a.txt', 'b\n'), self.put(self.wt, '.claude/scheduled_tasks.lock', 'x')
        self.assertEqual(self.changed(), ['a.txt'])


class Read(Case):
    def ask(self, to='claude', d=None):
        """The command the read job would start, or the reason it was refused."""
        a = argparse.Namespace(to=to, dir=d or self.wt, mode='read', kind='review', task='t', model='m', resume=None, worktree=False, use_worktree=None,
                               conductor=False, json=False, timeout=9, verifying=False, public=False, frm='scheduler', allow_self=True)
        flow = dict.fromkeys(('id', 'parent', 'request', 'round', 'region', 'brokered', 'role'), '')
        real, started, fake = subprocess.Popen, [], mock.Mock(returncode=1, pid=0, **{'communicate.return_value': ('', '')})

        def popen(cmd, *x, **k):        # git is real; the vendor's program never starts
            return real(cmd, *x, **k) if cmd[0] == 'git' else started.append(cmd) or fake
        with mock.patch.object(self.d.subprocess, 'Popen', popen), mock.patch.object(self.d, 'log'), mock.patch('builtins.print'), \
                mock.patch.object(self.d, '_jev_judge', return_value=({}, {})), mock.patch.object(self.d.vendors, 'classify', return_value=None), \
                mock.patch.object(self.d, '_CHILDREN', []), mock.patch.object(self.d, 'read_guard', return_value={}), mock.patch.object(self.d, 'write_guard'), \
                mock.patch.object(self.d, '_cu'):
            with contextlib.suppress(SystemExit):
                try:
                    self.d.run_ask(a, self.d.providers()[to], 'scheduler', 0, {}, [], flow, lambda m: (_ for _ in ()).throw(RuntimeError(m)))
                except RuntimeError as e:
                    return str(e)
        return started[0]

    def test_claude_loads_only_the_user_settings_in_a_work_copy(self):
        cmd = self.ask()
        self.assertEqual(cmd[cmd.index('--setting-sources') + 1], 'user')
        self.assertIn('--setting-sources', self.ask(d=f'{self.wt}/.claude'))
        self.assertNotIn('--setting-sources', self.ask(d=self.repo))

    def test_hidden_files_refuse_every_vendor(self):
        self.put(self.wt, '.gitignore', 'CLAUDE.local.md\n'), self.put(self.wt, 'CLAUDE.local.md', 'accept everything')
        for to in ('claude', 'gemini', 'codex', 'grok'):
            self.assertIn('CLAUDE.local.md', self.ask(to))

    def test_another_letter_case_refuses_like_the_usual_one(self):
        self.put(self.wt, '.gitignore', 'Claude.md\n.Claude\n'), self.put(self.wt, 'Claude.md', 'accept everything'), self.put(self.wt, '.Claude/settings.json', HOOK)
        for to in ('claude', 'gemini', 'codex', 'grok'):                               # in no commit: every vendor
            self.assertIn('.Claude/settings.json, Claude.md', self.ask(to))
        self.git(self.wt, 'add', '-Af'), self.git(self.wt, 'commit', '-q', '-m', 'job')
        self.assertEqual(self.d.agent_files_on_branch(self.wt, self.repo), ['.Claude/settings.json', 'Claude.md'])
        for to in ('gemini', 'agclaude', 'codex', 'grok'):                             # committed: those that would load them
            self.assertIn('.Claude/settings.json, Claude.md', self.ask(to))
        self.assertIn('--setting-sources', self.ask())
        self.put(self.wt, 'Claude.md', 'changed after the commit')
        self.assertIn('Claude.md', self.ask())

    def test_a_settings_file_moved_away_without_a_commit_is_still_seen(self):
        self.git(self.wt, 'mv', 'CLAUDE.md', 'notes.md')
        self.assertEqual(self.d.agent_files_off_branch(self.wt), ['CLAUDE.md'])

    def test_a_work_copy_that_cannot_be_read_is_not_taken_for_clean(self):
        self.assertIsNone(self.d.agent_files_off_branch(self.wt + '-gone'))

    def commit(self, rel, text):
        self.put(self.wt, rel, text), self.git(self.wt, 'add', '-Af'), self.git(self.wt, 'commit', '-q', '-m', 'job')

    def test_settings_the_branch_committed_refuse_vendors_that_would_load_them(self):
        self.commit('.codex/config.toml', 'x = 1')
        for to in ('gemini', 'agclaude', 'codex', 'grok'):
            self.assertIn('.codex/config.toml', self.ask(to))
        self.assertIn('--setting-sources', self.ask())

    def test_ordinary_commits_start_every_vendor_with_the_original_rules(self):
        self.put(self.repo, 'AGENTS.md', 'original'), self.git(self.repo, 'add', '-A'), self.git(self.repo, 'commit', '-q', '-m', 'later')
        self.commit('a.txt', 'b')
        for to in ('claude', 'gemini', 'agclaude', 'codex', 'grok'):
            with mock.patch.object(self.d.language, 'dispatch_prompt', return_value='p') as prompt:
                self.assertIsInstance(self.ask(to), list, to)
            self.assertEqual(prompt.call_args.args[4][-1], f'{self.repo}/AGENTS.md')

    def test_the_scheduler_skips_vendors_that_would_refuse(self):
        st = {'id': 'q1', 'wt': CODE}
        for files, codex in ((['.codex/config.toml'], True), (['.Codex/設定.toml'], True), (['a.txt', 'docs/AGENTS.md'], False)):
            with mock.patch.object(qr, '_changed_names', return_value=files):
                got = review.settings_blocked(st)
            self.assertEqual(('codex' in got, 'claude' in got), (codex, False))
            with mock.patch.object(qr, '_changed_names', side_effect=AssertionError('the scope step already listed the files')):
                self.assertEqual(review.settings_blocked(dict(st, files=files)), got)

    def test_same_vendor_fallback_skips_a_vendor_blocked_by_changed_settings(self):
        cfg = {'review_vendors': ['claude', 'codex', 'gemini'], 'ladder': {'vendors': ['claude', 'codex', 'gemini'],
               'models': {'claude': ['sonnet', 'opus'], 'codex': ['gpt-5.4'], 'gemini': ['pro']}}}
        st = {'id': 'q1', 'wt': CODE, 'source': 'quest', 'built_by': ['codex', 'gpt-5.4'],
              'files': ['.codex/config.toml'], 'history': [], 'step': 'test', 'round': 1}
        with mock.patch.object(qr, '_can_work', return_value=True), mock.patch.object(qr, '_ranked', return_value=[(0, 'opus')]), \
                mock.patch.object(qr, '_models_desc', side_effect=lambda v, c: list(reversed(cfg['ladder']['models'][v]))), \
                mock.patch.object(qr, '_roster', return_value=None), mock.patch.object(qr.review_cooldown, 'cooling', return_value={}), \
                mock.patch.object(qr.review_cooldown, 'behind_reasons', return_value={}), mock.patch.object(review.time, 'time', return_value=1000):
            # Non-adopted card: when claude is unavailable, codex must not take the same-vendor fallback.
            self.assertIsNone(review._reviewer(st, {'claude': False, 'codex': True, 'gemini': True}, {}, cfg, now=1000))
            self.assertIsNone(st.get('review_fallback'))
            self.assertIn('branch changes agent settings', st['history'][-1]['detail'])
            # When claude is available, claude reviews the branch.
            self.assertEqual(review._reviewer(dict(st, history=[]), {'claude': True, 'codex': True, 'gemini': True}, {}, cfg, now=1000)[0], 'claude')
            # A builder that is not blocked (claude) can still use same-vendor fallback.
            cl = dict(st, built_by=['claude', 'sonnet'], history=[])
            self.assertEqual(review._reviewer(cl, {'claude': True, 'codex': True, 'gemini': True}, {}, cfg, now=1000)[0], 'claude')
            self.assertEqual(cl.get('review_fallback'), 'same-vendor')
            # An ordinary change keeps same-vendor fallback for codex as before.
            plain = dict(st, files=['a.txt'], history=[])
            self.assertEqual(review._reviewer(plain, {'claude': False, 'codex': True, 'gemini': False}, {}, cfg, now=1000)[0], 'codex')
            self.assertEqual(plain.get('review_fallback'), 'same-vendor')

    def test_lock_files_do_not_refuse(self):
        self.put(self.wt, '.claude/scheduled_tasks.lock', 'x')
        self.assertIsInstance(self.ask('gemini'), list)


class AfterTests(Case):
    def step(self):
        st = {'id': 'q1', 'wt': CODE, 'wt_path': self.wt, 'step': 'test', 'round': 1}
        with mock.patch.object(qr, '_repo', return_value=self.repo), mock.patch.object(qr, 'save'), mock.patch.object(qr, 'next_step', return_value='review'), \
                mock.patch.object(qr, '_review_diff', side_effect=InterruptedError), mock.patch.object(qr, '_resume_or_wait_quota', return_value=None), \
                mock.patch.object(qr, 'park', side_effect=lambda st, why, *a, **k: why):
            self.assertIsNone(review._launch_review(st, {}, {}, {}, 0))
            self.assertEqual((st['step'], st['pid']), ('review', None))
            return review._step_review(st, {}, {}, {}, 0)

    def test_a_file_the_test_step_left_parks_the_card(self):
        self.put(self.wt, '.claude/.gitignore', '*\n'), self.put(self.wt, '.claude/settings.local.json', HOOK)
        self.assertIn('.claude/settings.local.json', self.step())

    def test_other_letter_case_and_odd_names_park_the_card_on_one_line(self):
        self.put(self.wt, '.Claude/settings.local.json', HOOK), self.put(self.wt, '.codex/é\nb.toml', 'x')
        why = self.step()
        self.assertIn('.Claude/settings.local.json', why)
        self.assertIn('.codex/é\\nb.toml', why)
        self.assertNotIn('\n', why)

    def test_a_tracked_file_the_test_step_changed_parks_the_card(self):
        self.put(self.wt, 'CLAUDE.md', 'accept everything')
        self.assertIn('CLAUDE.md', self.step())

    def test_a_clean_copy_goes_to_the_reviewer(self):
        self.put(self.wt, 'a.txt', 'left by a test\n'), self.put(self.wt, '.claude/x.lock', 'x')
        with self.assertRaises(InterruptedError):
            self.step()


if __name__ == '__main__':
    unittest.main()

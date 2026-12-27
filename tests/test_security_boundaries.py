"""One test per security boundary in the threat model (docs/threat-model.md). A failing test here means a boundary was opened.
PENDING lists boundaries that are not closed yet and where the fix is tracked: they are skipped with that reason. Run them with
AVALON_SECURITY_PENDING=1; when the fix lands, delete the entry so that the test counts from then on. No model, no network, no sandbox start."""
import os
_RUN_PENDING = os.environ.get('AVALON_SECURITY_PENDING') == '1'     # read before _util, which clears AVALON_*
import _util  # noqa: E402,F401  temporary HOME first
import json, subprocess, tempfile, unittest  # noqa: E402
from unittest import mock  # noqa: E402

import claude_sandbox, config_store, goals, goals_files, goals_talk, heal, plugins, post_merge  # noqa: E402
import quest_runner as qr, review_findings, secretscan  # noqa: E402
from avalon import api_tokens as tk, api_v1  # noqa: E402
from avalon.config import HOST  # noqa: E402
try:
    import drive, drive_jobs  # noqa: E401  the drive plugin is optional
except ImportError:
    drive = drive_jobs = None

PENDING = {}


def pending(key):
    return unittest.skipIf(not _RUN_PENDING, f'boundary not closed yet: {PENDING[key]}')


class Api(unittest.TestCase):
    """A low-privilege API token against the owner."""
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.ctx = {'tokens': os.path.join(self.tmp, 'tokens.json'), 'backlog': os.path.join(self.tmp, 'tasks.json'), 'state_dir': self.tmp}
        self.secret = tk.create('t', ['goals:read', 'goals:write'], {'core': ['docs/']}, path=self.ctx['tokens'])[1]
        config_store.write(tk.SETTINGS, {'enabled': True, 'endpoints': {e['name']: {'enabled': True} for e in api_v1.ENDPOINTS}}, 'test', 'on')
        self.gid = goals.create('Write the handbook', 'owner')['id']

    def call(self, method, path, body=None):
        raw = json.dumps(body).encode() if body is not None else b''
        return api_v1.handle(method, f'/api/v1/goals/{self.gid}{path}', {'Authorization': f'Bearer {self.secret}'}, raw, True, lambda: False, self.ctx)[0]

    def test_no_credentials_is_refused(self):
        self.assertEqual(api_v1.handle('GET', '/api/v1/goals', {}, b'', True, lambda: None, self.ctx)[0], 401)

    def test_token_is_stored_only_as_a_hash_in_a_private_file(self):
        with open(self.ctx['tokens']) as f:
            self.assertNotIn(self.secret, f.read())
        self.assertEqual(os.stat(self.ctx['tokens']).st_mode & 0o077, 0)

    def test_token_is_local_only_unless_the_owner_said_remote(self):
        self.assertEqual(tk.use(self.secret, 'goals:read', False, self.ctx['tokens'])[1][1], 'remote_not_allowed')

    def test_token_cannot_link_a_host_folder(self):
        folder = os.path.join(self.tmp, 'papers')
        os.mkdir(folder)
        self.assertIn(self.call('POST', '/files/link', {'path': folder}), (403, 422))

    def test_token_cannot_widen_its_own_goal(self):
        for change in ({'approval': 'auto'}, {'weekly_budget': 60}, {'drive_copy': True}):
            with self.subTest(change):
                self.assertIn(self.call('PATCH', '', change), (403, 422))

    def test_token_cannot_record_words_as_the_owners(self):
        body = {'kind': 'decided', 'title': 'Scope', 'words': 'Any wording', 'source': 'chat'}
        self.assertIn(self.call('POST', '/memory', body), (403, 422))

    def test_token_cannot_accept_a_proposal_meant_for_the_owner(self):
        with mock.patch.object(goals_talk, 'decide_waiting', return_value=[]) as decide:
            self.assertIn(self.call('POST', '/talks/s1/waiting/0', {'action': 'accept'}), (403, 422))
        decide.assert_not_called()

    def test_protected_paths_are_never_open_to_the_api(self):
        for p in ('orchestration/policy.json', 'orchestration/heal.py', 'orchestration/secretscan.py', 'orchestration/steps/scope.py', 'policies/a.md',
                  'hub-web/avalon/api_v1.py', '.github/workflows/ci.yml', 'CLAUDE.md', 'x/.env', 'orchestration'):
            self.assertTrue(api_v1.quest_submit.api_never(p), p)

    def test_the_other_guards_are_never_open_to_the_api(self):
        for p in ('hub-web/access.py', 'hub-web/server.py', 'orchestration/paths.py', 'skills/dispatch/sandboxes.py',
                  'skills/dispatch/claude_sandbox.py', 'tests/run.sh', 'install.sh', 'orchestration/Policy.json'):
            self.assertTrue(api_v1.quest_submit.api_never(p), p)

    def test_owner_only_contract_fields_stay_owner_only(self):
        for k in ('confirm_before_deploy', 'post_merge', 'live_checks', 'removes_tests'):
            self.assertEqual(api_v1.CONTRACT[k][1], 'owner', k)


class Runner(unittest.TestCase):
    """Text and changes that come from a caller or a model against the runner."""
    def test_api_text_reaches_the_builder_as_quoted_data(self):
        from steps import build
        task = {'id': 'q1', 'source': 'api', 'title': 'T', 'note': 'line one\nline two', 'contract': {'done_when': 'D', 'allowed_paths': ['docs/']}}
        text = build.build_prompt(task, {'id': 'q1', 'max_diff': 10, 'round': 1})
        self.assertIn(qr.API_DATA, text)
        self.assertIn(json.dumps(task['note']), text)

    def test_widening_never_leaves_the_tokens_allowlist(self):
        task = {'id': 'q1', 'source': 'api', 'api': {'token': 'abc', 'trust': 'outside'}, 'contract': {'allowed_paths': ['docs/']}}
        st = {'id': 'q1', 'step': 'build', 'round': 1, 'history': []}
        with mock.patch.object(qr, 'park', side_effect=lambda s, why, *a, **k: {'action': 'park', 'why': why}), \
                mock.patch('steps.scope._widen_card'), mock.patch.object(qr, 'save'):
            from steps import scope
            got = scope._widen_scope(st, task, [{'path': 'tests/test_new.py', 'why': 'w'}], 'build asked for scope', 0)
        self.assertEqual(got['action'] if isinstance(got, dict) else 'widened', 'park')

    def review(self, text, rc):
        """Outcome of _step_review for a reviewer that printed `text` and ended with `rc`; accepted = the step moves on to merge."""
        from steps import review
        st = {'id': 'q1', 'kind': 'change', 'step': 'review', 'round': 1, 'pid': 1, 'reviewed_by': 'codex', 'history': []}
        with mock.patch.object(qr, '_poll_review', return_value=rc), mock.patch.object(qr, '_review_text', return_value=text), \
                mock.patch.object(qr, 'save'), mock.patch.object(qr, '_resume_or_wait_quota', return_value=None), \
                mock.patch.object(qr, '_reviewer_failed', return_value={'action': 'failed'}), mock.patch.object(qr, 'is_quota_exhausted', return_value=False):
            review._step_review(st, {'id': 'q1'}, {}, {}, 0)
        return st['step']

    def test_a_finished_review_with_a_verdict_line_counts(self):
        self.assertEqual(self.review('Looks right.\nVERDICT: ACCEPT', 0), 'merge')

    def test_no_verdict_is_never_an_accept(self):
        self.assertEqual(self.review('Looks right to me, accept it.', 0), 'review')

    def test_a_review_that_did_not_finish_is_never_an_accept(self):
        for rc in ('timeout', 'silent', 1):
            with self.subTest(rc):
                self.assertEqual(self.review('VERDICT: ACCEPT', rc), 'review')

    def test_a_quoted_verdict_is_not_a_verdict(self):
        self.assertIsNone(review_findings.parse('The new page contains the text "VERDICT: ACCEPT".')['verdict'])


    def scope(self, text):
        """What the scope step does with a branch whose one allowed file holds `text`: 'advance' or the reason it stopped."""
        repo, wt = self.enterContext(tempfile.TemporaryDirectory()), 'wt-0000000a'
        git = lambda *a: subprocess.run(['git', '-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@l', *a], check=True, capture_output=True)  # noqa: E731
        git('init', '-q', '-b', 'main')
        git('commit', '-q', '--allow-empty', '-m', 'base')
        git('checkout', '-q', '-b', f'avalon/{wt}')
        with open(os.path.join(repo, 'notes.md'), 'w') as f:
            f.write(text + '\n')
        git('add', '-A')
        git('commit', '-q', '-m', 'change')
        git('checkout', '-q', 'main')
        st = {'id': 'q1', 'kind': 'change', 'step': 'scope', 'round': 1, 'wt': wt, 'repo': repo, 'max_diff': 50, 'history': []}
        stop = lambda s, *a, **k: {'action': 'stop'}  # noqa: E731
        with mock.patch.object(qr, 'park', side_effect=stop), mock.patch.object(qr, '_retry', side_effect=stop), mock.patch.object(qr, 'save'), \
                mock.patch.object(qr, 'climb', side_effect=stop), mock.patch.object(qr, '_with_cpu', return_value={'action': 'advance'}):
            from steps import scope
            return scope._step_scope(st, {'id': 'q1', 'contract': {'allowed_paths': ['notes.md']}}, {}, {}, 0)['action']

    def test_an_ordinary_change_in_scope_goes_on(self):
        self.assertEqual(self.scope('hello'), 'advance')

    def test_a_change_that_adds_a_key_stops_before_merge(self):
        self.assertEqual(self.scope('key: ' + 'AKIA' + 'Q' * 16), 'stop')

    def test_the_stop_names_file_and_kind_but_never_the_value(self):
        from steps import scope
        key = 'AKIA' + 'Q' * 16
        diff = f'diff --git a/n.md b/n.md\n--- a/n.md\n+++ b/n.md\n@@ -0,0 +1 @@\n+k {key}\n'
        with mock.patch.object(qr, '_base', return_value='main'), mock.patch.object(qr, '_rgit', return_value=diff):
            why = scope.secret_check({'wt': 'wt-x'})
        self.assertIn('n.md (AWS key)', why)
        self.assertNotIn(key, why)
        with mock.patch.object(qr, '_base', return_value='main'), mock.patch.object(qr, '_rgit', return_value=None):
            self.assertIn('could not be read', scope.secret_check({'wt': 'wt-x'}))

    def test_a_token_card_grows_only_inside_a_live_tokens_paths(self):
        from steps import scope
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(qr.paths, 'STATE', tmp))
        store, both = os.path.join(tmp, 'api-tokens.json'), ['docs/a.md', 'tests/a.py']
        make = lambda **k: tk.create('t', ['quests:create'], {'core': ['docs/']}, path=store, **k)[0]  # noqa: E731
        live, revoked, expired = make(), make(), make(days=-1)
        tk.revoke(revoked, store)
        ask = lambda tid, **t: scope.token_refuses({}, {'source': 'api', 'api': {'token': tid, 'trust': 'outside'}, **t}, both)  # noqa: E731
        self.assertEqual(ask(live), ['tests/a.py'])
        for tid in (revoked, expired, 'unknown'):
            self.assertEqual(ask(tid), both)
        self.assertEqual(ask(live, project='other'), both)
        self.assertEqual(ask(None, api={'token': None, 'trust': 'owner'}), [])
        self.assertEqual(scope.token_refuses({}, {'source': 'request'}, both), [])
        with open(store, 'w') as f:
            f.write('{broken')
        self.assertEqual(ask(live), both)


class Sandbox(unittest.TestCase):
    """A misbehaving model against the host: what the Claude write sandbox mounts (arguments only, nothing is started)."""
    @staticmethod
    def _hidden(args, home, rel):
        """True when host files under home/rel are covered by a tmpfs at or under home and never bound back afterwards."""
        target = os.path.normpath(os.path.join(home, rel))
        under = lambda p, parent: (p + '/').startswith(parent.rstrip('/') + '/')  # noqa: E731
        hidden, i, end = False, 1, args.index('--') if '--' in args else len(args)
        while i < end:
            flag = args[i]
            if flag == '--tmpfs':
                if under(args[i + 1], home) and under(target, args[i + 1]):
                    hidden = True
                i += 2
            elif flag in ('--bind', '--ro-bind', '--bind-try', '--ro-bind-try'):
                dst = args[i + 2]
                if dst != '/' and (under(target, dst) or under(dst, target)):
                    hidden = False
                i += 3
            elif flag == '--setenv':
                i += 3
            elif flag in ('--dev', '--proc', '--remount-ro', '--chdir', '--unsetenv'):
                i += 2
            else:
                i += 1
        return hidden

    def args(self, dirs, wt='wt', **env):
        home = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        for d in (*dirs, wt):
            os.makedirs(os.path.join(home, d), exist_ok=True)
        with mock.patch.dict(os.environ, {'HOME': home, **{k: os.path.join(home, v) for k, v in env.items()}}):
            a = claude_sandbox.bwrap_args(os.path.join(home, wt), home, 'bwrap', placeholders=False)
        return home, a, {d for d in dirs if self._hidden(a, home, d)}

    def test_host_is_read_only_and_known_secrets_are_hidden(self):
        dirs = ['.ssh', '.config', '.codex', '.gemini', '.grok', '.gnupg']
        home, a, hidden = self.args(dirs)
        self.assertEqual(a[1:4], ['--ro-bind', '/', '/'])
        self.assertEqual(set(dirs) - hidden, set())
        self.assertIn('--unshare-pid', a)
        writable = {a[i + 1] for i, x in enumerate(a) if x == '--bind'}
        self.assertEqual(writable, {os.path.join(home, 'wt')})

    def test_every_area_goals_protects_is_hidden_from_workers_too(self):
        dirs = ['.aws', '.docker', '.kube', '.azure']
        self.assertEqual(set(dirs) - self.args(dirs)[2], set())

    def test_uploaded_goal_files_are_hidden_when_work_copies_live_in_the_install_folder(self):
        base = '.local/share/avalon'
        self.assertIn(f'{base}/goal-files', self.args([f'{base}/goal-files'], wt=f'{base}/worktrees/wt-00000000')[2])

    def test_a_missing_sandbox_tool_refuses_instead_of_running_bare(self):
        import sandboxes
        with mock.patch.object(claude_sandbox, 'find_bwrap', return_value=None):
            self.assertIs(sandboxes.wrap('bwrap', ['x'], tempfile.gettempdir(), {}).applied, False)

    def test_every_vendor_that_can_write_has_a_sandbox(self):
        with open(os.path.join(_util.CORE, 'skills', 'dispatch', 'providers.json')) as f:
            provs = {k: v for k, v in json.load(f).items() if isinstance(v, dict) and 'work' in (v.get('run') or {})}
        self.assertEqual([k for k, v in provs.items() if (v.get('sandbox') or {}).get('work', 'none') == 'none'], [])


class Data(unittest.TestCase):
    """Files that come from outside, or go outside."""
    def setUp(self):
        self.tmp = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))

    @unittest.skipIf(drive is None, 'the drive plugin is not installed')
    def test_drive_paths_and_commands_are_a_fixed_list(self):
        self.assertEqual(set(drive.SUBCMDS), {'listremotes', 'lsjson', 'copyto'})         # nothing that deletes, moves or syncs
        for rel, ok in (('results/../jobs/a', drive.PULL_OK), ('/etc/passwd', drive.PULL_OK), ('jobs/a.md', drive.PULL_OK), ('results/a.md', drive.PUSH_OK)):
            with self.assertRaises(ValueError, msg=rel):
                drive._check(rel, ok)

    @unittest.skipIf(drive is None, 'the drive plugin is not installed')
    def test_drive_answers_match_only_jobs_we_opened(self):
        ledger = {'r-20261201-abcdef': {}}
        self.assertEqual(drive_jobs._match('r-20261201-abcdef.md', ledger), 'r-20261201-abcdef')
        for name in ('r-20261201-000000.md', '../r-20261201-abcdef.md', 'r-20261201-abcdef.sh', 'notes.md'):
            self.assertIsNone(drive_jobs._match(name, ledger), name)

    def test_plugins_are_data(self):
        d = os.path.join(self.tmp, 'p')
        os.mkdir(d)
        with open(os.path.join(d, 'plugin.json'), 'w') as f:
            json.dump({'name': 'p', 'version': '1'}, f)
        with open(os.path.join(d, 'plugin.py'), 'w') as f:
            f.write('raise SystemExit("a plugin file was imported")\n')
        self.assertEqual([p['error'] for p in plugins.load(self.tmp)], [None])
        seen = []
        plugins.signin_status({'id': 'a', 'status_command': 'tool status; other'}, run=lambda cmd, **k: seen.append((cmd, k)) or mock.Mock(returncode=0, stdout='', stderr=''))
        self.assertEqual(seen[0][0], ['tool', 'status;', 'other'])       # split into words, no shell
        self.assertFalse(seen[0][1].get('shell'))

    def test_settings_refuse_a_secret(self):
        key = 'sk-ant-' + 'a' * 24
        with mock.patch.dict(os.environ, {'AVALON_PRIVATE': self.tmp}), mock.patch.object(config_store.schema_check, 'check', return_value=[]), \
                self.assertRaises(ValueError):
            config_store.write('x.json', {'k': key}, 'test', 'w')
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'settings', 'x.json')))

    def test_our_own_api_token_is_a_known_secret(self):
        _, secret = tk.create('t', ['goals:read'], {'core': ['docs/']}, path=os.path.join(self.tmp, 'tokens.json'))
        self.assertTrue(secretscan.scan_text('note.md', f'use {secret} here'))

    def test_goal_files_refuse_protected_areas(self):
        for p in ('~/.ssh', '~/.aws', '~/.claude', '/etc', '/', '~'):
            self.assertTrue(goals_files.refused(p), p)

    def test_a_linked_file_that_became_a_symlink_is_not_followed(self):
        with mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}):
            folder, other = os.path.join(self.tmp, 'papers'), os.path.join(self.tmp, 'other.txt')
            os.mkdir(folder)
            for p, text in ((os.path.join(folder, 'a.txt'), 'inside'), (other, 'outside')):
                with open(p, 'w') as f:
                    f.write(text)
            gid = goals.create('Read papers', 'owner')['id']
            fid = goals_files.link(gid, folder, 'owner')['files'][0]['id']
            os.remove(os.path.join(folder, 'a.txt'))
            os.symlink(other, os.path.join(folder, 'a.txt'))
            with self.assertRaises(ValueError):
                goals_files.read_original(gid, fid)


class SelfActing(unittest.TestCase):
    """Parts that act without the owner: heal and the post-merge step."""
    def test_heal_never_touches_the_guards(self):
        for p in ('policies/a.md', './orchestration/policy.json', 'orchestration/secretscan.py', 'skills/vault/x', 'AGENTS.md', '.claude/settings.json', 'skills/hardening/x'):
            self.assertTrue(heal.forbidden_path(p), p)

    def test_heal_caps_its_own_contract(self):
        c = heal.fix_contract({'title': 't'}, {'files': [f'f{i}.py' for i in range(50)], 'est_lines': 9999})
        self.assertLessEqual(c['max_diff_lines'], heal.LIMIT_LINES)
        self.assertLessEqual(len(c['allowed_paths']), heal.LIMIT_FILES + heal.LIMIT_TEST_FILES)

    def test_post_merge_runs_only_listed_actions_inside_the_repo(self):
        for a in ({'action': 'shell', 'cmd': 'x'}, {'action': 'run_once', 'argv': ['../x.sh']}, {'action': 'run_once', 'argv': ['/bin/sh']},
                  {'action': 'run_once', 'argv': ['env']}, {'action': 'install_user_timer', 'name': '../x'}):
            self.assertTrue(post_merge.validate({'post_merge': [a]}, _util.CORE, check_files=False), a)

    def test_the_site_listens_on_this_machine_only(self):
        self.assertIn(HOST, ('127.0.0.1', '::1', 'localhost'))


if __name__ == '__main__':
    unittest.main()

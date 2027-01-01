"""avalon setup (docs/setup.md): faked probes only, no network, no real clock."""
import _util  # noqa: F401  replaces HOME first
import json, os, re, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import setup_cli

NOW = 1_800_000_000       # pinned clock


def fakes(installed=('claude',), signed=None, answers=()):
    rec = {'langs': None, 'demo': 0, 'asked': [], 'order': []}
    bins = {'claude': 'claude', 'codex': 'codex', 'gemini': 'agy', 'grok': 'grok', 'local': 'ollama'}
    have = {bins[v] for v in installed}
    queue = list(answers)

    def ask(q):
        rec['asked'].append(q)
        return queue.pop(0)

    def demo(lang):
        rec['demo'] += 1
        rec['order'].append(('demo', lang))
        return 'created demo card'
    probes = {'installed': lambda b: b in have,
              'signed_in': lambda v, prov: (signed or {}).get(v, True),
              'save_languages': lambda i, w: rec.__setitem__('langs', (i, w)),
              'protection': lambda: {'state': 'on', 'hidden': ['~/.ssh'], 'readable': ['~/.aws']},
              'doctor': lambda: ('OK    root: not root\ndoctor: 1 ok, 0 warn, 0 fail', [{'level': 'ok'}]),
              'read_roster': lambda: rec['order'].append('roster'), 'read_models': lambda: None, 'open_demo': demo, 'ask': ask}
    return probes, rec


def run(argv, probes):
    lines = []
    code = setup_cli.main(argv, probes=probes, out=lines.append)
    return code, '\n'.join(lines)


class SetupTest(unittest.TestCase):
    def test_yes_runs_end_to_end_with_defaults(self):
        probes, rec = fakes()
        code, text = run(['--yes'], probes)
        self.assertEqual(code, 0)
        self.assertEqual(rec['langs'], ('en', 'en'))
        self.assertIn('doctor: 1 ok, 0 warn, 0 fail', text)
        self.assertIn('Next:', text)
        self.assertEqual(rec['demo'], 0)
        self.assertEqual(rec['asked'], [])

    def test_flags_override_defaults(self):
        probes, rec = fakes()
        code, _ = run(['--yes', '--interface-language', 'zh-TW', '--work-language', 'ja',
                       '--permission-mode', 'auto', '--demo'], probes)
        self.assertEqual((code, rec['langs'], rec['demo']), (0, ('zh-TW', 'ja'), 1))

    def test_missing_vendor_prints_install_line_and_agent_prompt(self):
        probes, _ = fakes(installed=('claude',))
        _, text = run(['--yes'], probes)
        self.assertIn('Codex: not installed', text)
        self.assertIn('install: npm install -g @openai/codex', text)
        self.assertIn('paste to your coding agent: Please set up Codex', text)
        self.assertIn('Claude Code: ready', text)

    def test_signed_out_vendor_prints_sign_in(self):
        probes, _ = fakes(installed=('claude', 'codex'), signed={'codex': False})
        _, text = run(['--yes'], probes)
        self.assertIn('Codex: installed, not signed in', text)
        self.assertIn('sign in: codex login', text)

    def test_no_usable_vendor_stops_before_writing(self):
        probes, rec = fakes(installed=(), signed={})
        code, text = run(['--yes'], probes)
        self.assertEqual((code, rec['langs']), (1, None))
        self.assertIn('No AI tool is ready yet', text)

    def test_unknown_sign_in_still_counts(self):
        probes, rec = fakes(installed=('grok',), signed={'grok': None})
        code, text = run(['--yes'], probes)
        self.assertEqual(code, 0)
        self.assertIn('sign-in not confirmed', text)

    def test_interactive_answers_and_retry(self):
        probes, rec = fakes(answers=['ZH-cn', 'xx', '', 'y'])
        code, text = run([], probes)
        self.assertEqual((code, rec['langs'], rec['demo']), (0, ('zh-CN', 'en'), 1))
        self.assertIn('please answer one of', text)

    def test_unenforced_modes_are_refused_before_anything_runs(self):
        for mode in ('code-only', 'bundles', 'strict'):
            probes, rec = fakes()
            code, text = run(['--yes', '--demo', '--permission-mode', mode], probes)
            self.assertNotEqual(code, 0)
            self.assertIn('not available yet', text)
            self.assertEqual((rec['langs'], rec['demo']), (None, 0))

    def test_setup_states_real_protection_and_offers_no_mode(self):
        probes, rec = fakes(answers=['', '', ''])
        _, text = run([], probes)
        self.assertIn('hidden there: ~/.ssh.', text)
        self.assertIn('still readable there: ~/.aws.', text)
        self.assertIn('network is open', text)
        for mode in setup_cli.NOT_YET:
            self.assertNotIn(mode, text + ' '.join(rec['asked']))

    def test_protection_words_when_sandbox_is_off_broken_or_unchecked(self):
        def words(**got):
            return ' '.join(setup_cli.protection_lines(got))
        self.assertIn('no credential folder is hidden', words(state='off'))
        self.assertIn('(no bwrap): Avalon refuses', words(state='broken', why='no bwrap'))
        self.assertIn('assume they are readable', words(state='on', hidden=None, readable=None))

    def test_protection_words_on_a_mac(self):
        def words(**got):
            return ' '.join(setup_cli.protection_lines(dict(got, mac=True)))
        on = words(state='on', hidden=['~/.ssh'], readable=[])
        for want in ('read-only ones too', 'the project folder itself', 'hidden ~/.ssh; still readable none', 'keychain', 'company network', 'No other tool gets write jobs'):
            self.assertIn(want, on)
        self.assertNotIn('~/.claude', on)                       # a private home there, not the owner's
        self.assertIn('assume they are readable', words(state='on', hidden=None, readable=None))
        self.assertIn('(no token): Avalon refuses', words(state='broken', why='no token'))

    def test_protection_probe_looks_from_inside_the_sandbox(self):
        import doctor, paths
        home, state = tempfile.mkdtemp(), tempfile.mkdtemp()
        for d in ('.ssh', '.aws', '.kube'):
            os.mkdir(os.path.join(home, d))
        for f in ('.ssh/key', '.aws/key'):                 # .kube stays empty: nothing there to report
            with open(os.path.join(home, f), 'w') as fh:
                fh.write('x')

        def inside(cmd, timeout):                           # a sandbox that hides .ssh only
            return doctor._run([c for c in cmd if not c.endswith('.ssh')])
        with mock.patch.dict(os.environ, {'HOME': home}), mock.patch.object(paths, 'STATE', state), \
                mock.patch.object(doctor, 'probe_sandbox', lambda: (True, 'ok')), \
                mock.patch.object(doctor, '_in_worker_sandbox', inside):
            self.assertEqual(setup_cli.probe_protection(), {'state': 'on', 'hidden': ['~/.ssh'], 'readable': ['~/.aws']})
            open(os.path.join(state, 'claude-sandbox.off'), 'w').close()
            self.assertEqual(setup_cli.probe_protection()['state'], 'off')
            with mock.patch.object(doctor, 'MAC', True):                       # dispatch ignores the file there
                self.assertEqual((setup_cli.probe_protection()['state'], setup_cli.probe_protection()['mac']), ('on', True))

    def test_protection_words_name_every_writable_mount(self):
        import claude_sandbox
        with tempfile.TemporaryDirectory() as d:
            home, project = os.path.join(os.path.realpath(d), 'home'), os.path.join(os.path.realpath(d), 'project')
            for p in (project, os.path.join(home, '.claude'), os.path.join(home, claude_sandbox.SLOTS)):
                os.makedirs(p)
            cred = os.path.join(home, claude_sandbox.CREDENTIALS)
            open(cred, 'w').close()
            with mock.patch.dict(os.environ, {k: '' for k in claude_sandbox.SIGN_IN_ENV}):
                args = claude_sandbox.bwrap_args(project, home, 'bwrap')     # as dispatch does for a job without --worktree
        writable = {args[i + 1] for i, x in enumerate(args) if x == '--bind'}
        self.assertEqual(writable, {project, claude_sandbox.project_dir(project, home), os.path.join(home, claude_sandbox.SLOTS), cred})
        with open(os.path.join(ROOT, 'docs', 'setup.md')) as f:
            doc = f.read()
        for text in (' '.join(setup_cli.protection_lines({'state': 'on', 'hidden': [], 'readable': []})), doc):
            for words in ('the project folder itself', '--worktree', '~/.claude/projects', '~/' + claude_sandbox.SLOTS, '~/' + claude_sandbox.CREDENTIALS, '.git', 'network is open'):
                self.assertIn(words, text)

    def test_protection_words_match_dispatch_sandboxes(self):
        with open(os.path.join(ROOT, 'skills', 'dispatch', 'providers.json')) as f:
            kinds = {k: v['sandbox'] for k, v in json.load(f).items() if isinstance(v, dict) and 'run' in v}
        self.assertEqual(kinds, {**dict.fromkeys(('claude', 'gemini', 'agclaude'), {'read': 'none', 'work': 'bwrap'}),
                                 'codex': {'read': 'vendor_native', 'work': 'vendor_native'},
                                 'grok': {'read': 'landlock_verified', 'work': 'landlock_verified'}})
        import claude_sandbox, doctor
        on = ' '.join(setup_cli.protection_lines({'state': 'on', 'hidden': [], 'readable': []}))
        for text in (on, str(doctor.check_sandbox({'sandbox': lambda: (True, 'bwrap works')}))):
            self.assertIn(claude_sandbox.OTHER_VENDORS_WORDS, text)
            for p in claude_sandbox.PROFILES.values():
                self.assertIn('~/' + p['dir'], text)
        self.assertIn('for every tool', ' '.join(setup_cli.protection_lines({'state': 'broken', 'why': 'x'})))

    def test_doctor_runs_after_the_reading_it_checks(self):
        probes, rec = fakes()
        probes['doctor'] = lambda: rec['order'].append('doctor') or ('doctor: 1 ok, 0 warn, 0 fail', [])
        run(['--yes'], probes)
        self.assertEqual(rec['order'], ['roster', 'doctor'])

    def test_setup_says_before_it_asks_for_the_list_of_models_and_goes_on_without_it(self):
        probes, _ = fakes()
        lines = []
        probes['read_models'] = lambda: lines.append('ASKED') or 'fetch failed: URLError: no route'
        code = setup_cli.main(['--yes'], probes=probes, out=lines.append)
        said = next(i for i, l in enumerate(lines) if 'models.dev (one request' in l)
        self.assertEqual((code, said < lines.index('ASKED')), (0, True))
        self.assertIn('no route', '\n'.join(lines))
        self.assertIn('doctor: 1 ok', '\n'.join(lines))

    def test_doctor_failure_is_shown(self):
        probes, _ = fakes()
        probes['doctor'] = lambda: ('FAIL  root: running as root\ndoctor: 0 ok, 0 warn, 1 fail', [{'level': 'fail'}])
        _, text = run(['--yes'], probes)
        self.assertIn('FAIL  root', text)
        self.assertIn('doctor found a problem', text)

    def test_roster_is_read_before_the_demo_card_opens(self):
        probes, rec = fakes()
        code, _ = run(['--yes', '--demo', '--interface-language', 'ja'], probes)
        self.assertEqual((code, rec['order']), (0, ['roster', ('demo', 'ja')]))

    def test_failed_reading_is_one_line_and_setup_finishes(self):
        probes, rec = fakes()
        probes['read_roster'] = lambda: 'no answer'
        code, text = run(['--yes', '--demo'], probes)
        self.assertEqual((code, rec['demo']), (0, 1))
        line, = [x for x in text.splitlines() if 'could not read the AI tools (no answer)' in x]
        self.assertIn('Next: run `AVALON_AUTOMATION=usage', line)
        self.assertNotIn('roster saved', text)

    def test_read_roster_environment_and_failures(self):
        import paths
        calls = []

        def read(at=None, code=0, error=None, agents=()):
            def fake(cmd, **kw):
                calls.append((cmd, kw))
                if error:
                    raise error
                if at is not None:
                    with open(os.path.join(state, 'roster.json'), 'w') as f:
                        json.dump({'checked_at': at, 'agents': agents}, f)
                return subprocess.CompletedProcess(cmd, code, '', '')
            with tempfile.TemporaryDirectory() as state, mock.patch.object(paths, 'STATE', state), \
                    mock.patch.object(setup_cli.time, 'time', lambda: NOW), mock.patch.object(setup_cli.subprocess, 'run', fake):
                return setup_cli.read_roster()
        with mock.patch.dict(os.environ, {'CLAUDECODE': '1'}):
            self.assertIsNone(read(at=NOW))
        cmd, kw = calls[0]
        self.assertEqual(cmd[1:], [setup_cli.DISPATCH, 'who', '--due'])
        self.assertEqual((kw['env']['AVALON_AUTOMATION'], kw['timeout']), ('usage', setup_cli.ROSTER_TIMEOUT_S))
        self.assertIn('exited 3', read(at=NOW, code=3))
        self.assertIn('not updated', read(at=NOW - 60))
        self.assertIn('missing or unreadable', read())
        week = {'name': 'week', 'used_pct': 10, 'resets_at': NOW + 86400}
        for quota, bad in ((None, True), ({'windows': [], 'visible': False}, True), ({'windows': [week], 'checked_at': NOW - 86400}, True),
                           ({'windows': [week], 'checked_at': NOW}, False)):       # `who` exits 0 in all of these
            row = {'agent': 'claude', 'ready_unverified': True, 'quota': quota}
            self.assertEqual(read(at=NOW, agents=[row]), 'no usable quota reading for claude' if bad else None)
            self.assertIsNone(read(at=NOW, agents=[dict(row, ready_unverified=False)]))      # not signed in: nothing to read
        self.assertIn('no answer', read(error=subprocess.TimeoutExpired('who', 1)))

    def test_demo_card_can_start_in_every_language(self):
        import avalon_cli, brief, scheduler
        with open(os.path.join(ROOT, 'orchestration', 'scheduler.json')) as f:
            shipped = json.load(f)
        day = time.strftime('%Y-%m-%d', time.gmtime(NOW - 7 * 86400))      # the brief is required for this card
        self.assertEqual(set(setup_cli.DEMO_BRIEF), set(setup_cli.LANGS))
        self.sample()
        for lang in setup_cli.LANGS:
            card = setup_cli.demo_card(lang)
            self.assertEqual((card['priority'], card['grade']), ('P1', 'simple'))
            self.assertEqual(brief.check(card['brief'], lang), [], lang)
            with mock.patch.object(brief, '_interface_lang', lambda _lang, use=lang: use):
                self.assertEqual(avalon_cli.plan(card)['problems'], [], lang)
            for cfg in ({}, shipped):
                task = dict(card, id='demo', added=NOW)
                self.assertIsNone(scheduler.live_gate(task, dict(cfg, brief_required_from=day), 0), lang)

    def sample(self):
        """The sample project, made in a temporary state and settings folder that stay in use until the test ends."""
        d = tempfile.mkdtemp()
        env = mock.patch.dict(os.environ, {'AVALON_STATE': os.path.join(d, 'state'), 'AVALON_PRIVATE': os.path.join(d, 'private')})
        env.start()
        self.addCleanup(env.stop)
        return setup_cli.make_sample_project()

    def test_demo_card_works_in_a_sample_project(self):
        import paths, projects
        repo = self.sample()
        git = lambda *a: subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
        self.assertEqual(setup_cli.demo_card('en')['project'], setup_cli.SAMPLE)
        got = projects.get(setup_cli.SAMPLE)
        self.assertEqual((got['repo'], repo), (repo, os.path.join(paths.STATE, 'sample-project')))
        self.assertFalse(got.get('build') or got.get('deploy'))
        self.assertEqual((git('branch', '--show-current'), git('status', '--porcelain')), ('main', ''))
        r = subprocess.run(got['test'].split(), cwd=repo, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Ran 1 test', r.stderr)
        self.assertEqual(git('status', '--porcelain'), '')
        with open(os.path.join(repo, 'README.md'), 'a') as f:       # a second run keeps what is there
            f.write('mine')
        head = git('rev-parse', 'HEAD')
        setup_cli.make_sample_project()
        self.assertEqual((git('rev-parse', 'HEAD'), git('diff', '--name-only')), (head, 'README.md'))

    def test_sample_project_is_stored_with_its_true_path(self):
        import paths, projects
        with mock.patch.object(paths, 'true_folder', side_effect=lambda p: p.replace('/state/', '/State/')):
            repo = self.sample()
        self.assertTrue(repo.endswith('/State/sample-project'))
        self.assertEqual(projects._saved_projects()[setup_cli.SAMPLE]['repo'], repo)

    def test_no_sample_project_no_card(self):
        with mock.patch.object(setup_cli, 'make_sample_project', side_effect=OSError('disk full')), \
                mock.patch.object(setup_cli.subprocess, 'run', side_effect=AssertionError('opened a card')):
            self.assertIn('(disk full); no card was opened', setup_cli.open_demo('en'))

    def test_real_writers_save_settings(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {'AVALON_PRIVATE': d}):
            setup_cli.save_languages('ja', 'zh-TW')
            with open(os.path.join(d, 'settings', 'projects.json')) as f:
                data = json.load(f)
        self.assertEqual((data['interface_language'], data['work_language']), ('ja', 'zh-TW'))

    def test_unwritable_home_is_one_plain_line(self):
        with tempfile.TemporaryDirectory() as d:
            blocked = os.path.join(d, 'file')               # a file where the folder should go: fails for root too
            open(blocked, 'w').close()
            probes, rec = fakes()
            probes['save_languages'] = setup_cli.save_languages
            with mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(blocked, 'private')}):
                code, text = run(['--yes', '--demo'], probes)
        self.assertEqual((code, rec['order']), (1, []))
        self.assertIn(f'Setup stopped: cannot write {blocked}', text.splitlines()[-1])

    def test_last_line_leads_to_the_guide_for_the_own_project(self):
        probes, _ = fakes()
        last = run(['--yes'], probes)[1].splitlines()[-1]
        self.assertTrue(last.startswith('Next: docs/your-project.md '), last)
        self.assertIn('Register the project before you open the card', last)
        self.assertTrue(os.path.exists(os.path.join(ROOT, 'docs', 'your-project.md')))

    def test_vendors_match_dispatch_providers(self):
        """binary and sign-in provider must stay the ones the dispatcher uses (skills/dispatch/providers.json)."""
        with open(os.path.join(ROOT, 'skills', 'dispatch', 'providers.json')) as f:
            provs = json.load(f)
        for key, _label, binary, provider, install, _login in setup_cli.VENDORS:
            self.assertIn(key, provs)
            self.assertTrue(install)
            if provider is not None:
                self.assertEqual((binary, provider), (provs[key]['bin'], provs[key]['login']), key)

    def test_bin_routes_setup(self):
        r = subprocess.run([os.path.join(ROOT, 'bin', 'avalon'), 'setup', '--help'], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn('--interface-language', r.stdout)



class OwnProjectGuide(unittest.TestCase):
    """What docs/your-project.md tells people to type and to save works."""
    def setUp(self):
        with open(os.path.join(ROOT, 'docs', 'your-project.md'), encoding='utf-8') as f:
            self.page = f.read()
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = dict({k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, HOME=self.home, GIT_CONFIG_NOSYSTEM='1',
                        **{f'GIT_{who}_{what}': 'o@localhost' for who in ('AUTHOR', 'COMMITTER') for what in ('NAME', 'EMAIL')})
        self.own, self.clone = (os.path.join(self.home, p) for p in ('code/shop', 'avalon-projects/shop'))

    def blocks(self, heading, lang='sh'):
        """The code of one section."""
        part = re.split(r'^## ', self.page, flags=re.M)
        text = next(p for p in part if p.startswith(heading + '\n'))
        return re.findall(rf'^```{lang}\n(.*?)^```$', text, re.M | re.S)

    def sh(self, script):
        r = subprocess.run(['bash', '-e', '-c', script], cwd=self.home, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, f'{script}\n{r.stdout}{r.stderr}')
        return r.stdout

    def commit(self, folder, name):
        self.sh(f'cd {folder} && echo {name} > {name} && git add {name} && git commit -qm {name}')

    def card(self, n):
        """A change that Avalon merged into the clone."""
        self.sh(f'cd {self.clone} && git checkout -q -b avalon/wt-{n}')
        self.commit(self.clone, f'card{n}')
        self.sh(f'cd {self.clone} && git checkout -q main && git merge -q --no-ff --no-edit avalon/wt-{n} && git branch -q -d avalon/wt-{n}')

    def files(self, folder):
        return set(self.sh(f'git -C {folder} ls-files').split())

    def test_settings_example_with_a_download_is_accepted(self):
        import projects, schema_check, test_sandbox
        heading = '2. Check the test command the way Avalon runs it'
        (text,) = self.blocks(heading, 'json')
        entry = json.loads(text)
        self.assertEqual(schema_check.validate(entry, schema_check.load('projects')), [])
        self.assertTrue(schema_check.validate({'shop': dict(entry['shop'], test_sandbox={'fetsh': 'npm ci'})}, schema_check.load('projects')))
        path = os.path.join(self.home, 'private', 'settings', 'projects.json')
        os.makedirs(os.path.dirname(path))
        with open(path, 'w') as f:
            f.write(text)
        with mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.home, 'private')}):
            shop = projects.get('shop')
        self.assertEqual((shop['test'], test_sandbox.settings(shop)['fetch'], test_sandbox.settings(shop)['network']), ('npm test', 'npm ci', 'loopback'))
        self.assertNotIn('npm ci', ''.join(self.blocks(heading)))                # never in the test command: it has no network

    def test_both_folders_keep_in_step_and_a_change_is_undone(self):
        self.sh(f'git init -q -b main {self.own}')
        self.commit(self.own, 'first')
        (clone,) = [b for b in self.blocks('1. Make a clone for Avalon') if 'git clone' in b]
        self.sh(clone.replace('<address-of-your-repository>', '~/code/shop'))
        into_clone, into_own = self.blocks('Keep the two folders in step')
        self.commit(self.own, 'mine1')
        self.card(1)                                                              # now both folders have a commit the other lacks
        self.sh(into_clone)
        self.assertLessEqual({'mine1', 'card1'}, self.files(self.clone))
        self.commit(self.own, 'mine2')
        self.card(2)
        self.sh(into_own)
        self.assertLessEqual({'mine1', 'mine2', 'card1', 'card2'}, self.files(self.own))
        self.sh(into_clone)
        (undo,) = self.blocks('Undo a change')
        merges = self.sh(undo[:undo.index('git revert')]).splitlines()
        self.assertNotIn("'avalon/wt-1'", merges[0])                              # not the newest one: HEAD would undo something else
        (merge,) = [line.split()[0] for line in merges if line.endswith("Merge branch 'avalon/wt-1'")]
        undo, n = re.subn(r'(git revert --no-edit -m 1) [0-9a-f]{7,}$', rf'\1 {merge}', undo, flags=re.M)
        self.assertEqual(n, 1, undo)
        self.sh(undo)
        self.sh(into_own)
        for folder in (self.clone, self.own):
            self.assertEqual(self.files(folder), {'first', 'mine1', 'mine2', 'card2'})


if __name__ == '__main__':
    unittest.main()

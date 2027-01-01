"""The automatic checks (orchestration/checks.py): shape of the JSON, an exception becomes a failed item, exit codes; temporary result file."""
import _util  # replaces HOME first
import contextlib, io, json, os, shutil, subprocess, tempfile, time, unittest, urllib.error
from pathlib import Path
from unittest import mock

import checks


def boom():
    raise RuntimeError('simulated failure')


class TestChecks(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix='checks-test-')
        self.addCleanup(shutil.rmtree, self.state, True)
        for p in (mock.patch.object(checks, 'STATE', self.state), mock.patch.object(checks, 'OUT', f'{self.state}/checks.json'),
                  mock.patch.dict(os.environ, {'AVALON_TESTS_RUNNING': '1'})):
            p.start()
            self.addCleanup(p.stop)

    def run_main(self, subset, *argv):
        out = io.StringIO()
        with mock.patch.object(checks, 'CHECKS', subset), mock.patch('sys.argv', ['checks.py', *argv]), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                checks.main()
        return cm.exception.code, out.getvalue()

    def test_json_shape_and_failure(self):
        subset = [('python', 'Python compiles', checks.c_python), ('json', 'Settings files', checks.c_json),
                  ('disk', 'Disk', checks.c_disk), ('boom', 'Boom', boom), ('tests', 'Unit tests', checks.c_tests)]
        core = os.path.join(self.state, 'core')              # this checkout, but with its own empty task list
        os.makedirs(os.path.join(core, 'backlog'))
        for d in ('hub-web', 'orchestration', 'skills'):
            os.symlink(os.path.join(_util.CORE, d), os.path.join(core, d))
        with open(os.path.join(core, 'backlog', 'tasks.json'), 'w') as f:
            f.write('{"tasks": []}')
        with mock.patch.object(checks, 'CORE', core):
            code, out = self.run_main(subset, '--json')
        self.assertEqual(code, 1)
        d = json.loads(out)
        self.assertEqual(set(d), {'ts', 'passed', 'total', 'checks'})
        self.assertEqual(d['total'], 5)
        self.assertEqual([c['key'] for c in d['checks']], ['python', 'json', 'disk', 'boom', 'tests'])
        for c in d['checks']:
            self.assertEqual(set(c), {'key', 'name', 'ok', 'detail', 'ms'})
            self.assertIsInstance(c['ok'], bool)
            self.assertIsInstance(c['detail'], str)
            self.assertIsInstance(c['ms'], int)
        by = {c['key']: c for c in d['checks']}
        self.assertFalse(by['boom']['ok'])
        self.assertIn('RuntimeError', by['boom']['detail'])
        self.assertTrue(by['python']['ok'], by['python']['detail'])
        self.assertTrue(by['json']['ok'], by['json']['detail'])
        self.assertEqual(by['tests']['detail'], 'skipped inside a test run')
        self.assertEqual(d['passed'], sum(c['ok'] for c in d['checks']))
        self.assertEqual(json.load(open(checks.OUT)), d)          # written to the (temporary) result file

    def test_python_checks_extracted_avalon_modules(self):
        module = Path(self.state) / 'hub-web' / 'avalon' / 'x.py'
        module.parent.mkdir(parents=True)
        module.write_text('def broken(:\n', encoding='utf-8')
        with mock.patch.object(checks, 'CORE', self.state):
            ok, detail = checks.c_python()
        self.assertFalse(ok)
        self.assertIn('x.py:1', detail)

    def test_backup_is_red_while_the_snapshot_was_skipped(self):
        now = 1_800_000_000
        for detail, want in (('Pushed 3 commit(s); snapshot skipped (code 5, see backup.log); 2 file(s) changed but not committed', False),
                             ('Up to date', True)):
            Path(self.state, 'backup.json').write_text(json.dumps({'ts': now - 3600, 'ok': True, 'detail': detail, 'phase': ''}))
            with mock.patch.object(checks.time, 'time', return_value=now):
                self.assertEqual(checks.c_backup()[:2], (want, f'{detail}, 1 h ago'))

    def test_all_pass_summary(self):
        code, out = self.run_main([('a', 'Always', lambda: (True, 'fine')), ('b', 'Also', lambda: (1, 'truthy'))])
        self.assertEqual(code, 0)
        self.assertIn('2 / 2 passed', out)
        self.assertTrue(json.load(open(checks.OUT))['checks'][1]['ok'] is True)

    def test_unit_tests_check_parses_results(self):
        fake = lambda rc, err: mock.patch.object(checks, 'run', return_value=subprocess.CompletedProcess([], rc, '', err))
        with mock.patch.dict(os.environ):
            os.environ.pop('AVALON_TESTS_RUNNING')
            self.enterContext(mock.patch.object(checks.time, 'time', return_value=1_800_000_000))
            self.enterContext(mock.patch('test_select.take', side_effect=lambda *a: os.open(os.devnull, os.O_RDONLY)))
            self.enterContext(mock.patch('test_loops.last_pass', return_value=None))
            self.enterContext(mock.patch('test_loops.quest_waiters', return_value=[]))
            self.enterContext(mock.patch('test_loops._save_pass'))
            with fake(0, '....s\n------\nRan 5 tests in 1.234s\n\nOK (skipped=1)\n'):
                self.assertEqual(checks.c_tests(), (True, '4 / 5 passed in 1 s, 1 skipped (known bugs)'))
            with fake(1, 'F.E..\n=====\nFAIL: test_x (test_a.T.test_x)\n---\nRan 5 tests in 2.0s\n\nFAILED (failures=1, errors=1)\n'):
                ok, detail = checks.c_tests()
                self.assertFalse(ok)
                self.assertEqual(detail, '3 / 5 passed in 2 s; first failure: test_x')
            with fake(124, ''):
                ok, detail = checks.c_tests()
                self.assertIsNone(ok)                       # unknown, not failing
                self.assertIn('no result', detail)
                self.assertNotIn('fail', detail.lower())
            with fake(1, 'something broke before the first test\n'):
                self.assertIsNone(checks.c_tests()[0])
            for err in (OSError(28, 'No space left on device'), subprocess.TimeoutExpired('x', 1)):
                with mock.patch.object(checks, 'run', side_effect=err):
                    ok, detail = checks.c_tests()
                self.assertIsNone(ok)
                self.assertIn('no result', detail)
            with fake(124, 'FAIL: test_x (test_a.T.test_x)\n---\nRan 5 tests in 2.0s\n\nFAILED (failures=1)\nTimeout: test limit 900 s used up; skipped the rest\n'):
                self.assertEqual(checks.c_tests(), (False, '4 / 5 passed in 2 s, then cut off; first failure: test_x'))     # this one did fail
            with mock.patch.object(checks, 'run', side_effect=subprocess.TimeoutExpired('x', 1, stderr=b'..F..')):
                self.assertEqual(checks.c_tests(), (False, 'the suite was cut off after a test failed'))
            for progress, expected in (('....', None), ('..E.', False)):
                with fake(1, progress + 'Timeout (0:14:20.500000)!\nThread 0x1\n'):
                    self.assertIs(checks.c_tests()[0], expected)

    @mock.patch.object(checks.time, 'time', return_value=1_800_000_000)
    def test_no_result_is_neither_passed_nor_failed(self, _now):
        def broken():
            raise PermissionError(13, 'denied')
        other = ('disk', 'Disk', lambda: (True, 'fine'))
        test = lambda answer: self.run_main([other, ('tests', 'Unit tests', answer)])      # noqa: E731
        busy = lambda: (None, f'test slot busy; {checks.NOT_RUN}')      # noqa: E731
        for n, answer in enumerate((lambda: (None, 'cut off: no result'), busy, broken), 1):
            code, out = test(answer)
            d = json.load(open(checks.OUT))
            row = d['checks'][1]
            self.assertEqual((code, d['passed'], d['total'], row['ok'], row['no_result']), (0, 1, 2, None, n))      # n = runs in a row
            self.assertEqual(row.get('slot_busy', False), answer is busy)
            self.assertIn('?     Unit tests', out)
            self.assertIn('1 / 2 passed, 1 without a result', out)
            self.assertNotIn('no_result', d['checks'][0])
        def stopped():
            raise KeyboardInterrupt('service stopped')
        with mock.patch.object(checks, 'CHECKS', [other, ('tests', 'Unit tests', stopped)]), mock.patch('sys.argv', ['checks.py']):
            self.assertRaises(KeyboardInterrupt, checks.main)
        test(busy)                                                  # the stopped run left no row; the count goes on
        self.assertEqual(json.load(open(checks.OUT))['checks'][1]['no_result'], 4)
        self.assertEqual(test(lambda: (False, '1 / 2 passed'))[0], 1)
        d = json.load(open(checks.OUT))
        self.assertNotIn('no_result', d)
        self.assertNotIn('no_result', d['checks'][1])
        test(busy)
        self.assertEqual(json.load(open(checks.OUT))['checks'][1]['no_result'], 1)

    def test_site_shows_no_result_as_unknown(self):
        import server
        row = {'key': 'tests', 'name': 'Unit tests', 'detail': 'cut off: no result'}
        self.assertEqual(server.check_issue(dict(row, ok=None, no_result=1)), {'owner': 'system', 'level': 'info', 'text': 'Unit tests: cut off: no result'})
        self.assertIsNone(server.check_issue(dict(row, ok=True, no_result=1)))
        self.assertIsNone(server.check_issue(dict(row, ok=True)))
        self.assertEqual(server.check_issue(dict(row, ok=False))['text'], 'Check failing: Unit tests: cut off: no result')
        self.assertIsNone(server.check_issue(dict(row, ok=False), handled=True))
        self.assertEqual(server.check_issue(dict(row, ok=True, info=True, level='warn'))['level'], 'info')

    def test_results_written_as_each_check_ends(self):
        seen = []
        def mid():
            seen.append([c['key'] for c in json.load(open(checks.OUT))['checks']])
            return False, 'disk full'
        def cut():
            seen.append([c['key'] for c in json.load(open(checks.OUT))['checks']])
            raise KeyboardInterrupt('service stopped')
        subset = [('a', 'First', lambda: (True, 'ok')), ('b', 'Second', mid), ('c', 'Cut', cut)]
        with mock.patch.object(checks, 'CHECKS', subset), mock.patch('sys.argv', ['checks.py']):
            with self.assertRaises(KeyboardInterrupt):
                checks.main()
        self.assertEqual(seen, [['a'], ['a', 'b']])
        saved = json.load(open(checks.OUT))
        self.assertEqual((saved['passed'], saved['total'], [c['key'] for c in saved['checks']]), (1, 2, ['a', 'b']))

    def test_public_export_warns_with_file_and_line_never_the_word(self):
        import public_export
        repo, private = os.path.join(self.state, 'repo'), os.path.join(self.state, 'private', 'settings')
        def write(rel, text, root=repo):
            os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
            with open(os.path.join(root, rel), 'w') as f:
                f.write(text)
        snapshot = lambda: {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for d in (repo, private) for p in Path(d).rglob('*') if p.is_file()}
        write('orchestration/file-owners.json', json.dumps({'groups': [{'class': 'core', 'patterns': ['src/**']}]}))
        write('src/a.py', 'A = 1\n# zorblat\n# Zorblat\n')
        write('src/zorblat.py', 'B = 1\n')
        subprocess.run(['git', 'init', '-q', repo], check=True)
        clock, get = [1_800_000_000], checks.paths.get
        self.enterContext(mock.patch.object(checks.paths, 'get', lambda n: os.path.dirname(private) if n == 'PRIVATE' else get(n)))
        self.enterContext(mock.patch.object(checks, 'CORE', repo))
        self.enterContext(mock.patch.object(checks.time, 'time', lambda: clock[0]))
        check = self.enterContext(mock.patch.object(public_export, 'check', wraps=public_export.check))
        def row():
            with mock.patch.dict(checks.PREVIOUS, clear=True):
                code, out = self.run_main([('disk', 'Disk', checks.c_disk), ('public_export', 'Public files are clean', checks.c_public_export)])
                self.assertNotIn('zorblat', (out + open(checks.OUT).read()).lower())
            return json.load(open(checks.OUT))['checks'][1]

        r = row()                                                   # no list on this machine: nothing is looked at
        self.assertEqual((r['ok'], r['detail'], check.call_count), (True, 'not used here: there is no private word list (engine-privacy.json)', 0))
        for text in ('{broken', '{"words": []}'):                   # a list that cannot be used is not the same as no list
            write('engine-privacy.json', text, private)
            r = row()
            self.assertEqual((r['level'], 'cannot be read' in r['detail']), ('warn', True), text)
        write('engine-privacy.json', '{"words": ["Zorblat"]}', private)
        os.utime(os.path.join(private, 'engine-privacy.json'), (clock[0] - 86400,) * 2)
        before, calls = snapshot(), check.call_count
        r = row()
        self.assertEqual({k: r[k] for k in ('ok', 'info', 'level', 'owner', 'detail')},
                         {'ok': True, 'info': True, 'level': 'warn', 'owner': 'system', 'detail':
                          'warn: 3 problems, the public export would be refused: src/a.py:2: private word; src/a.py:3: private word; src/[hidden].py: private word in the path'})
        clock[0] += 3600
        row()                                                       # still something to repair: looked at again
        self.assertEqual((check.call_count, snapshot()), (calls + 2, before))
        os.remove(os.path.join(repo, 'src/zorblat.py'))
        write('src/a.py', 'A = 1\n')
        self.assertEqual(row()['detail'], '0 problems in the public files, names and every line')
        for _ in range(22):                                         # clean: once a day
            clock[0] += 3600
            self.assertEqual(row()['level'], 'ok')
        self.assertEqual(check.call_count, calls + 3)
        clock[0] += 3600
        row()
        self.assertEqual(check.call_count, calls + 4)
        os.utime(os.path.join(private, 'engine-privacy.json'), (clock[0] + 60,) * 2)
        clock[0] += 3600
        row()                                                       # the list was changed: looked at again
        self.assertEqual(check.call_count, calls + 5)
        with mock.patch.dict('sys.modules', public_export=None):    # the read-only engine copy
            clock[0] += 86400
            self.assertIn('this copy has no public export', row()['detail'])
        with mock.patch.object(public_export, 'check', side_effect=PermissionError(13, 'denied', '/x/zorblat.py')):
            clock[0] += 86400
            self.assertIn('could not be checked (PermissionError)', row()['detail'])

    def test_registry(self):
        keys = [k for k, _, _ in checks.CHECKS]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIn(('tests', 'Unit tests'), [(k, n) for k, n, _ in checks.CHECKS])
        self.assertIn(('capacity', 'Capacity forecast', checks.c_capacity), checks.CHECKS)
        self.assertIn(('public_export', 'Public files are clean', checks.c_public_export), checks.CHECKS)
        self.assertIn(('needs_owner', 'Home issues have an owner', checks.c_needs_owner), checks.CHECKS)
        self.assertIn(('warning_lights', 'Every warning light has a reason', checks.c_warning_lights), checks.CHECKS)
        for _, name, fn in checks.CHECKS:
            self.assertTrue(callable(fn) and name)

    def test_page_check_sends_the_token_only_to_our_listener(self):
        token = checks.paths.local_token(create=True)
        other = 'the process listening on the port belongs to another account'
        with mock.patch.dict(os.environ, {'AVALON_CHECK_LISTENER': '1'}):
            with mock.patch.object(checks.paths, '_listen_uids', return_value={os.getuid()}):
                req = checks.local_get('/metrics')
                self.assertEqual(req.get_header('X-avalon-local'), token)
            with mock.patch.object(checks.paths, '_listen_uids', return_value={os.getuid() + 1}):
                with mock.patch('urllib.request.urlopen') as urlopen:
                    with self.assertRaises(OSError) as raised:
                        checks.local_get('/api/state')
                    ok, detail = checks.c_pages()
                urlopen.assert_not_called()
                self.assertIn(other, str(raised.exception))
                self.assertFalse(ok)
                self.assertIn(other, detail)
                self.assertNotIn(token, detail)
            with mock.patch.object(checks.paths, '_listen_uids', return_value=set()):
                with mock.patch('urllib.request.urlopen') as urlopen:
                    ok, detail = checks.c_pages()
                urlopen.assert_not_called()
                self.assertFalse(ok)
                self.assertIn('the site is down', detail)
                self.assertNotIn(token, detail)

    def test_live_site_read_only(self):
        try:
            ok, detail = checks.c_site()
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            self.skipTest(f'console not reachable: {e}')
        self.assertIsInstance(ok, bool)
        self.assertRegex(detail, r'\d+ ms')


class TestNeedsOwner(unittest.TestCase):
    valid_issues = [
        {'owner': 'arthur', 'level': 'bad', 'text': 'Vault key missing',
         'needs_arthur': {'category': 'access', 'because': 'Only Arthur can authorize a replacement.'}},
        {'owner': 'arthur', 'level': 'warn', 'text': 'Review pending',
         'needs_arthur': {'category': 'risk', 'because': 'Only Arthur can accept the downtime.'}},
        {'owner': 'system', 'level': 'info', 'text': 'Routine maintenance'},
    ]

    def test_valid_issues(self):
        self.assertEqual(checks.needs_owner_problems(self.valid_issues), [])

    def test_invalid_owner(self):
        text = 'x' * 61
        issues = [text, {'level': 'warn', 'text': 'Missing'},
                  {'owner': 'other', 'level': 'info', 'text': 'Unknown'}]
        self.assertEqual(checks.needs_owner_problems(issues),
                         ['no owner: ' + text[:60], 'no owner: Missing', 'no owner: Unknown'])

    def test_invalid_level(self):
        issue = {'owner': 'system', 'level': 'error', 'text': 'Unexpected severity'}
        self.assertEqual(checks.needs_owner_problems([issue]), ['bad level: Unexpected severity'])

    def test_arthur_requires_explicit_decision(self):
        issue = {'owner': 'arthur', 'level': 'bad', 'text': 'Review pending'}
        self.assertEqual(checks.needs_owner_problems([issue]), ['missing owner decision: Review pending'])
        self.assertEqual(checks.needs_owner_problems([dict(issue, owner='system')]), [])

    def test_check_passes(self):
        with mock.patch.object(checks, 'fetch_site_state', return_value={'issues': self.valid_issues}):
            self.assertEqual(checks.c_needs_owner(), (True, '3 issues: 2 for the owner, 1 handled by the system'))

    def test_check_reports_first_three_problems(self):
        issues = [{'level': 'warn', 'text': text} for text in ('one', 'two', 'three', 'four')]
        with mock.patch.object(checks, 'fetch_site_state', return_value={'issues': issues}):
            self.assertEqual(checks.c_needs_owner(), (False, 'no owner: one; no owner: two; no owner: three'))

    def test_check_skips_unreachable_site(self):
        with mock.patch.object(checks, 'fetch_site_state', side_effect=urllib.error.URLError('unreachable')):
            self.assertEqual(checks.c_needs_owner(), (True, 'site not reachable; skipped'))


class TestWarningLights(unittest.TestCase):
    def test_passes_when_every_warning_has_a_reason(self):
        state = {'agents': [{'agent': 'hub', 'providers': [
            {'provider': 'claude', 'light': {'level': 'good', 'why': 'Reachable · Claude app'}},
            {'provider': 'codex', 'light': {'level': 'warn', 'why': 'signed in, not verified yet'}},
            {'provider': 'grok', 'light': {'level': 'bad', 'why': 'Signed out'}},
            {'provider': 'antigravity', 'light': {'level': 'good', 'why': ''}},
        ]}]}
        self.assertEqual(checks.warning_light_problems(state), [])
        with mock.patch.object(checks, 'fetch_site_state', return_value=state):
            self.assertEqual(checks.c_warning_lights(), (True, '4 provider lights, each warning has a reason'))

    def test_fails_on_empty_why_or_missing_rule(self):
        state = {'agents': [
            {'agent': 'hub', 'providers': [
                {'provider': 'codex', 'light': {'level': 'warn', 'why': ''}},
                {'provider': 'grok', 'light': {'level': 'bad', 'why': 'No status rule for this vendor'}},
                {'provider': 'claude', 'light': {'level': 'warn', 'why': '   '}},
            ]},
            {'agent': 'other-agent', 'providers': [
                {'provider': 'antigravity', 'light': {'level': 'warn'}},
                {'provider': 'other', 'logged_in': True},
            ]},
        ]}
        self.assertEqual(checks.warning_light_problems(state), [
            'hub/codex/',
            'hub/grok/No status rule for this vendor',
            'hub/claude/   ',
            'other-agent/antigravity/',
        ])
        with mock.patch.object(checks, 'fetch_site_state', return_value=state):
            ok, detail = checks.c_warning_lights()
        self.assertFalse(ok)
        self.assertEqual(detail, 'hub/codex/; hub/grok/No status rule for this vendor; hub/claude/   ; other-agent/antigravity/')

    def test_skips_unreachable_site(self):
        with mock.patch.object(checks, 'fetch_site_state', side_effect=urllib.error.URLError('unreachable')):
            self.assertEqual(checks.c_warning_lights(), (True, 'site not reachable; skipped'))


class TestDispatchRunaway(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix='runaway-test-')
        self.addCleanup(shutil.rmtree, self.state, True)
        p = mock.patch.object(checks, 'STATE', self.state)
        p.start()
        self.addCleanup(p.stop)

    def write(self, rows):
        with open(f'{self.state}/dispatch.jsonl', 'w') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')

    def rows(self, req, n, mode='work', age=60):
        return [{'ts': time.time() - age, 'from': 'a', 'to': 'b', 'mode': mode, 'request': req, 'exit': 0} for _ in range(n)]

    def check(self, branches=0, git_rc=0):
        out = mock.Mock(returncode=git_rc, stdout='\n'.join(f'refs/heads/avalon/wt-{i}' for i in range(branches)))
        with mock.patch.object(checks, 'run', return_value=out):
            return checks.c_dispatch_runaway()

    def test_normal_passes(self):
        self.write(self.rows('r1', 3) + self.rows('r2', 6))
        self.assertTrue(self.check(10)[0])

    def test_seven_work_fails(self):
        self.write(self.rows('abc123', 7))
        ok, detail = self.check()
        self.assertFalse(ok)
        self.assertIn('abc123 x7', detail)

    def test_read_mode_ignored(self):
        self.write(self.rows('r1', 9, mode='read'))
        self.assertTrue(self.check()[0])

    def test_old_rows_ignored(self):
        self.write(self.rows('r1', 9, age=90000))
        self.assertTrue(self.check()[0])

    def test_many_branches_fails(self):
        self.write([])
        ok, detail = self.check(31)
        self.assertFalse(ok)
        self.assertIn('31', detail)
        self.assertTrue(self.check(30)[0])

    def test_git_failure_not_a_failure(self):
        self.write(self.rows('r1', 1))
        self.assertTrue(self.check(99, git_rc=128)[0])
        with mock.patch.object(checks, 'run', side_effect=OSError('no git')):
            self.assertTrue(checks.c_dispatch_runaway()[0])

    def test_no_log_passes(self):
        ok, detail = self.check()
        self.assertTrue(ok)
        self.assertIn('no dispatch log', detail)


if __name__ == '__main__':
    unittest.main()

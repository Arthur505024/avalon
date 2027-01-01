"""Doctor line, card summary and board line when tests run without full isolation."""
import _util  # replaces HOME first
import json, os, subprocess, tempfile, unittest
from unittest.mock import patch

import doctor, projects, quest_runner, test_sandbox


class DoctorLine(unittest.TestCase):
    def line(self, exit_code, mode='on'):
        with tempfile.TemporaryDirectory() as d:
            fake = None if exit_code is None else os.path.join(d, 'bwrap')
            if fake:
                with open(fake, 'w') as f:
                    f.write(f'#!/bin/sh\necho denied >&2\nexit {exit_code}\n')
                os.chmod(fake, 0o755)
            with patch.object(test_sandbox, 'find_bwrap', lambda: fake), \
                    patch.object(projects, '_saved_projects', lambda: {'demo': {'test_sandbox': {'mode': mode}}}):
                return doctor.check_tests({'test_sandbox': doctor.probe_test_sandbox})[:2]

    def test_states(self):
        self.assertEqual(self.line(0), ('ok', 'test sandbox starts here'))
        for code, why in ((None, 'is not installed'), (1, 'denied')):
            level, text = self.line(code)
            self.assertEqual(level, 'warn')
            self.assertIn(why, text)
            self.assertIn("tests written by an AI run with this account's access", text)
        level, text = self.line(0, 'off')
        self.assertEqual(level, 'warn')
        self.assertIn('for demo', text)


class CardNote(unittest.TestCase):
    KIND = 'partial: no bwrap'
    DONE = f'tests ran without full isolation ({KIND}); done'

    def setUp(self):
        self.t = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'AVALON_STATE': self.t}))
        self.st = {'id': 'note-card'}

    def run_tests(self, state, *, fetch='', step='test', n=[0]):
        """One real run of a test step whose isolation is made up; its log is new each time."""
        n[0] += 1
        log = f'{self.t}/{n[0]}.log'
        box = lambda cmd, *a, **kw: test_sandbox.Wrapped(list(cmd), *state.split(': '))      # noqa: E731
        with patch.object(test_sandbox, 'wrap', box), patch.object(test_sandbox, 'find_bwrap', lambda: None):
            self.st['step'] = step
            line = test_sandbox.launch_line(self.st, ['true'], self.t, self.t, {'test_sandbox': {'fetch': fetch}}, {}, log=log, probe=lambda b: (False, ''))
        subprocess.run(['bash', '-c', f'{line} >{log} 2>&1'], cwd=self.t, timeout=60)

    def row(self, step='test', **ctx):
        return test_sandbox.row_note(self.st, {'step': step, **ctx}, '3 tests OK (1.0s)')

    def test_one_partial_run_counts_for_the_card_and_only_its_own_row_names_it(self):
        self.run_tests('isolated: x')
        self.assertEqual((self.row(), test_sandbox.noted(self.st, 'done')), ('3 tests OK (1.0s)', 'done'))
        self.run_tests(self.KIND)
        self.assertEqual(self.row(), f'3 tests OK (1.0s)\ntests not fully isolated ({self.KIND})')
        self.run_tests('isolated: x')
        self.assertEqual(self.row(), '3 tests OK (1.0s)')
        self.assertEqual(test_sandbox.noted(self.st, 'done'), self.DONE)
        self.assertIn(self.KIND, self.row('done'))

    def test_a_run_that_starts_in_this_tick_belongs_to_the_next_row(self):
        before = self.st.get('sandbox_run')
        self.run_tests(self.KIND)
        self.assertNotIn('isolated', self.row('verify', run=before))
        self.assertIn(self.KIND, self.row(run=self.st['sandbox_run']))

    def test_a_failed_download_is_no_run_of_the_tests(self):
        self.run_tests(self.KIND, fetch='exit 7')
        self.run_tests('isolated: x')
        self.assertEqual((self.row(), test_sandbox.noted(self.st, 'done')), ('3 tests OK (1.0s)', 'done'))
        self.run_tests(self.KIND, fetch='true')
        self.assertTrue(test_sandbox.noted(self.st, 'done').startswith('tests ran without full isolation (partial: no bwrap;'))

    def test_deploy_log(self):
        for more, want in (('', 'done'), (test_sandbox.STARTED + '\n', self.DONE), (f'x\n{test_sandbox.STARTED}\n', 'done')):
            with open(f'{self.t}/d.log', 'w') as f:
                f.write(f'phase: tests running\n[sandbox] {self.KIND}\n{more}')
            st = {'id': 'note-card', 'step': 'deploy', 'log': f'{self.t}/d.log'}
            test_sandbox.note_from_log(st)
            self.assertEqual(test_sandbox.noted(st, 'done'), want)

    def test_the_suite_of_the_deploy_script_says_when_its_tests_start(self):
        import test_duration, test_loops, test_select
        box = lambda cmd, *a, **kw: test_sandbox.Wrapped(['true'] if cmd[0] != 'bash' else cmd, 'partial', 'no bwrap')      # noqa: E731
        for fetch, more in (('exit 7', []), ('sleep 5', []), ('true', [test_sandbox.STARTED])):
            with open(f'{self.t}/note', 'w+') as f, patch.object(test_sandbox, 'wrap', box), patch.object(test_select, 'acquire', lambda *a: ('selected', [], None)), \
                    patch.object(test_select, 'record', lambda *a: None), patch.object(test_loops, 'rev', lambda r: 'HEAD'), \
                    patch.object(test_sandbox.wt_git, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, '')), patch.object(test_sandbox, 'usable', lambda b: (False, '')), \
                    patch.object(test_sandbox, 'int', lambda x: -29 if 'sleep' in fetch else 60, create=True), \
                    patch.object(quest_runner, 'main_copy', lambda *a: (self.t, None)), patch.object(quest_runner, 'drop_main_copy'), \
                    patch.object(projects, 'get', lambda n: {'test_sandbox': {'fetch': fetch}}), patch.dict(os.environ, {test_duration.ENV: '60'}):
                test_sandbox.suite(self.t, f.fileno())
                f.seek(0)
                self.assertEqual(f.read().splitlines()[1:], more)

    def test_earlier_records_of_the_card_count(self):
        os.makedirs(f'{self.t}/quest-runs/sent-back')
        for old, want in (({'sandbox': self.KIND}, self.DONE), ({'sandbox_partial': self.KIND}, self.DONE), ({'sandbox': 'isolated: x'}, 'done'),
                          ({'sandbox': self.KIND, 'sandbox_run': [self.KIND, f'{self.t}/never']}, 'done')):
            with open(f'{self.t}/quest-runs/sent-back/note-card-1.json', 'w') as f:
                json.dump(old, f)
            self.assertEqual(test_sandbox.noted({'id': 'note-card', 'sandbox': 'isolated: x'}, 'done'), want, old)

    def test_the_runner_writes_it_into_the_history(self):
        self.st.update(round=1, started=1, history=[], sandbox=self.KIND, sandbox_run=[self.KIND, None])
        with patch.dict(quest_runner._CTX, {'note-card': {'step': 'test', 'log': None, 'run': self.st['sandbox_run']}}), \
                patch.object(quest_runner.observability, 'step'), patch.object(quest_runner, '_emit_outcome'):
            quest_runner._record(self.st, 'ok', '', 2)
        self.assertIn(f'tests not fully isolated ({self.KIND})', self.st['stages'][0]['summary'])


class Page(unittest.TestCase):
    def test_popup_shows_the_note_with_a_brief_and_in_the_history(self):
        with open(os.path.join(_util.CORE, 'hub-web/quest.html'), encoding='utf-8') as f:
            text = f.read()
        self.assertIn("R && !/^tests ran without full isolation/.test(D.summary || '') ? null : D.summary", text)
        self.assertIn("(/tests not fully isolated \\(.*/.exec(s.summary || '') || [])[0]", text)

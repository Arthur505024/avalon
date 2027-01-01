"""A new install has neither the hourly checks nor the daily catalogue timer of this host: its usage job and `avalon setup` make the two lists the
model matrix needs, so a choice of the owner takes effect. Nothing here reaches the network."""
import _util
import io, json, os, subprocess, sys, tempfile, threading, unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import model_catalogue as mc, model_matrix as mm, model_roster as mr, paths, quest_runner as qr
import setup_cli
from avalon import rules_matrix
from test_model_catalogue import SAMPLE

NOW = 1_800_000_000
CFG = _util.fixture_config('scheduler.json', load=True)


class NewInstall(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.cat, roster = f'{self.state}/model-catalogue.json', f'{self.state}/model-roster.json'
        self.fetched = []
        for target, name, value in ((mc, 'CATALOGUE', self.cat), (mc, '_fetch', lambda url: self.fetched.append(url) or json.dumps(SAMPLE).encode()),
                                    (mr, 'ROSTER', roster), (mr, 'STATE', self.state), (mr, 'AGY_MODELS', f'{self.state}/none.json'),
                                    (mr, 'DISPATCH_LOG', f'{self.state}/none.jsonl'), (mr, 'CLAUDE_CFG', f'{self.state}/none.json'),
                                    (mm, 'STATE', Path(self.state))):
            self.enterContext(mock.patch.object(target, name, value))
        self.d = _util.load('dispatch_new_install', f'{_util.CORE}/skills/dispatch/dispatch')
        who = {'environment': 'hub', 'checked_at': NOW, 'agents': []}
        for name, value in (('STATE', self.state), ('who', lambda *a, **k: who), ('refresh_due', lambda: None)):
            self.enterContext(mock.patch.object(self.d, name, value))
        self.enterContext(mock.patch.object(self.d, '_estimate', side_effect=ValueError))

    def usage_job(self, edition='public'):
        """`dispatch who --due`, what the usage service runs every 10 minutes."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(paths, 'EDITION', edition), redirect_stdout(out), redirect_stderr(err):
            self.d.cmd_who(mock.Mock(due=True, refresh=False, refresh_only=None, json=True))
        self.assertEqual(err.getvalue(), '')

    def matrix(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), mock.patch.dict(os.environ, {'AVALON_ACTOR': 'sam'}):
            try:
                mm.main(list(argv))
            except SystemExit as e:
                return e.code, out.getvalue()
        return 0, out.getvalue()

    def builder(self, grade='dev'):
        return qr._matrix_crew(grade, CFG, 'claude', 'sonnet')[:2]

    def test_an_exact_model_can_be_chosen_after_the_first_usage_run(self):
        code, text = self.matrix('set', 'dev', 'claude', 'model:opus')
        self.assertEqual((code, 'run `avalon setup` once' in text), (2, True))            # says what is missing, not only "Unknown model"
        self.usage_job()
        self.assertEqual(self.matrix('set', 'dev', 'claude', 'model:opus')[0], 0)
        self.assertEqual(self.builder(), ('claude', 'opus'))
        self.assertEqual(self.fetched, [])                                                # no request before a person ran setup

    def test_a_role_takes_effect_after_setup(self):
        self.usage_job()
        code, text = self.matrix('set', 'dev', 'claude', 'strongest')
        self.assertEqual((code, 'saved, but not used yet' in text), (0, True))
        self.assertEqual(self.builder(), ('claude', 'sonnet'))
        self.assertIsNone(setup_cli.PROBES['read_models']())
        self.assertEqual(self.builder(), ('claude', 'fable'))
        self.assertEqual(len(self.fetched), 1)

    def gemini_only(self):
        """Only Gemini is connected, and its own list has only names with an effort."""
        names = ['gemini-4-carbon-high', 'gemini-4-carbon-low']
        self.usage_job()
        roster = mr.load()
        roster['agents']['gemini']['models'] = {n: {'status': 'listed'} for n in names}
        mr.wjson(mr.ROSTER, roster)
        rows = [{'agent': v, 'modes': ['work'], 'installed': v == 'gemini', 'logged_in': v == 'gemini', 'ready': v == 'gemini',
                 'models': [{'id': n} for n in names] if v == 'gemini' else []} for v in ('claude', 'codex', 'gemini')]
        self.enterContext(mock.patch.object(mm, '_dispatch_roster', return_value={'agents': rows}))

    def next_card(self):
        cfg = mm.ready_defaults(CFG)
        return qr._matrix_crew('dev', cfg, *cfg['crew_default']['dev'])[:3]

    def test_an_exact_name_that_the_tool_reports_can_be_chosen(self):
        with open(mr.CLAUDE_CFG, 'w') as f:
            json.dump({'additionalModelOptionsCache': [{'value': 'claude-opus-5-6'}]}, f)
        self.assertIn('there is no list', self.matrix('set', 'dev', 'claude', 'model:claude-opus-5-6')[1])
        self.usage_job()
        self.assertEqual(self.matrix('set', 'dev', 'claude', 'model:claude-opus-5-6')[0], 0)
        self.assertEqual(self.builder(), ('claude', 'claude-opus-5-6'))

    def test_a_role_of_the_only_connected_tool_waits_for_the_list_then_names_a_listed_model(self):
        self.gemini_only()
        with mock.patch.object(mm, '_at', side_effect=lambda names, role: role):          # which role the card is built with
            before = self.next_card()
            code, text = self.matrix('set', 'dev', 'gemini', 'strongest', '--effort', 'low')
            self.assertEqual((code, 'saved, but not used yet' in text), (0, True))
            self.assertEqual((before, self.next_card()), (('gemini', 'strong', None),) * 2)
        mc.refresh(now=NOW)
        self.assertEqual(self.next_card(), ('gemini', 'gemini-4-carbon-low', 'low'))
        self.matrix('set', 'dev', 'gemini', 'strongest')
        self.assertEqual(self.next_card(), ('gemini', 'gemini-4-carbon-high', None))
        self.matrix('clear', 'dev', 'gemini')
        self.assertEqual(self.next_card()[1], 'gemini-4-carbon-high')

    def test_without_the_public_list_an_effort_does_not_hide_the_real_reason(self):
        self.assertIn('there is no list', self.matrix('set', 'dev', 'claude', 'model:opus', '--effort', 'high')[1])
        self.assertIn('Unsupported effort', self.matrix('set', 'dev', 'claude', 'strongest', '--effort', 'huge')[1])

    def test_the_models_page_offers_the_connected_tools_before_the_public_list(self):
        self.gemini_only()
        shown = {v['id']: v for v in rules_matrix.read(self.state)['vendors']}
        self.assertEqual((shown['gemini']['connected'], shown['gemini']['unranked']), (True, ['gemini-4-carbon-high', 'gemini-4-carbon-low']))
        self.assertFalse(shown['claude']['connected'])

    def antigravity(self, *names):
        """The first usage run on a machine where Antigravity lists exactly these models."""
        with open(mr.AGY_MODELS, 'w') as f:
            json.dump({'t': NOW, 'models': [{'id': n} for n in names]}, f)
        with mock.patch.object(mr.time, 'time', return_value=NOW):
            self.usage_job()

    def offered(self, vendor):
        """Exact names on the Models page, by its own rule: a name that exists only with an effort tail is shown with the tail."""
        v = next(v for v in rules_matrix.read(self.state)['vendors'] if v['id'] == vendor)
        hidden = {x['id'].removesuffix(f"-{x['effort']}") for x in v['versions'] if x['effort']}
        return {m for m in [*v['roles'].values(), *v['unranked']] if m not in hidden} | {x['id'] for x in v['versions']}

    def test_a_start_value_that_the_tool_does_not_list_is_not_offered(self):
        self.antigravity('gemini-4-neon')
        for step in ('without the public list', 'with it'):
            with self.subTest(step):
                self.assertEqual(self.offered('gemini'), {'gemini-4-neon'})
                for name in ('gemini-4-carbon-medium', 'gemini-4-carbon'):
                    self.assertIn('Unknown model', self.matrix('set', 'dev', 'gemini', f'model:{name}')[1])
            mc.refresh(now=NOW)
        self.assertNotIn('carbon', str(mc.resolve()['vendors']['gemini']))

    def test_names_that_exist_only_with_an_effort_are_offered_and_taken_with_it(self):
        names = {'gemini-4-carbon-high', 'gemini-4-carbon-low'}
        self.antigravity(*names)
        for step in ('without the public list', 'with it'):
            with self.subTest(step):
                self.assertEqual(self.offered('gemini'), names)
                self.assertIn('with an effort tail', self.matrix('set', 'dev', 'gemini', 'model:gemini-4-carbon')[1])
                self.assertEqual(self.matrix('set', 'dev', 'gemini', 'model:gemini-4-carbon-low')[0], 0)
            mc.refresh(now=NOW)

    def test_a_role_that_waits_leaves_the_earlier_choice_in_use(self):
        self.usage_job()
        roster = mr.load()
        roster['agents']['codex'] = {'models': {'gpt-6-sol': {'status': 'listed'}}}
        mr.wjson(mr.ROSTER, roster)
        self.matrix('set', 'dev', 'claude', 'none')
        self.assertEqual(self.matrix('set', 'dev', 'codex', 'model:gpt-6-sol')[0], 0)
        self.assertEqual(self.builder(), ('codex', 'gpt-6-sol'))
        for role in ('strong', 'strongest'):                                             # the second one replaces a role that waits too
            self.assertIn('saved, but not used yet', self.matrix('set', 'dev', 'claude', role)[1])
            self.assertEqual(self.builder(), ('codex', 'gpt-6-sol'))
        shown = rules_matrix.read(self.state)['cells']['dev']['claude']
        self.assertEqual((shown['value'], shown['layer'], bool(shown['reason'])), ('strongest', 'mine', True))
        self.matrix('set', 'dev', 'codex', 'strongest')
        self.assertEqual(self.builder(), ('codex', 'gpt-6-sol'))
        mc.refresh(now=NOW)
        self.assertEqual(self.builder(), ('claude', 'fable'))

    def test_two_usage_runs_at_once_ask_once(self):
        mc.refresh(now=NOW)
        os.utime(self.cat, (NOW, NOW))
        both, tries, real = threading.Barrier(2), [], os.path.getmtime

        def getmtime(path):                             # without the lock both runs read the old time here
            t = real(path)
            try:
                both.wait(0.3)
            except threading.BrokenBarrierError:
                pass
            return t

        def offline(url):
            tries.append(url)
            raise OSError('no route')
        with mock.patch.object(mc.os.path, 'getmtime', getmtime), mock.patch.object(mc, '_fetch', offline):
            runs = [threading.Thread(target=mc.keep_fresh, args=(NOW + 90000,)) for _ in range(2)]
            for t in runs:
                t.start()
            for t in runs:
                t.join()
        self.assertEqual(len(tries), 1)

    def test_the_reading_of_setup_leaves_the_request_to_setup(self):
        self.enterContext(mock.patch('time.time', return_value=NOW))
        mc.refresh(now=1)
        self.fetched.clear()
        with mock.patch.object(setup_cli.subprocess, 'run', side_effect=OSError) as run:
            setup_cli.read_roster()
        os.utime(self.cat, (1, 1))
        with mock.patch.dict(os.environ, run.call_args.kwargs['env']):
            self.usage_job()
        self.assertEqual(self.fetched, [])
        self.usage_job()
        self.assertEqual(len(self.fetched), 1)

    def test_setup_says_each_step_at_once_also_through_a_pipe(self):
        code = "import os, setup_cli; setup_cli.main(['--yes'], {'installed': lambda b: False}) or 1; os._exit(0)"     # no flush at exit
        r = subprocess.run([sys.executable, '-c', code], cwd=f'{_util.CORE}/orchestration', capture_output=True, text=True, timeout=60)
        self.assertIn('Step 1/5', r.stdout, r.stderr)

    def test_the_advice_to_run_setup_is_given_only_while_the_list_is_missing(self):
        self.usage_job()
        self.assertIn('run `avalon setup` once', self.matrix('set', 'dev', 'codex', 'strongest')[1])
        mc.refresh(now=NOW)
        with mock.patch.object(mm, 'cell', return_value={'value': 'strongest', 'resolved_model': None, 'reason': 'codex has no model for role strongest'}):
            text = self.matrix('set', 'dev', 'codex', 'strongest')[1]
        self.assertEqual(('has no model for role' in text, 'avalon setup' in text), (True, False))

    def test_setup_goes_on_when_the_list_cannot_be_saved(self):
        with mock.patch.object(mc.jsonio, 'wjson', side_effect=OSError(28, 'No space left on device')):
            self.assertIn('No space left', setup_cli.PROBES['read_models']())

    def test_a_list_once_fetched_is_kept_fresh(self):
        mc.refresh(now=NOW)
        os.utime(self.cat, (NOW, NOW))
        self.fetched.clear()
        self.assertFalse(mc.keep_fresh(NOW + 3600))
        with mock.patch.object(mc, '_fetch', side_effect=OSError('no route')):            # offline: once an hour, the old list stays
            self.assertFalse(mc.keep_fresh(NOW + 90000))
        self.assertFalse(mc.keep_fresh(NOW + 90000 + 600))
        self.assertEqual((self.fetched, json.load(open(self.cat))['fetched_at']), ([], NOW))
        self.assertTrue(mc.keep_fresh(NOW + 90000 + 3700))
        self.assertEqual(len(self.fetched), 1)

    def test_trouble_with_the_lists_does_not_touch_the_reading(self):
        with mock.patch.object(mr, 'tick', side_effect=OSError('disk full')), mock.patch.object(paths, 'EDITION', 'public'), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.d.cmd_who(mock.Mock(due=True, refresh=False, refresh_only=None, json=True))
        self.assertEqual((json.loads(out.getvalue())['checked_at'], json.load(open(f'{self.state}/roster.json'))['checked_at']), (NOW, NOW))
        self.assertIn('disk full', err.getvalue())

    def test_this_host_keeps_its_own_timers(self):
        self.usage_job('private')
        self.assertFalse(os.path.exists(mr.ROSTER))

    def test_changes_are_signed_by_who_made_them(self):
        with mock.patch.object(mm, '_save') as save:
            self.matrix('set', 'dev', 'claude', 'none')
            self.matrix('clear', 'dev', 'claude')
            self.matrix('reset')
        self.assertEqual({c.args[2] for c in save.call_args_list}, {'sam via cli'})


if __name__ == '__main__':
    unittest.main()

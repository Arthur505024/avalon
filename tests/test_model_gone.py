"""The case of 12-28: the catalogue still names a model, the tool (a fake agy, called by the real dispatch) no longer has it. No network."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, sys
from unittest import mock

import decide, doctor, model_catalogue as mc, model_matrix as mm, model_roster as mr, quest_runner as qr
import test_model_catalogue as tmc
from test_quest_runner import Base, NOW, task
from test_vendors import fake_auth, write_exec

OLD, NEW = 'gemini-4-carbon', 'gemini-4-neon'
AGY = f'''#!{sys.executable}
import sys
if sys.argv[1:2] == ['models']: print('{NEW}-high\\tNeon\\ngemini-4-hydrogen-high\\tHydrogen')
else: sys.exit('error: {OLD} is not recognized as a known model')
'''
CODEX = f'''#!{sys.executable}
import json, sys
if sys.argv[1:2] in (['app-server'], ['sandbox']): sys.exit(0)
print(json.dumps({{'type': 'turn.failed', 'error': {{'message': 'The model gpt-old does not exist or you do not have access to it.'}}}}))
sys.exit(1)
'''


class ModelGone(Base):
    def setUp(self):
        super().setUp()
        self.state, home = mr.STATE, os.path.expanduser('~')
        mc.refresh(fetch=lambda u: json.dumps(tmc.SAMPLE).encode(), path=mc.CATALOGUE)
        names = [f'{n}-high' for n in (OLD, NEW, 'gemini-4-hydrogen')]
        qr.wjson(mr.ROSTER, {'agents': {'gemini': {'tiers': [], 'offered': names, 'models': {n: {'status': 'listed'} for n in names}}}})
        qr.wjson(f'{self.state}/readiness.json', {'agents': {'gemini': {'state': 'ready'}}})
        os.makedirs(f'{home}/stub', exist_ok=True)
        write_exec(f'{home}/stub/agy', AGY)
        self.mine = mm._state_path('mine')
        self.addCleanup(lambda: (self.mine.unlink(missing_ok=True), shutil.rmtree(self.state, True)))
        self.mine.write_text(json.dumps({'grades': {'dev': {'gemini': {'model': OLD}}, 'heavy': {'gemini': {'role': 'strongest'}}}}))
        self.env = _util.safe_env(home, PATH=f'{home}/stub:/usr/bin:/bin', USER='avalon-test', AVALON_DISPATCH_DEPTH='0', AVALON_TESTS_RUNNING='1', AVALON_CORE=_util.CORE)

    def call(self):
        r = subprocess.run([sys.executable, qr.DISPATCH, 'ask', 'gemini', '--from', 'scheduler', '--model', OLD, '--dir', os.path.expanduser('~'), '--', 'x'],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertIn('not recognized as a known model', r.stdout, r.stderr)
        return r.returncode, r.stdout

    def test_replay_review(self):
        self.cfg['review_vendors'] = ['gemini']
        self.built()
        self.finish('t1', 0, 'OK')
        self.step(quota={'gemini': True})
        self.assertEqual(qr.load('t1')['review_actor'], f'gemini {OLD}')
        self.finish('t1', *self.call())
        a, st = self.step(quota={'gemini': True}), qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], st['review_actor']), ('advance', 'review', 1, f'gemini {NEW}'))
        self.assertEqual((st.get('review_failed_by'), qr.review_cooldown.load()), (None, {}))      # not a reviewer without a verdict
        self.call()                                             # the same failure again is no news
        rows = map(json.loads, open(f'{self.state}/scheduler-actions.jsonl'))
        self.assertEqual([r['reason'] for r in rows], [f'gemini no longer offers {OLD}; role strongest goes to {NEW}'])
        cells = {g: mm.cell(g, 'gemini') for g in ('dev', 'heavy')}
        self.assertEqual({c['resolved_model'] for c in cells.values()}, {f'{NEW}-high'})      # as the tool lists it
        self.assertIn(f'no longer offers {OLD}', cells['dev']['reason'])      # the models page shows the reason of a square
        self.assertEqual(mm._choice({'model': OLD})[0], {'model': NEW})       # also as a limit for reviews
        self.assertIn(OLD, doctor.probe_gone_models()[0])
        self.assertEqual(doctor.check_ai_tools(dict(doctor.PROBES, ai_tools=lambda: (['gemini'], '', '')))[0], 'warn')

    def test_build_runs_again_in_the_same_round(self):
        with mock.patch.object(qr, '_crew', return_value=('gemini', OLD)):
            qr.start(task(), self.cfg, NOW)
        self.finish('t1', *self.call())
        _, st = self.step(), qr.load('t1')
        self.assertEqual((st['step'], st['round'], st['built_by']), ('build', 1, ['gemini', NEW]))

    def test_old_marks_and_no_catalogue(self):
        """Retired by an older version (no refused, no offered), refused, or not offered: never picked, with and without the catalogue."""
        live, base = {'status': 'listed'}, lambda n: mc.split_effort(n)[0]
        self.cfg['ladder'] = {'vendors': ['gemini'], 'models': {'gemini': [NEW, OLD]}}
        self.cfg['crew_default'] = {'dev': ['gemini', OLD]}
        old = lambda why: {'models': {f'{OLD}-high': {'status': 'retired', 'retired_reason': why}, f'{NEW}-high': live}}
        cases = [old('calls failed with "model not found" 2 times in 7 days'), old('no longer in the gemini model list (2 checks in a row)'),
                 {'models': {f'{OLD}-high': live, OLD: dict(live, refused=1), f'{NEW}-high': live}},
                 {'models': {f'{OLD}-high': live, f'{NEW}-high': live}, 'offered': [f'{NEW}-high']}]
        for catalogue in (True, False):
            catalogue or os.unlink(mc.CATALOGUE)
            for x in cases:
                with self.subTest(catalogue=catalogue, roster=x):
                    qr.wjson(mr.ROSTER, {'agents': {'gemini': {'tiers': [], **x}}})
                    self.assertEqual(base(mm.cell('dev', 'gemini')['resolved_model']), NEW)
                    self.assertEqual(base(mm._choice({'model': OLD})[0]['model']), NEW)
                    self.assertEqual(base(qr._crew(task(grade='dev'), self.cfg)[1]), NEW)
                    self.assertEqual(base(qr._same_vendor_model('gemini', OLD, self.cfg)[1]), NEW)
                    self.assertEqual(base(decide._choose_model({'models': {'gemini': {'default': OLD}}}, 'gemini', 'write')[0]), NEW)

    def test_cannot_tell_keeps_the_name(self):
        mr.tick(NOW, discover=False, refused=('gemini', OLD))
        self.assertEqual(mm.usable('gemini', OLD), ('gemini', NEW))
        with mock.patch('builtins.open', side_effect=AssertionError('file read')):
            self.assertEqual(mm.usable('gemini', OLD), ('gemini', OLD))

    def test_a_veto_or_a_listed_name_is_not_gone(self):
        x = {'models': {OLD: {'status': 'retired', 'retired_reason': 'vetoed in policy.json'}}}
        self.assertFalse(mc.gone(x, OLD))                       # a rule of the owner, not of the vendor
        x = {'models': {OLD: {'status': 'retired', 'retired_reason': 'no longer in the gemini model list'}}, 'offered': [f'{OLD}-high']}
        self.assertFalse(mc.gone(x, OLD))                       # it came back

    def test_refusal_without_a_list_ends_after_a_day(self):
        qr.wjson(mr.ROSTER, {'agents': {'claude': {'tiers': [], 'models': {n: {'status': 'listed'} for n in ('opus', 'sonnet')}}}})
        top = lambda: mc.resolve()['vendors']['claude']['roles']['strongest']
        with mock.patch.object(mr, 'discover_claude', return_value=[]):
            for t, want in ((NOW, 'sonnet'), (NOW + 90000, 'opus')):
                mr.tick(t, refresh=False, refused=('claude', 'opus') if t == NOW else None)
                self.assertEqual(top(), want)

    def test_a_list_read_by_an_older_version(self):
        """The old version read the list without the name once and kept no offered: the next tick adds it, and the role goes on."""
        names = [f'{NEW}-high', 'gemini-4-hydrogen-high']
        qr.wjson(mr.AGY_MODELS, {'t': NOW - 60, 'models': [{'id': n} for n in names]})
        qr.wjson(mr.ROSTER, {'agents': {'gemini': {'tiers': [], 'models': {f'{OLD}-high': {'status': 'listed', 'missing': 1, 'missing_ts': NOW - 50}, **{n: {'status': 'listed'} for n in names}}}},
                             'discovery': {'antigravity': {'ts': NOW - 50, 'list_ts': NOW - 60}}})
        with mock.patch.object(mr, 'discover_claude', return_value=[]):
            mr.tick(NOW, refresh=False)
        x = mr.load()['agents']['gemini']
        self.assertEqual((x['offered'], x['models'][f'{OLD}-high']['missing']), (names, 1))      # the same list does not count twice
        self.assertEqual(mm.usable('gemini', OLD)[1], NEW)

    def test_the_class_of_the_vendor_counts_too(self):
        d = _util.load('dispatch_gone', qr.DISPATCH)
        p, text = d.providers()['grok'], 'model grok-0 not found'
        cls = d.vendors.classify(text, p['errors'])
        with mock.patch.object(d, 'models_for') as again:
            d.note_model_gone('grok', p, 'grok-0', text, cls)
        self.assertIn(mock.call('grok', p, refresh=True), again.mock_calls)
        self.assertTrue(mr.is_gone('grok', 'grok-0'))

    def test_fix_round_after_a_sync_takes_the_next_model(self):
        with mock.patch.object(qr, '_crew', return_value=('gemini', NEW)):
            qr.start(task(), self.cfg, NOW)
        mr.tick(NOW, discover=False, refused=('gemini', OLD))
        self.set_state(refresh_fix=1, refresh_fix_crew=['gemini', f'{OLD}-high'], pid=None)
        with mock.patch.object(qr, 'launch') as run:
            qr._launch_build(qr.load('t1'), task(), self.cfg, NOW)
        cmd = run.call_args[0][1]
        self.assertEqual(cmd[cmd.index('--model') + 1], NEW)

    def test_same_vendor_review_without_catalogue_reads_the_own_list(self):
        os.unlink(mc.CATALOGUE)
        qr.wjson(mr.ROSTER, {'agents': {'gemini': {'tiers': [], 'offered': [f'{NEW}-high'], 'models': {f'{n}-high': {'status': 'listed'} for n in (OLD, NEW)}}}})
        for ladder in ({}, {'gemini': [OLD]}):
            with self.subTest(ladder=ladder):
                cfg = dict(self.cfg, review_vendors=['gemini'], ladder={'vendors': ['gemini'], 'models': ladder})
                st = {'id': 't1', 'built_by': ['gemini', OLD], 'history': []}
                self.assertEqual(qr._reviewer(st, {'gemini': True}, task(), cfg, NOW), ['gemini', '--model', f'{NEW}-high'])

    def test_default_model_of_codex_is_gone(self):
        """No catalogue and no --model: the name in the settings of Codex is the one that failed."""
        os.unlink(mc.CATALOGUE)
        home = os.path.expanduser('~')
        fake_auth(home, 'codex')
        qr.wjson(f'{self.state}/readiness.json', {'agents': {'codex': {'state': 'ready'}}})
        self.addCleanup(shutil.rmtree, f'{home}/.codex', True)
        with open(f'{home}/.codex/config.toml', 'w') as f:
            f.write('model = "gpt-old"\n')
        qr.wjson(mr.ROSTER, {'agents': {'codex': {'tiers': [], 'models': {n: {'status': 'listed'} for n in ('gpt-old', 'gpt-new')}}}})
        self.cfg.update(review_vendors=['codex'], ladder={'vendors': ['codex'], 'models': {}})
        with mock.patch.object(qr, '_crew', return_value=('claude', 'sonnet')):
            self.built()
        self.finish('t1', 0, 'OK')
        self.step(quota={'codex': True})
        self.assertEqual(qr.load('t1')['review_actor'], 'codex')
        write_exec(f'{home}/stub/codex', CODEX)
        r = subprocess.run([sys.executable, qr.DISPATCH, 'ask', 'codex', '--from', 'scheduler', '--dir', home, '--', 'x'], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertTrue(mr.is_gone('codex', 'gpt-old'), r.stdout + r.stderr)
        self.finish('t1', r.returncode, r.stdout)
        a, st = self.step(quota={'codex': True}), qr.load('t1')
        self.assertEqual((a['action'], st['round'], st['review_actor']), ('advance', 1, 'codex gpt-new'))
        self.assertEqual((st.get('review_failed_by'), qr.review_cooldown.load()), (None, {}))

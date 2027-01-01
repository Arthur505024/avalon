"""One connected tool is enough, whichever it is: the shipped settings name claude, the machine only has gemini, codex or grok.
Same fakes as test_single_vendor_e2e.py (the dispatch CLI, Git, pressure), but with the frozen scheduler.json (every vendor on the ladder,
as shipped), the shipped model matrix and a roster shaped like `dispatch who` writes it. With every tool connected, nothing may change (this host)."""
import _util  # first: replaces HOME
import itertools, json, os, shutil, tempfile, unittest
from unittest import mock

import decide
import model_catalogue
import model_matrix
import paths
import quest_runner as qr
import scheduler
import test_characterization as recorded
import test_single_vendor_e2e as e2e
from rules import dualrun, evaluate, start

NOW = 1_800_000_000                                       # 16:00 in Taipei
LISTS = {'claude': ['sonnet', 'opus', 'haiku'], 'codex': ['gpt-top', 'gpt-next', 'gpt-small'], 'grok': ['grok-big', 'grok-fast'],
         'gemini': ['gemini-4-carbon-low', 'gemini-4-carbon-medium', 'gemini-4-carbon-high', 'claude-opus-5-5-high'],
         'agclaude': ['claude-opus-5-5-high', 'claude-sonnet-5-5-high']}
ROLES = {'claude': ['fable', 'opus', 'sonnet', 'haiku'], 'codex': ['gpt-top', 'gpt-next'], 'gemini': ['g-top', 'g-next', 'g-small'],
         'grok': ['grok-big', 'grok-fast'], 'agclaude': ['ag-top', 'ag-next']}
CATALOGUE = {'vendors': {v: {'roles': dict(zip(model_catalogue.ROLES, m))} for v, m in ROLES.items()}, 'note': None}
EMPTY = {'vendors': {}, 'note': 'no catalogue yet'}        # what a new install has
CFG = _util.fixture_config(load=True)
CFG['ladder']['vendors'] = ['claude', 'codex', 'agclaude', 'gemini', 'grok']


OLD_CFG = _util.fixture_config(load=True)                  # settings from before the ladder listed every vendor
RESOLVE = model_catalogue.resolve                         # the tests replace it
GROK = ['grok-4.7', 'grok-4.7-build-fast', 'grok-4.6']     # its real list; models.dev has no grok-4.7-build-fast


def config(cfg=CFG):
    """What load_config() returns when cfg is the settings file."""
    return model_matrix.ready_defaults(json.loads(json.dumps(cfg)))


def grok_catalogue():
    """The real resolve() on Grok's real list: only grok-4.7 gets a role."""
    price = {'grok-4.7': '2', 'grok-4.6': '1'}             # release order only
    files = {'c': {'providers': {'xai': {m: {'id': m, 'release_date': d, 'cost': {'output': 6}} for m, d in price.items()}}},
             'r': {'agents': {'grok': {'models': {m: {'status': 'listed'} for m in GROK}}}}}
    with tempfile.TemporaryDirectory() as d:
        for name, data in files.items():
            with open(os.path.join(d, name), 'w') as f:
                json.dump(data, f)
        return RESOLVE(os.path.join(d, 'c'), os.path.join(d, 'r'), vetoed={}, pinned={})


def row(name, now, signed_in=True, installed=True, ready=None, verify=None):
    up = bool(installed and signed_in)
    windows = [{'name': n, 'used_pct': 10, 'resets_at': now + h * 3600, 'checked_at': now - 30} for n, h in (('5h', 3), ('week', 72))]
    return {'agent': name, 'label': f'{name} tool', 'modes': ['read', 'work'], 'installed': installed, 'verify': verify,
            'logged_in': signed_in if installed else None, 'ready': up if ready is None else ready,
            'models': [{'id': m} for m in LISTS[name]] if up else [],
            'quota': {'visible': True, 'checked_at': now - 30, 'windows': windows} if up else None}


def roster(ready, now=NOW, **changed):
    rows = [dict(row(v, now, installed=v in ready), **changed.get(v, {})) for v in LISTS]
    local = {'agent': 'local', 'label': 'Local', 'modes': ['read'], 'installed': False, 'logged_in': None, 'ready': False, 'quota': None}
    return {'checked_at': now - 30, 'agents': rows + [local]}


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch('time.time', side_effect=lambda: getattr(self, 'now', NOW)))
        shutil.rmtree(paths.STATE, ignore_errors=True)
        os.makedirs(paths.STATE)
        self.addCleanup(shutil.rmtree, paths.STATE, True)
        self.catalogue(EMPTY)
        self.enterContext(mock.patch.dict(qr.GATED, clear=True))
        scheduler.FALLBACK.clear()

    def catalogue(self, value):
        self.enterContext(mock.patch.object(model_catalogue, 'resolve', return_value=value))

    def save(self, data):
        with open(os.path.join(paths.STATE, 'roster.json'), 'w') as f:
            json.dump(data, f)

    def crew(self, grade, cfg=CFG):
        return qr._crew({'id': 'q1', 'grade': grade}, config(cfg), {'grade': grade, 'history': [], 'step': 'build', 'round': 1})


class OneTool(Base):
    fake_cli, fake_run, actions = e2e.SingleVendor.fake_cli, e2e.SingleVendor.fake_run, e2e.SingleVendor.actions

    def setUp(self):
        super().setUp()
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.backlog, self.now, self.launches, self.dual = os.path.join(d, 'tasks.json'), NOW, [], []
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [e2e.TASK]}, f)
        self.settings = os.path.join(d, 'scheduler.json')
        self.configure(CFG)
        for p in (mock.patch.object(scheduler, 'HERE', d), mock.patch.object(qr, 'Popen', side_effect=self.fake_cli), mock.patch.object(qr, 'run', side_effect=self.fake_run),
                  mock.patch.object(qr.test_sandbox, 'launch_line', _util.plain_launch_line),        # the work copy is made up
                  mock.patch.object(qr, '_alive', return_value=False), mock.patch.object(qr, '_kill'),
                  mock.patch.object(qr, 'BACKLOG', self.backlog), mock.patch.object(scheduler, 'BACKLOG', self.backlog),
                  mock.patch.object(scheduler, 'unmerged_count', return_value=0), mock.patch.object(scheduler, 'git_files', return_value=[]),
                  mock.patch.object(scheduler, 'psi', return_value=0.0), mock.patch.object(scheduler, 'dispatch_running', return_value=[]),
                  mock.patch.object(dualrun, 'append', side_effect=self.dual.append)):
            self.enterContext(p)

    def configure(self, cfg):
        with open(self.settings, 'w') as f:                # tick() reads it with the real load_config()
            json.dump(cfg, f)

    def drive(self, ready, ticks=15, **changed):
        acts = []
        for _ in range(ticks):
            self.now += 60
            self.save(roster(ready, self.now, **changed))
            acts += scheduler.tick(self.now)
            if any(a.get('action') == 'close' for a in acts):
                break
        return acts

    def closes(self, ready, build, review, **changed):
        acts = self.drive(ready, **changed)
        self.assertIn(('close', 'done'), [(a.get('action'), a.get('step')) for a in acts], acts)
        jobs = [next(s for s in self.launches if f'--kind {kind}' in s) for kind in ('write', 'review')]
        self.assertIn(f'ask {ready[0]} ', jobs[0])
        self.assertIn(f'--model {build} ', jobs[0])
        self.assertIn(f'ask {ready[0]} --model {review} ', jobs[1])
        self.assertEqual(self.dual, [], 'the rule engine disagrees')
        summary = scheduler.load_tasks()['q1']['last_run']['summary']
        self.assertTrue(summary.startswith('same-vendor review; '))
        return summary

    def test_only_gemini(self):
        self.closes(['gemini'], 'gemini-4-carbon-low', 'gemini-4-carbon-medium')

    def test_gemini_with_its_shared_sign_in(self):
        self.closes(['gemini', 'agclaude'], 'gemini-4-carbon-low', 'gemini-4-carbon-medium')

    def test_only_codex(self):
        self.closes(['codex'], 'gpt-next', 'gpt-top')

    def test_only_grok(self):
        self.closes(['grok'], 'grok-fast', 'grok-big')

    def test_only_grok_with_its_real_list(self):
        self.catalogue(real := grok_catalogue())
        self.assertEqual((real['vendors']['grok']['roles'], real['vendors']['grok']['unranked']), ({'strongest': 'grok-4.7'}, ['grok-4.7-build-fast']))
        self.enterContext(mock.patch.dict(LISTS, grok=GROK))
        self.closes(['grok'], 'grok-4.7-build-fast', 'grok-4.7')

    def test_only_one_model_uses_a_fresh_session_of_that_model(self):
        self.catalogue({'vendors': {'grok': {'roles': {'strongest': 'grok-big'}}}, 'note': None})
        self.enterContext(mock.patch.dict(LISTS, grok=['grok-big']))
        self.assertIn('fresh session with the same model', self.closes(['grok'], 'grok-big', 'grok-big'))

    def test_temporarily_unavailable_second_vendor_keeps_the_existing_summary(self):
        self.catalogue({'vendors': {'claude': {'roles': {'strongest': 'sonnet'}}}, 'note': None})
        summary = self.closes(['claude', 'codex'], 'sonnet', 'sonnet', codex={'ready': False})
        self.assertNotIn('fresh session with the same model', summary)

    def test_only_grok_with_an_old_ladder(self):
        self.assertEqual(OLD_CFG['ladder']['vendors'], ['claude', 'codex'])
        self.configure(OLD_CFG)
        self.closes(['grok'], 'grok-fast', 'grok-big')

    def test_only_gemini_with_an_old_ladder(self):
        self.configure(OLD_CFG)
        self.closes(['gemini', 'agclaude'], 'gemini-4-carbon-low', 'gemini-4-carbon-medium')

    def test_none_connected_names_what_to_connect(self):
        self.drive([], ticks=1, gemini={'installed': True, 'logged_in': False})
        self.assertEqual(self.launches, [])
        with open(os.path.join(paths.STATE, 'shadow_decisions.jsonl')) as f:
            seen = f.read()
        self.assertIn('no AI tool is connected', seen)
        for part in ('claude tool: not installed', 'gemini tool: not signed in', 'codex tool: not installed', 'grok tool: not installed'):
            self.assertIn(part, seen)
        self.assertNotIn('agclaude', seen)
        self.assertEqual(self.dual, [])

    def test_quota_gate_names_what_to_connect_too(self):    # a ready local model lets the card reach the quota gate
        data, cfg = roster([]), config()
        self.save(data)
        why = scheduler.quota_gate(e2e.TASK, cfg, NOW, roster=data)
        self.assertIn('no AI tool is connected', why)
        rule = [r for r in start.start_rules() if r.id == 'quota_gate']
        self.assertEqual(evaluate(rule, {'now': NOW, 'roster': data}, e2e.TASK, cfg)['detail'], why)


    def signed_out_with_local(self):                       # claude is signed out, its last quota reading is still fresh
        data = roster([], self.now)
        next(a for a in data['agents'] if a['agent'] == 'claude').update(installed=True, logged_in=False, ready=False, quota=row('claude', self.now)['quota'])
        data['agents'][-1].update(installed=True, ready=True)
        return data

    def test_local_model_and_a_leftover_quota_reading_start_nothing(self):
        self.now += 60
        data = self.signed_out_with_local()
        self.save(data)
        for t in (e2e.TASK, dict(e2e.TASK, contract=dict(e2e.TASK['contract'], crew=['claude'], crew_by={'by': 'arthur'}))):
            why = scheduler.quota_gate(t, config(), self.now, roster=data)
            self.assertIn('claude tool: not signed in', why)
            rule = [r for r in start.start_rules() if r.id == 'quota_gate']
            self.assertEqual(evaluate(rule, {'now': self.now, 'roster': data}, t, config())['detail'], why)
        scheduler.tick(self.now)
        self.assertEqual(self.launches, [])
        snap = scheduler.build_snapshot(self.now)
        self.assertTrue(snap['quota_ok']['local'])
        reasons = dict(scheduler.queue_reasons(snap, config(), {e2e.TASK['id']: e2e.TASK}))
        self.assertIn('no AI tool is connected', reasons[e2e.TASK['id']])
        self.assertIn('claude tool: not signed in', reasons[e2e.TASK['id']])
        self.assertEqual(self.dual, [], 'the rule engine disagrees')

    def test_a_signed_out_tool_never_passes_the_gate_on_an_old_reading(self):
        data = roster(['claude', 'grok'], self.now, claude={'logged_in': False, 'ready': False})
        self.save(data)
        self.assertEqual(scheduler.quota_gate(e2e.TASK, config(), self.now, roster=data, vendor='claude'), 'quota gate: claude is not signed in')
        self.assertIsNone(scheduler.quota_gate(e2e.TASK, config(), self.now, roster=data))


class Defaults(Base):
    def test_every_grade_moves_to_the_connected_tool(self):
        for ready, want in ((['gemini'], ['gemini-4-carbon-low', 'gemini-4-carbon-medium', 'gemini-4-carbon-medium']),
                            (['codex'], ['gpt-next'] * 3), (['grok'], ['grok-fast'] * 3)):
            self.save(roster(ready))
            self.assertEqual([self.crew(g) for g in ('simple', 'dev', 'heavy')], [(ready[0], m) for m in want])

    def test_roles_come_from_the_catalogue_when_there_is_one(self):
        self.catalogue(CATALOGUE)
        self.save(roster(['gemini', 'agclaude']))
        self.assertEqual([self.crew(g) for g in ('simple', 'dev')], [('gemini', 'g-small'), ('gemini', 'g-next')])

    def test_the_ladder_goes_first_and_gains_only_the_tool_picked(self):
        self.save(roster(['codex', 'grok']))
        self.assertEqual(self.crew('simple', OLD_CFG)[0], 'codex')
        self.assertEqual(config(OLD_CFG)['ladder']['vendors'], ['claude', 'codex'])
        self.save(roster(['grok']))
        self.assertEqual(config(OLD_CFG)['ladder']['vendors'], ['claude', 'codex', 'grok'])
        bare = {k: v for k, v in OLD_CFG.items() if k != 'ladder'}
        self.assertEqual(config(bare)['ladder']['vendors'], ['claude', 'codex', 'grok'])

    def test_only_a_light_version_of_the_ranked_model_counts_as_weaker(self):
        for unranked, want in ((['grok-4.7-build-fast'], ['grok-4.7', 'grok-4.7-build-fast']), (['grok-4.7-heavy', 'other-fast', 'grok-4.75-fast'], ['grok-4.7'])):
            known = {'vendors': {'grok': {'roles': {'strongest': 'grok-4.7'}, 'unranked': unranked}}}
            self.assertEqual(model_matrix._strength('grok', {}, known), want)

    def test_not_signed_in_counts_as_not_connected(self):
        self.save(roster(['claude', 'grok'], claude={'logged_in': False, 'ready': False}))
        self.assertEqual(self.crew('simple'), ('grok', 'grok-fast'))

    def test_default_fallback_does_not_change_an_explicit_crew(self):
        self.save(roster(['grok']))
        task = {'grade': 'simple', 'contract': {'crew': ['claude'], 'crew_by': {'by': 'fixture'}}}
        self.assertEqual(qr._crew(task, config()), qr._crew(task, CFG))

    def test_owner_cells_win(self):
        layers = model_matrix.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(model_matrix, 'STATE', layers))
        with open(layers / 'model-matrix.mine.json', 'w') as f:
            json.dump({'grades': {'simple': {'gemini': None, 'grok': {'model': 'grok-big'}}}}, f)
        self.save(roster(['gemini', 'grok']))
        self.assertEqual(self.crew('simple'), ('grok', 'grok-big'))

    def test_a_connected_tool_out_of_quota_waits_and_is_not_replaced(self):
        self.save(roster(['claude', 'grok'], claude={'ready': False}))
        self.assertEqual(self.crew('simple'), ('claude', 'sonnet'))
        self.save(roster(['codex'], codex={'ready': False, 'verify': 'ready'}))
        self.assertEqual(self.crew('simple')[0], 'codex')
        self.assertIsNone(model_matrix.connect_first())

    def test_picks_with_every_tool_connected_are_unchanged(self):
        """Compare recorded cards and all grades with the fallback disabled and with every tool connected."""
        self.catalogue(CATALOGUE)
        cards = [{'id': f'{g}{i}', 'grade': g, 'contract': c} for g in ('simple', 'dev', 'heavy') for i, c in enumerate(
            ({}, {'crew': ['codex', 'gpt-top'], 'crew_by': {'by': 'arthur'}}, {'crew': ['grok']}))]
        for card in recorded._read('backlog.json')['tasks']:
            if pinned := card.pop('contract_crew', None):
                card['contract'] = {'crew': pinned, 'crew_by': {'by': 'fixture'}}
            cards.append(card)

        def picks():
            cfg, out = config(), []
            for t in cards:
                st = {'grade': t['grade'], 'history': [], 'step': 'build', 'round': 1}
                crew = qr._crew(t, cfg, st)
                review, rung = qr.review_chain(*crew, {v: True for v in LISTS}, cfg), qr.next_rung(st, t, cfg)
                out.append((crew, review, rung, [h['detail'] for h in st['history']]))     # without the time
            return cfg, model_matrix.matrix(), out
        for listed in (CFG, OLD_CFG):
            self.assertEqual(config(listed), listed)
        old = picks()
        self.assertEqual(old[0], CFG)
        with mock.patch.object(qr, '_roster', return_value={}), mock.patch.object(decide, 'model_window', return_value=None):
            for n in range(len(LISTS) + 1):
                for paused in itertools.combinations(LISTS, n):
                    self.save(roster(list(LISTS), **{v: {'ready': False} for v in paused}))
                    self.assertEqual(picks(), old, paused)
                    self.assertIsNone(model_matrix.connect_first())


if __name__ == '__main__':
    unittest.main()

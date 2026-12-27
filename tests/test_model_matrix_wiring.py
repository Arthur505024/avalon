"""The model matrix in the choices of quest_runner._crew / decide, and `dispatch ask --effort`: fake matrix, fake catalogue, no dispatch."""
import _util  # noqa: F401  replaces HOME first
import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

import decide
import model_matrix as mm
import quest_runner as qr

dsp = _util.load('avalon_dispatch_effort', f'{_util.CORE}/skills/dispatch/dispatch')
PROVIDERS = json.load(open(f'{_util.CORE}/skills/dispatch/providers.json'))

CFG = _util.fixture_config('scheduler.json', load=True)   # does not read crew_default from the shipped scheduler.json
CATALOGUE = {'vendors': {
    'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'}},
    'codex': {'roles': {'strongest': 'astra', 'strong': 'sol'}},
}, 'note': None}


def task(grade, contract=None):
    return {'id': 't1', 'title': 'x', 'grade': grade, **({'contract': contract} if contract else {})}


class TestMatrixWiring(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mm, 'STATE', self.state))
        self.enterContext(patch.object(mm.model_catalogue, 'resolve', return_value=CATALOGUE))
        self.enterContext(patch.object(qr, 'MATRIX_OFF', str(self.state / 'model-matrix.off')))
        self.enterContext(patch.object(decide, 'MATRIX_OFF', str(self.state / 'model-matrix.off')))
        self.enterContext(patch.dict(qr.GATED, clear=True))     # approvals left by other tests (test_quest_gate, test_blocked_queue) stay out

    def mine(self, grades):
        (self.state / 'model-matrix.mine.json').write_text(json.dumps({'grades': grades}))

    def crew(self, grade, contract=None):
        st = {'grade': grade, 'history': [], 'step': 'build', 'round': 1}
        return qr._crew(task(grade, contract), CFG, st), st

    def test_untouched_matrix_equals_crew_default(self):
        for grade in ('simple', 'dev', 'heavy'):
            got, st = self.crew(grade)
            self.assertEqual(got, tuple(CFG['crew_default'][grade]))
            self.assertEqual(st['history'], [])

    def test_mine_strongest_and_effort(self):
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': 'high'}}})
        got, st = self.crew('dev')
        self.assertEqual(got, ('claude', 'fable'))
        self.assertEqual(st['effort'], 'high')

    def test_vendor_off_moves_to_next_in_ladder(self):
        self.mine({'simple': {'claude': None}})
        self.assertEqual(self.crew('simple')[0], ('codex', 'sol'))

    def test_whole_row_off_falls_back_with_note(self):
        self.mine({'simple': {'claude': None, 'codex': None}})
        got, st = self.crew('simple')
        self.assertEqual(got, tuple(CFG['crew_default']['simple']))
        self.assertEqual([h['event'] for h in st['history']], ['matrix'])
        self.crew('simple')  # the same reason is not recorded twice

    def test_unresolved_role_falls_back_with_note(self):
        self.mine({'simple': {'codex': {'role': 'fast', 'effort': None}, 'claude': None}})
        got, st = self.crew('simple')
        self.assertEqual(got, tuple(CFG['crew_default']['simple']))
        self.assertIn('codex', st['history'][0]['detail'])

    def test_contract_crew_still_wins(self):
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': None}}})
        self.assertEqual(self.crew('dev', {'crew': ['codex', 'gpt'], 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}})[0], ('codex', 'gpt'))
        st = {'grade': 'dev', 'crew': ['codex', None], 'history': []}
        self.assertEqual(qr._crew(task('dev'), CFG, st), ('codex', None))

    def test_off_switch_restores_old_logic(self):
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': None}}})
        (self.state / 'model-matrix.off').touch()
        got, st = self.crew('dev')
        self.assertEqual(got, tuple(CFG['crew_default']['dev']))
        self.assertEqual(st['history'], [])

    def test_broken_shipped_matrix_does_not_raise(self):
        bad = self.state / 'bad.json'
        bad.write_text('{not json')
        with patch.object(mm, 'SHIPPED', bad):
            got, st = self.crew('heavy')
        self.assertEqual(got, tuple(CFG['crew_default']['heavy']))
        self.assertIn('unreadable', st['history'][0]['detail'])

    def test_build_launch_carries_effort(self):
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': 'high'}}})
        st = {'id': 't1', 'grade': 'dev', 'history': [], 'step': 'build', 'round': 1, 'wt': None, 'max_diff': 200}
        with patch.object(qr, 'launch') as launch:
            qr._launch_build(st, task('dev'), CFG)
        cmd = launch.call_args[0][1]
        self.assertEqual(cmd[cmd.index('--effort') + 1], 'high')
        self.assertEqual(cmd[cmd.index('--model') + 1], 'fable')
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': None}}})
        with patch.object(qr, 'launch') as launch:
            qr._launch_build(st, task('dev'), CFG)
        self.assertNotIn('--effort', launch.call_args[0][1])

    def test_decide_choose_model_asks_matrix_with_grade(self):
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': 'high'}}})
        model, _, info = decide.choose_model({}, 'claude', 'write', grade='dev')
        self.assertEqual((model, info['source'], info['effort']), ('fable', 'matrix:mine', 'high'))
        with patch.object(decide, '_choose_model', return_value=('opus', None, {'source': 'model_tiers'})) as old:
            self.assertEqual(decide.choose_model({}, 'claude', 'write')[0], 'opus')            # no grade: the original logic
            self.mine({'dev': {'claude': None}})
            self.assertEqual(decide.choose_model({}, 'claude', 'write', grade='dev')[0], 'opus')  # this cell is not used: the original logic
            self.mine({'dev': {'claude': {'role': 'strongest', 'effort': None}}})
            (self.state / 'model-matrix.off').touch()
            self.assertEqual(decide.choose_model({}, 'claude', 'write', grade='dev')[0], 'opus')  # switched off: the original logic
        self.assertEqual(old.call_count, 3)

    def test_decide_pick_reports_model_source(self):
        self.mine({'dev': {'claude': {'role': 'strongest', 'effort': 'high'}}})
        fake = lambda kind, env, exclude, busy, public, ctx, grade=None: {
            'agent': 'claude', 'model_choice': decide.choose_model({}, 'claude', kind, grade=grade)[2]}
        with patch.object(decide, '_pick', fake):
            out = decide.pick('write', grade='dev', log=False)
        self.assertEqual((out['model_source'], out['effort']), ('matrix:mine', 'high'))


    def test_grade_without_crew_default_uses_matrix(self):
        cfg = {**CFG, 'crew_default': {g: CFG['crew_default'][g] for g in ('simple', 'dev', 'heavy')}}
        cat = {'vendors': {**CATALOGUE['vendors'], 'local': {'roles': {'strongest': 'qwen'}}}, 'note': None}
        with patch.object(mm.model_catalogue, 'resolve', return_value=cat):
            crew = lambda g: qr._crew(task(g), cfg, {'grade': g, 'history': []})
            self.assertEqual(crew('design'), ('claude', 'fable'))
            for g in ('simple', 'dev', 'heavy'):
                self.assertEqual(crew(g), tuple(cfg['crew_default'][g]))
            st = {'grade': 'long', 'history': [], 'step': 'build', 'round': 1}  # local cannot do --mode work: fall back and record why
            self.assertEqual(qr._crew(task('long'), cfg, st), ('claude', 'sonnet'))
            self.assertIn('local', st['history'][0]['detail'])
            with patch.object(qr, '_can_work', return_value=True):
                self.assertEqual(crew('long'), ('local', 'qwen'))

    def test_blocker1_start_gates_the_vendor_it_launches(self):
        """The matrix switches Claude off after the gate: start passes the gate again with codex, which will really run, or does not start."""
        self.mine({'simple': {'claude': None}})
        seen = []
        qr.GATED['t1'] = 'claude'
        with patch('scheduler.quota_gate', side_effect=lambda t, c, n, vendor: seen.append(vendor) or 'quota gate: codex 5h low'), \
                self.assertRaises(qr.QuotaGateHeld):
            qr.start(task('simple'), CFG, 1_800_000_000)
        self.assertEqual((seen, qr.GATED), (['codex'], {}))
        self.assertIsNone(qr.load('t1'))

    def test_r2_blocker1_board_start_rechecks_switched_vendor(self):
        """The gate approves Claude, then the matrix changes to Codex, which lacks quota: nothing starts and the card is not marked as running."""
        import quest_requests as qreq, scheduler
        self.mine({'simple': {'claude': None}})
        def gate(t, cfg, now=None, roster=None, vendor=None):
            if vendor is None:                              # at the time of the gate the matrix still says claude
                qr.GATED[t['id']] = 'claude'
                return None
            return f'quota gate: {vendor} 5h low'
        snap = {'quests': [{'id': 'tb', 'state': 'queued'}], 'now': 1_800_000_000, 'data_at': 1_800_000_000, 'taipei_hm': '12:00', 'running': []}
        busy = set()
        with patch.object(scheduler, 'in_quiet', return_value=False), patch.object(scheduler, '_gate', return_value=None), \
                patch.object(scheduler, 'live_gate', return_value=None), patch.object(scheduler, 'quota_gate', side_effect=gate), \
                patch.object(scheduler, '_running_slots', return_value=([], {}, 0)), self.assertRaises(qr.QuotaGateHeld):
            qreq._Move(snap, CFG, {'tb': dict(task('simple'), id='tb')}, busy, 1_800_000_000, None).start({'quest': 'tb'})
        self.assertEqual((snap['quests'][0]['state'], busy, snap['running']), ('queued', set(), []))
        self.assertIsNone(qr.load('tb'))

    def test_blocker3_broken_mine_or_catalogue_leaves_reason(self):
        """A broken `mine` file or an unreadable catalogue leads to the shipped default: it is used, but the history gets a matrix event."""
        (self.state / 'model-matrix.mine.json').write_text('{not json')
        got, st = self.crew('dev')
        self.assertEqual(got, tuple(CFG['crew_default']['dev']))
        self.assertIn('model-matrix.mine.json', st['history'][0]['detail'])
        (self.state / 'model-matrix.mine.json').unlink()
        with patch.object(mm.model_catalogue, 'resolve', return_value={'vendors': {}, 'note': 'catalogue missing'}):
            got, st = self.crew('dev')
        self.assertEqual(got, tuple(CFG['crew_default']['dev']))
        self.assertIn('catalogue missing', st['history'][0]['detail'])

    def test_blocker4_fable_impl_not_reviewed_by_weaker_model(self):
        """Fable built and Codex has no quota: Fable reviews in a fresh context; it does not go down to Sonnet."""
        self.assertEqual(qr._reviewer({'agent': 'claude', 'model': 'fable'}, {'codex': False, 'claude': True}, {}, CFG),
                         ['claude', '--model', 'fable'])

    def test_blocker6_adopted_review_tries_matrix_vendors(self):
        """An adopted card built by Claude, Codex without quota, Grok on in the matrix: Grok reviews, not the same vendor."""
        self.mine({'dev': {'grok': {'role': 'strongest', 'effort': None}}})
        st = {'source': 'adopted', 'agent': 'claude', 'model': 'opus', 'grade': 'dev'}
        self.assertEqual(qr._reviewer(st, {'codex': False, 'claude': True, 'grok': True}, {}, CFG), ['grok'])
        self.assertNotIn('review_fallback', st)

    def test_blocker7_adopted_review_judges_last_implementer(self):
        """The fix round moved to Codex, so "another vendor" means not Codex; when only Codex has quota, it reviews and the card is marked."""
        st = {'source': 'adopted', 'agent': 'claude', 'model': 'opus', 'grade': 'dev', 'built_by': ['codex', 'sol']}
        self.assertEqual(qr._reviewer(st, {'codex': True, 'claude': True}, {}, CFG), ['claude', '--model', 'opus'])   # weakest one that qualifies
        self.assertEqual(qr._reviewer(st, {'codex': True, 'claude': False}, {}, CFG)[0], 'codex')
        self.assertEqual(st['review_fallback'], 'same-vendor')

    def test_r2_blocker2_review_uses_recorded_implementer_not_matrix(self):
        """Fable built and the matrix changed since: review with the builder recorded at the start, do not read the matrix again."""
        st = {'grade': 'dev', 'history': [], 'built_by': ['claude', 'fable']}
        self.assertEqual(qr._reviewer(st, {'codex': False, 'claude': True}, task('dev'), CFG), ['claude', '--model', 'fable'])

    def test_r2_blocker3_local_small_model_never_reviews(self):
        """An adopted dev card built by Fable, no Codex quota, the local Qwen 4B on in the matrix: Qwen never reviews, Fable does."""
        self.mine({'dev': {'local': {'role': 'strongest', 'effort': None}}})
        cat = {'vendors': {**CATALOGUE['vendors'], 'local': {'roles': {'strongest': 'qwen3:4b'}}}, 'note': None}
        st = {'source': 'adopted', 'agent': 'claude', 'model': 'fable', 'grade': 'dev'}
        with patch.object(mm.model_catalogue, 'resolve', return_value=cat):
            got = qr._reviewer(st, {'codex': False, 'claude': True, 'local': True}, {}, CFG)
        self.assertEqual((got, st['review_fallback']), (['claude', '--model', 'fable'], 'same-vendor'))

    def test_r2_blocker4_scope_climb_does_not_change_implementer(self):
        """An adopted card built by Codex goes up to dev because of its scope; nothing was built again, so the builder is still Codex."""
        st = {'source': 'adopted', 'agent': 'codex', 'model': 'sol', 'grade': 'dev', 'crew': ['claude', 'opus']}
        self.assertEqual(qr._reviewer(st, {'codex': True, 'claude': True}, {}, CFG)[0], 'claude')
        self.assertEqual(qr._reviewer(st, {'codex': True, 'claude': False}, {}, CFG)[0], 'codex')
        self.assertEqual(st['review_fallback'], 'same-vendor')

    def test_blocker8_same_vendor_fallback_prefers_stronger_catalogue_model(self):
        """An adopted card built by Codex Sol can only get a same-vendor review: use the stronger Astra, by the order of roles in the catalogue."""
        st = {'source': 'adopted', 'agent': 'codex', 'model': 'sol', 'grade': 'dev'}
        self.assertEqual(qr._reviewer(st, {'codex': True}, {}, CFG), ['codex', '--model', 'astra'])
        st = {'source': 'adopted', 'agent': 'codex', 'model': 'astra', 'grade': 'dev'}
        self.assertEqual(qr._reviewer(st, {'codex': True}, {}, CFG), ['codex', '--model', 'astra'])


class TestOwnerCrewOverrideEscalation(unittest.TestCase):
    """A builder set by the owner stays at its vendor when the card climbs: only that vendor's model or effort goes up."""
    NOW = 1_800_000_000
    BY = {'by': 'arthur', 'words': 'pin agclaude opus'}
    CAT = {'vendors': {
        'claude': {'roles': {'strongest': 'opus', 'mid': 'sonnet'}, 'efforts': ['low', 'medium', 'high']},
        'agclaude': {'roles': {'strongest': 'claude-opus-5-5', 'strong': 'claude-sonnet-5-5'}, 'efforts': ['high'],
                     'models': {'claude-opus-5-5': {'efforts': ['medium', 'high']}, 'claude-sonnet-5-5': {'efforts': ['medium', 'high']}}},
    }, 'note': None}

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mm, 'STATE', self.state))
        self.enterContext(patch.object(mm.model_catalogue, 'resolve', return_value=self.CAT))
        self.enterContext(patch.object(qr, 'MATRIX_OFF', str(self.state / 'model-matrix.off')))
        self.enterContext(patch.object(qr, '_can_work', return_value=True))
        self.enterContext(patch.object(qr, '_outside', return_value=None))
        self.enterContext(patch.object(qr, '_fixed_reserve_short', return_value=None))
        self.enterContext(patch.object(qr, 'model_quota', side_effect=lambda t, cfg, crew, *a, **kw: (crew, None)))
        self.enterContext(patch.object(qr, 'save'))
        self.cfg = {**CFG, 'live_grades': ['simple', 'dev', 'heavy'],
                    'crew_default': {'simple': ['claude', 'sonnet'], 'dev': ['claude', 'opus'], 'heavy': ['claude', 'opus']},
                    'ladder': {'models': {'claude': ['sonnet', 'opus']}, 'vendors': ['claude', 'agclaude', 'codex'],
                               'max_diff': {'simple': 200, 'dev': 400, 'heavy': 800}}}

    def _run(self, crew, grade='dev'):
        t = task(grade, {'crew': crew, 'crew_by': self.BY})
        st = {'id': 't1', 'grade': grade, 'history': [], 'step': 'build', 'round': 2, 'max_rounds': 2, 'wt': 'wt-00000001', 'max_diff': 400}
        qr._crew(t, self.cfg, st)
        with patch.object(qr, 'launch') as launch:
            act = qr.climb(st, t, self.cfg, 'build failed twice', now=self.NOW)
        return act, st, t, launch.call_args[0][1]

    def test_top_model_override_survives_grade_escalation_and_never_switches_vendor(self):
        act, st, t, cmd = self._run(['agclaude', 'claude-opus-5-5-high'])
        self.assertEqual((act['action'], st['grade'], st['crew']), ('escalate', 'heavy', ['agclaude', 'claude-opus-5-5-high']))
        self.assertEqual((cmd[2], cmd[cmd.index('--model') + 1]), ('agclaude', 'claude-opus-5-5-high'))
        self.assertNotIn('--effort', cmd)
        self.assertEqual(st['crew_override']['by'], 'arthur')
        self.assertEqual(st['crew_override']['crew'], ['agclaude', 'claude-opus-5-5-high'])
        # Already the vendor's strongest model at the highest effort: the next climb does not go to claude/opus; the ladder ends and returns None.
        self.assertIsNone(qr.next_rung(st, t, self.cfg, quota_ok={'claude': True, 'agclaude': True}))

    def test_effort_suffix_escalates_within_same_vendor(self):
        _, st, _, cmd = self._run(['agclaude', 'claude-opus-5-5-medium'])
        self.assertEqual((st['grade'], st['crew']), ('heavy', ['agclaude', 'claude-opus-5-5-high']))
        self.assertEqual((cmd[2], cmd[cmd.index('--model') + 1]), ('agclaude', 'claude-opus-5-5-high'))
        self.assertEqual(st['crew_override']['crew'], ['agclaude', 'claude-opus-5-5-high'])

    def test_model_escalates_within_same_vendor_keeping_suffix(self):
        _, st, _, cmd = self._run(['agclaude', 'claude-sonnet-5-5-high'], grade='simple')
        self.assertEqual((st['grade'], st['crew']), ('dev', ['agclaude', 'claude-opus-5-5-high']))
        self.assertEqual((cmd[2], cmd[cmd.index('--model') + 1]), ('agclaude', 'claude-opus-5-5-high'))

    def test_effort_flag_escalates_within_same_vendor_when_model_at_top(self):
        _, st, t, cmd = self._run(['claude', 'opus'])
        self.assertEqual((st['grade'], st['crew']), ('heavy', ['claude', 'opus']))
        self.assertEqual(cmd[cmd.index('--effort') + 1], 'high')
        self.assertIsNone(qr.next_rung(st, t, self.cfg, quota_ok={'claude': True, 'codex': True}))

    def test_scheduler_fallback_override_does_not_pin_escalation(self):
        # A crew_override written by the scheduler is not the owner's choice: the climb follows the ordinary ladder and clears it.
        fb_task = task('dev', {'crew': ['agclaude', 'claude-opus-5-5-high'], 'crew_by': {'by': 'scheduler', 'why': 'claude below its floor'}})
        st = {'id': 't1', 'grade': 'dev', 'history': [], 'step': 'build', 'round': 2, 'max_rounds': 2, 'wt': 'wt-00000001', 'max_diff': 400}
        qr._crew(fb_task, self.cfg, st)
        self.assertEqual(st['crew_override']['by'], 'scheduler')
        real_task = task('dev')
        with patch.object(qr, 'launch'):
            act = qr.climb(st, real_task, self.cfg, 'build failed twice', now=self.NOW)
        self.assertEqual((act['action'], st['grade'], st['crew']), ('escalate', 'heavy', ['claude', 'opus']))
        self.assertNotIn('crew_override', st)
        self.assertEqual(qr.next_rung(st, real_task, self.cfg, quota_ok={'claude': True, 'agclaude': True})['rung'], 'vendor')

    def test_review_only_crew_by_does_not_pin_build_escalation(self):
        t = task('dev', {'crew': {'review': 'codex'}, 'crew_by': self.BY})
        st = {'id': 't1', 'grade': 'dev', 'history': [], 'step': 'build', 'round': 2, 'max_rounds': 2, 'wt': 'wt-00000001', 'max_diff': 400, 'climbed': ['grade']}
        self.assertEqual(qr.next_rung(st, t, self.cfg, quota_ok={'claude': True, 'codex': True})['rung'], 'vendor')

    def test_suffixed_catalogue_roles_escalate_model_within_same_vendor(self):
        cat = {'vendors': {**self.CAT['vendors'], 'agclaude': {
            'roles': {'strongest': 'claude-opus-5-5-high', 'strong': 'claude-sonnet-5-5-high'},
            'models': {'claude-opus-5-5': {'efforts': ['medium', 'high']}, 'claude-sonnet-5-5': {'efforts': ['medium']}},
        }}, 'note': None}
        with patch.object(mm.model_catalogue, 'resolve', return_value=cat):
            _, st, _, cmd = self._run(['agclaude', 'claude-sonnet-5-5-medium'], grade='simple')
        self.assertEqual((st['grade'], st['crew']), ('dev', ['agclaude', 'claude-opus-5-5-high']))
        self.assertEqual((cmd[2], cmd[cmd.index('--model') + 1]), ('agclaude', 'claude-opus-5-5-high'))


class TestDispatchEffort(unittest.TestCase):
    def test_flag_only_where_help_has_one(self):
        self.assertEqual(dsp.effort_args(PROVIDERS['claude'], 'high'), (['--effort', 'high'], {'effort': 'high'}))
        self.assertEqual(dsp.effort_args(PROVIDERS['grok'], 'low')[0], ['--reasoning-effort', 'low'])
        self.assertEqual(dsp.effort_args(PROVIDERS['codex'], 'high'), ([], {'effort': 'high', 'effort_dropped': True}))
        self.assertEqual(dsp.effort_args(PROVIDERS['claude'], None), ([], {}))

    def test_ask_parses_effort(self):
        with patch.object(dsp, 'cmd_ask') as ask, patch('sys.argv', ['dispatch', 'ask', '--effort', 'high', 'codex', 'hi', '--from', 'claude']):
            try:
                dsp.main()
            except SystemExit:
                pass
        self.assertEqual(ask.call_args[0][0].effort, 'high')


if __name__ == '__main__':
    unittest.main()

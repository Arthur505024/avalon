"""The stand-in of the quota gate follows the model matrix: a cell that is off is not used, and a resolved model wins over the strongest one.
Catalogue readable but no model for the role: skipped; not readable: the ladder. Weekly quota of a model used up: another model of the vendor."""
import _util  # noqa: F401
import os, unittest
from unittest import mock

import decide
import model_matrix
import quest_runner
import scheduler
from rules import start

CFG = _util.fixture_config(load=True)
NOW = 1_800_000_000


def cell(model):
    return {'value': None if model is None else {'model': model}, 'effort': None, 'layer': 'mine', 'resolved_model': model}


MATRIX = {'simple': {'claude': cell('sonnet'), 'codex': cell('gpt-6.2-sol'), 'gemini': cell('gemini-4-hydrogen'), 'grok': cell(None)},
          'dev': {'claude': cell('opus'), 'codex': cell('gpt-6.2-sol'), 'gemini': cell('gemini-4-neon'), 'grok': cell('grok-4.7')}}
TOP = {'codex': 'gpt-6.3-astra', 'gemini': 'gemini-4-carbon', 'grok': 'grok-4.7', 'claude': 'fable'}


def vendor(name, five_used=10, week_used=20, at=NOW - 60, models=()):
    windows = [{'name': '5h', 'used_pct': five_used, 'resets_at': NOW + 2 * 3600, 'checked_at': at},
               {'name': 'week', 'used_pct': week_used, 'resets_at': NOW + 5 * 86400, 'checked_at': at}]
    windows += [{'name': f'm{i}', 'model': m, 'used_pct': 99, 'resets_at': NOW + 3 * 86400, 'checked_at': at} for i, m in enumerate(models)]
    return {'agent': name, 'ready': True, 'quota': {'visible': True, 'checked_at': at, 'windows': windows}}


class FallbackFollowsMatrix(unittest.TestCase):
    def setUp(self):
        os.makedirs(scheduler._state(''), exist_ok=True)
        scheduler.FALLBACK.clear()
        self.cfg = dict(CFG, ladder=dict(CFG.get('ladder') or {}, vendors=['claude', 'codex', 'gemini', 'grok']))
        for obj, name, kw in ((quest_runner, '_crew', {'side_effect': lambda t, c, st=None: ('claude', 'opus' if t.get('grade') == 'dev' else 'sonnet')}),
                              (quest_runner, '_ranked', {'side_effect': lambda v, cfg: [(0, TOP[v])]}),
                              (quest_runner, '_can_work', {'return_value': True}),
                              (model_matrix, 'matrix', {'side_effect': lambda notes=None: MATRIX}),
                              (decide, '_estimates', {'return_value': (None, {})}),
                              (decide, 'five_hour_share', {'return_value': (15.0, 'assumed')}),
                              (decide, '_quest_events', {'return_value': []}),
                              (decide, '_quest_grades', {'return_value': {}}),
                              (decide, 'rjson', {'return_value': {}})):
            self.enterContext(mock.patch.object(obj, name, **kw))

    def gate(self, grade, *others):
        task = {'id': 'q', 'grade': grade, 'priority': 'P1'}
        roster = {'checked_at': NOW - 60, 'agents': [vendor('claude', week_used=99), *others]}
        why = scheduler.quota_gate(task, self.cfg, NOW, roster=roster, refresh=lambda v, now: None)
        return why, scheduler.FALLBACK.get('q')

    def test_pinned_and_role_cells_beat_the_catalogue_strongest(self):
        why, fb = self.gate('dev', vendor('codex'))
        self.assertIsNone(why)
        self.assertEqual(fb[:2], ('codex', 'gpt-6.2-sol'))
        self.assertEqual(self.gate('dev', vendor('gemini'))[1][:2], ('gemini', 'gemini-4-neon'))

    def test_vendor_switched_off_for_the_grade_is_skipped(self):
        why, fb = self.gate('simple', vendor('grok'))
        self.assertIsNone(fb)
        self.assertIn('claude week', why)

    def test_unreadable_or_off_matrix_keeps_the_ladder_model(self):
        with mock.patch.object(model_matrix, 'matrix', side_effect=ValueError('bad file')):
            self.assertEqual(self.gate('dev', vendor('codex'))[1][:2], ('codex', 'gpt-6.3-astra'))
        path = decide.MATRIX_OFF
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write('off')
        self.addCleanup(os.remove, path)
        self.assertEqual(self.gate('dev', vendor('codex'))[1][:2], ('codex', 'gpt-6.3-astra'))

    def test_a_role_without_a_catalogue_model_is_skipped_only_when_the_catalogue_was_read(self):
        no_role = {'codex': {'value': 'strong', 'resolved_model': None, 'reason': 'codex has no model for role strong'},
                   'gemini': {'value': 'strong', 'resolved_model': 'gemini-4-neon'}}
        with mock.patch.object(start, '_matrix_row', return_value=no_role):
            self.assertEqual(self.gate('dev', vendor('codex'), vendor('gemini'))[1][:2], ('gemini', 'gemini-4-neon'))
        missing = {'codex': {'value': 'strong', 'resolved_model': None, 'reason': 'model catalogue unreadable (no file)'}}
        with mock.patch.object(start, '_matrix_row', return_value=missing):
            self.assertEqual(self.gate('dev', vendor('codex'))[1][:2], ('codex', 'gpt-6.3-astra'))

    def test_nothing_ranked_means_no_stand_in(self):
        with mock.patch.object(quest_runner, '_ranked', return_value=[]):
            why, fb = self.gate('dev', vendor('codex'))
        self.assertIsNone(fb)
        self.assertIn('claude week', why)

    def test_a_full_model_window_steps_down_or_the_next_vendor_is_taken(self):
        order = ['gemini-4-neon', 'gemini-4-hydrogen']
        with mock.patch.object(quest_runner, '_models_desc', return_value=order):
            why, fb = self.gate('dev', vendor('gemini', models=('gemini-4-neon',)))
            roster = {'agents': [vendor('gemini', models=('gemini-4-neon',))]}
            pinned = {'id': 'q', 'grade': 'dev', 'contract': {'crew': ['gemini', 'gemini-4-neon'], 'crew_by': {'by': 'scheduler', 'why': 'x'}}}
            held = quest_runner.model_quota(pinned, self.cfg, ('gemini', 'gemini-4-neon'), NOW, roster)
            card = quest_runner.card_for_start({'id': 'q', 'grade': 'dev'}, fb)
            stepped = quest_runner.model_quota(card, self.cfg, tuple(fb[:2]), NOW, roster)
            why2, fb2 = self.gate('dev', vendor('gemini', models=('gemini-4-neon', 'gemini-4-hydrogen')), vendor('codex'))
        self.assertIsNone(why)
        self.assertEqual(fb[:2], ('gemini', 'gemini-4-hydrogen'))
        self.assertTrue(held[1])
        self.assertEqual((stepped[0][1], stepped[1]), ('gemini-4-hydrogen', None))
        self.assertIsNone(why2)
        self.assertEqual(fb2[:2], ('codex', 'gpt-6.2-sol'))


if __name__ == '__main__':
    unittest.main()

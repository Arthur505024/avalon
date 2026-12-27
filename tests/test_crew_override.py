"""`crew` in a contract counts only with crew_by (else "crew ignored"); a difference from the matrix is recorded and shown as crew_override."""
import _util  # noqa: F401  replaces HOME first
import json, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch

import quest_board
import quest_rules
import quest_runner as qr
import scheduler

nightly = _util.load('co_nightly', f'{_util.CORE}/orchestration/nightly.py')
requests = _util.load('co_requests', f'{_util.CORE}/orchestration/requests.py')

CFG = {'crew_default': {'dev': ['claude', 'opus']}}
BY = {'by': 'arthur', 'words': 'this card is pinned on purpose'}


def task(crew=None, by=None):
    c = {k: v for k, v in (('crew', crew), ('crew_by', by)) if v}
    return {'id': 't1', 'title': 'x', 'grade': 'dev', 'status': 'todo', 'contract': c}


def st():
    return {'grade': 'dev', 'history': [], 'step': 'build', 'round': 1}


class CrewOverride(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(qr, '_matrix_crew', return_value=('claude', 'opus', None, None)))

    def details(self, s):
        return [h['detail'] for h in s['history'] if h['event'] == 'crew']

    def test_crew_without_crew_by_is_ignored_once(self):
        s, t = st(), task(['codex', 'gpt-x'])
        self.assertEqual(qr._crew(t, CFG, s), ('claude', 'opus'))
        qr._crew(t, CFG, s)
        self.assertEqual(self.details(s), ['crew ignored: no crew_by'])
        self.assertIsNone(qr._pinned_model(t))

    def test_owner_pick_differs_from_matrix(self):
        s = st()
        self.assertEqual(qr._crew(task(['codex', 'gpt-x'], BY), CFG, s), ('codex', 'gpt-x'))
        self.assertEqual(self.details(s), ['crew override: codex/gpt-x instead of claude/opus, by owner'])
        self.assertEqual(s['crew_override'], {'crew': ['codex', 'gpt-x'], 'matrix': ['claude', 'opus'], 'by': 'arthur'})
        card = quest_board._card({'title': 'x'}, {'id': 't1', 'priority': 'P1', 'grade': 'dev', 'after': [], 'excl': []},
                                 'running', s, False)
        self.assertEqual(card['crew_override']['by'], 'arthur')

    def test_owner_pick_same_as_matrix_no_override(self):
        s = st()
        self.assertEqual(qr._crew(task(['claude', 'opus'], BY), CFG, s), ('claude', 'opus'))
        self.assertEqual(self.details(s), [])
        self.assertNotIn('crew_override', s)
        card = quest_board._card({}, {'id': 't1', 'priority': 'P1', 'grade': 'dev', 'after': [], 'excl': []}, 'running', s, False)
        self.assertNotIn('crew_override', card)

    def test_ladder_swap_unchanged(self):
        s = dict(st(), crew=['codex', 'sol'])
        self.assertEqual(qr._crew(task(['claude', 'fable'], BY), CFG, s), ('codex', 'sol'))
        self.assertEqual(self.details(s), [])

    def test_scheduler_snapshot_ignores_crew_without_crew_by(self):
        # an old card with crew and no crew_by: the snapshot leaves crew out, so a vendor without quota does not keep the card from starting
        old, pinned = task(['codex', 'gpt-x']), dict(task(['codex'], BY), id='t2')
        got = {q['id']: q['crew'] for q in scheduler._quests([old, pinned])}
        self.assertEqual(got, {'t1': [], 't2': ['codex']})
        now = 1_800_000_000
        q = dict(scheduler._quests([dict(old, source='arthur', added=now - 86400)])[0], state='queued')
        snap = {'quests': [q], 'running': [], 'unmerged_count': 0, 'quota_ok': {'claude': True, 'codex': False},
                'quota_waste': False, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'deploy_busy': False, 'now': now, 'data_at': now - 60,
                'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}
        d = scheduler.decide(snap, _util.fixture_config('scheduler.json', load=True))
        self.assertEqual((d['action'], d['quest_id']), ('start', 't1'))

    def test_rules_page_marks_owner_override(self):
        rows = quest_rules.overrides([task(['codex'], BY), dict(task(['codex']), id='t2'),
                                      dict(task(['codex'], BY), id='t3', status='done')])
        self.assertEqual([(r['id'], r['label'], r['by']) for r in rows], [('t1', 'owner override', 'arthur')])


class SubmitCrew(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(requests, 'nightly', nightly))
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kw = dict(state_dir=tmp / 'requests', backlog_path=tmp / 'tasks.json', launcher=Mock(), ps_args=[],
                       verified_fn=lambda _: True, policy={}, now=0,
                       outlook=[dict(agent='claude', week_left=80, level='waste')],
                       pick_result={'scores': [dict(agent='claude', score=100)]})
        self.backlog = tmp / 'tasks.json'

    def test_crew_without_crew_by_rejected(self):
        with self.assertRaisesRegex(ValueError, 'crew_by'):
            requests.submit('cr01', 't', 'fix orchestration/scheduler.py', 'Claude Code', crew=['codex'], **self.kw)

    def test_crew_with_crew_by_kept(self):
        requests.submit('cr02', 't', 'fix orchestration/scheduler.py', 'Claude Code', crew=['codex'], crew_by=BY, **self.kw)
        c = json.loads(self.backlog.read_text())['tasks'][-1]['contract']
        self.assertEqual((c['crew'], c['crew_by']), (['codex'], BY))


if __name__ == '__main__':
    unittest.main()

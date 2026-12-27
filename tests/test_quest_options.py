import _util  # noqa: F401
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import quest_options as qo

CFG = {'ladder': {'vendors': ['claude', 'codex']}}
PARKED = {'id': 'a', 'status': 'paused', 'paused_reason': 'test still failing', 'after': ['b']}


def opts(cause, steps=('build', 'scope'), task=PARKED, where='parked'):
    run = {'id': 'a', 'agent': 'claude', 'wt': 'work', 'history': [{'step': s} for s in steps] + [{'event': 'park', 'cause': cause}]}
    with mock.patch('quest_runner._ranked', return_value=[(0, 'm')]):
        return qo.options(task, run, where, CFG, {'b': {'id': 'b', 'status': 'paused'}})


class OptionsTest(unittest.TestCase):
    def test_parked_by_cause(self):
        o = opts('test_fail')
        self.assertEqual([(x['code'], x['params'], x['default']) for x in o], [
            ('resume', {'step': 'scope', 'cause': 'flaky_check'}, True),
            ('retry_other_builder', {'step': 'build', 'fresh': True, 'builder': 'codex'}, False),
            ('remove_dependency', {'after': 'b'}, False), ('edit_contract', {}, False), ('cancel', {}, False)])
        self.assertEqual(set(o[0]), {'id', 'code', 'params', 'consequence', 'est_cost_usd', 'est_minutes', 'default'})
        self.assertEqual(opts('test_timeout')[0]['params'], {'step': 'scope', 'cause': 'flaky_check'})   # host busy: rerun the checks
        self.assertEqual(opts('quota')[0]['params'], {'step': 'scope', 'cause': 'quota_window'})
        self.assertEqual(opts('quota', steps=('plan',))[0]['params']['step'], 'plan')      # never later than it got
        self.assertEqual(opts('merge_conflict')[0]['params'], {'step': 'build', 'cause': 'main_moved'})
        self.assertEqual((opts('review_reject')[0]['code'], opts('review_reject')[0]['default']), ('retry_other_builder', True))
        self.assertNotIn('resume', [x['code'] for x in opts('guard')])
        with mock.patch('quest_runner._ranked', return_value=[(0, 'm')]):     # a mothership parked in plan: not the planner again
            self.assertEqual(qo._other_builder({}, {'history': [{'event': 'plan-launch', 'agent': 'claude'}]}, CFG), 'codex')

    def test_owner_paused_and_confirm(self):
        paused = {'id': 'a', 'status': 'paused', 'paused_reason': 'Paused by Arthur', 'paused_by': 'arthur'}
        self.assertEqual(qo.waiting_for(paused, None, None), {'kind': 'paused', 'by': 'arthur'})
        held = {'id': 'a', 'status': 'paused', 'paused_reason': {'owner': 'arthur', 'text': 'design loop'}}
        self.assertEqual((qo.waiting_for(held, None, None), [x['code'] for x in qo.options(held, None, None, CFG)]), ({'kind': 'paused', 'by': 'arthur'}, ['resume', 'cancel']))
        self.assertEqual([(x['code'], x['params']) for x in qo.options(paused, None, None, CFG)], [('resume', {}), ('cancel', {})])
        self.assertEqual(opts('other', task=paused)[0]['params'], {'step': 'scope', 'cause': 'owner_request'})
        deploy = qo.options({'id': 'a', 'status': 'running'}, {'id': 'a', 'step': 'confirm'}, 'running', CFG)
        self.assertEqual([x['code'] for x in deploy], ['confirm', 'reject', 'send_back'])
        live = {'id': 'a', 'status': 'done'}
        self.assertEqual(qo.waiting_for(live, {}, 'done'), {'kind': 'confirm', 'step': 'live'})
        self.assertEqual([x['code'] for x in qo.options(live, {'id': 'a'}, 'done', CFG)], ['confirm', 'send_back'])
        for t in ({'id': 'a', 'status': 'todo'}, {'id': 'a', 'status': 'done', 'closed_as': 'cancelled'}):
            self.assertEqual(qo.options(t, None, None, CFG), [])

    def test_never_widen(self):
        for cause in list(qo.BY_CAUSE) + ['unknown']:
            self.assertTrue(all(qo.safe(o) for o in opts(cause)))
        self.assertFalse(qo.safe({'params': {'allowed_paths': ['x']}}))
        self.assertFalse(any(qo.safe({'params': {'step': s}}) for s in ('test', 'review', 'merge', 'deploy')))

    def test_board_and_detail_offer_the_same_pending_confirmation(self):
        import quest_detail
        with TemporaryDirectory() as tmp:
            backlog = Path(tmp, 'tasks.json')
            backlog.write_text(json.dumps({'tasks': [{'id': 'a', 'status': 'review'}]}))
            card = {'id': 'a'}
            qo.annotate({'lanes': {'live': [card]}}, tmp, backlog)
            detail = quest_detail.detail('a', tmp, backlog)
            self.assertEqual(detail['waiting_for'], card['waiting_for'])
            self.assertEqual(detail['options'], card['options'])
            self.assertEqual(card['waiting_for'], {'kind': 'confirm', 'step': 'owner'})
            self.assertEqual([opt['id'] for opt in card['options']],
                             ['confirm:owner', 'reject:owner', 'send_back:owner', 'cancel'])

    def test_parked_visual_card_offers_only_confirmation_until_answered(self):
        import owner_wait
        with TemporaryDirectory() as tmp:
            run = Path(tmp, 'quest-runs', 'parked', 'a.json')
            run.parent.mkdir(parents=True)
            run.write_text(json.dumps({'id': 'a', 'step': 'parked', 'owner_step': 'confirm', 'needs_owner': True,
                                       'reason_code': 'awaiting_confirmation'}))
            offered = qo.for_card('a', tmp, PARKED, cfg=CFG)
            self.assertEqual(offered['waiting_for'], {'kind': 'confirm', 'step': 'deploy'})
            self.assertEqual([opt['id'] for opt in offered['options']], ['confirm:deploy', 'reject:deploy', 'send_back:deploy'])
            self.assertTrue(owner_wait.answer_visual(tmp, 'a', 'confirm', ''))
            self.assertEqual(qo.for_card('a', tmp, PARKED, cfg=CFG), {'waiting_for': None, 'options': []})


if __name__ == '__main__':
    unittest.main()

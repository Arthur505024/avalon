"""The scheduler's own card writers never turn an unreadable Backlog into an almost empty one (the rest of test_backlog_wipe.py)."""
import _util  # noqa: F401  temporary HOME first
import json, os, tempfile, unittest
from unittest import mock

import goals, goals_plan, nightly
import quest_runner as qr
from steps import merge_verify, plan_kind, scope

CARD = {'title': 'New card', 'done_when': 'd', 'allowed_paths': ['docs/'], 'verify': 'v', 'max_diff_lines': 5, 'grade': 'simple',
        'brief': {'what': 'w', 'see': ['s']}}


class Writers(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = os.path.join(self.tmp, 'tasks.json')
        for m in (mock.patch.object(qr, 'BACKLOG', self.path), mock.patch.object(nightly, 'BACKLOG', self.path),
                  mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}),
                  mock.patch.object(merge_verify, '_public', return_value=False)):
            self.enterContext(m)
        self.gid = goals.create('Run a marathon', 'owner')['id']

    def writers(self):
        st = {'id': 'q1', 'merge_sha': 'abc'}
        mom = {'id': 't0', 'title': 'x', 'contract': {}}
        return {'child cards of a mothership': lambda: qr.write_children(mom, [dict(CARD)], 1),
                'fix child of a mothership': lambda: qr.write_fix_child(mom, 'why', 1, {'x': 1}, 1),
                'wider scope of a card': lambda: scope._widen_card('t0', ['docs/'], 'wider', mom),
                'fix card for a red main': lambda: merge_verify.open_test_card(['test_a.T.test_x'], 'pre-existing', st, 1, 'P0'),
                'planning card of a goal': lambda: goals_plan.start_run(self.gid, 'manual', 'owner', now=1, backlog=self.path),
                'cards of an approved plan': lambda: plan_kind.write_cards({'id': 'p1'}, {}, [dict(CARD)], 1)}

    def test_unreadable_backlog_is_left_alone(self):
        full = json.dumps({'tasks': [{'id': f't{i}', 'title': f'card {i}', 'status': 'todo'} for i in range(300)]})
        for bad in (full[:len(full) // 2], '', '{}', '[]', '{"tasks": {}}'):
            for name, write in self.writers().items():
                with self.subTest(name, size=len(bad)):
                    with open(self.path, 'w') as f:
                        f.write(bad)
                    with self.assertRaisesRegex(ValueError, 'cannot read the Backlog'):
                        write()
                    with open(self.path) as f:
                        self.assertEqual(f.read(), bad, 'written back')

    def test_good_and_missing_backlog_still_work(self):
        for start in (None, {'tasks': [{'id': 't0', 'title': 'x', 'status': 'todo'}]}):
            for name, write in self.writers().items():
                with self.subTest(name, start=bool(start)):
                    if os.path.exists(self.path):
                        os.remove(self.path)
                    start and nightly.wjson(self.path, start)
                    with mock.patch.object(qr, '_ladder', return_value={'max_diff': {}}):
                        write()
                    # a missing list starts with the card already read; widening adds no card, the mother writers add one to the mother
                    n = 1 if name == 'wider scope of a card' else 2 if start or 'mothership' in name else 1
                    self.assertEqual(len(nightly.rjson(self.path)['tasks']), n)


class ScopeWaits(unittest.TestCase):
    def test_scope_is_not_reported_as_widened_when_the_card_cannot_be_written(self):
        st, task = {'id': 'q1', 'step': 'build'}, {'id': 'q1', 'contract': {}}
        with mock.patch.object(scope, 'scope_answer', return_value='widen'), \
                mock.patch.object(scope, '_widen_card', side_effect=ValueError('cannot read the Backlog')):
            a = qr._widen_scope(st, task, [{'path': 'docs/a.md', 'why': 'w'}], 'build asked for scope', 1)
        self.assertEqual((a['action'], st, task['contract']), ('wait', {'id': 'q1', 'step': 'build'}, {}))


class CloseWaits(unittest.TestCase):
    def test_closing_result_is_written_once_the_backlog_can_be_read(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(tmp, 'tasks.json')
        card = {'tasks': [{'id': 'q1', 'title': 'x', 'status': 'todo'}]}
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(qr.paths, 'STATE', tmp), \
                mock.patch.object(qr, 'active', return_value=[]):
            for paused, want in ((None, 'done'), ('why', 'paused')):
                with self.subTest(want):
                    with open(path, 'w') as f:
                        f.write('{"tasks": [')
                    qr._finish_task('q1', 'closed', paused=paused, result={'ok': 1})
                    qr.finish_kept()
                    with open(path) as f:
                        self.assertEqual(f.read(), '{"tasks": [', 'written back')
                    nightly.wjson(path, card)
                    qr.finish_kept()
                    t = nightly.rjson(path)['tasks'][0]
                    self.assertEqual((t['status'], t['result'], t['last_run']['summary']), (want, {'ok': 1}, 'closed'))
                    self.assertEqual(os.listdir(os.path.join(tmp, 'quest-runs', 'unfinished')), [])

    def test_backlog_that_breaks_after_the_check_keeps_the_result(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path, real = os.path.join(tmp, 'tasks.json'), nightly.backlog_read
        card = {'tasks': [{'id': 'q1', 'title': 'x', 'status': 'todo'}]}
        half = json.dumps(card)[:-9]

        def breaks(p):                          # a good file at every check so far, a half one when the writer reads it
            if p == path:
                with open(path, 'w') as f:
                    f.write(half)
            return real(p)
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(qr.paths, 'STATE', tmp), \
                mock.patch.object(qr, 'active', return_value=[]):
            nightly.wjson(path, card)
            with mock.patch.object(nightly, 'backlog_read', side_effect=breaks):
                qr._finish_task('q1', 'closed', result={'ok': 1})
                qr.finish_kept()                # the same again for a kept result: it stays kept
            with open(path) as f:
                self.assertEqual(f.read(), half, 'written back')
            nightly.wjson(path, card)
            qr.finish_kept()
        t = nightly.rjson(path)['tasks'][0]
        self.assertEqual((t['status'], t['result'], t['last_run']['summary']), ('done', {'ok': 1}, 'closed'))

    def test_backlog_that_breaks_during_the_write_still_gets_the_result(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path, real = os.path.join(tmp, 'tasks.json'), qr.finish_task
        nightly.wjson(path, {'tasks': [{'id': 'q1', 'status': 'todo'}, {'id': 'q2', 'status': 'todo'}]})

        def breaks(*a, **kw):
            with open(path, 'w') as f:
                f.write('{"tasks": [')
            return real(*a, **kw)
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(qr.paths, 'STATE', tmp), \
                mock.patch.object(qr, 'finish_task', side_effect=breaks):
            qr._finish_task('q1', 'closed')
        self.assertEqual([t['status'] for t in nightly.rjson(path)['tasks']], ['done', 'todo'])

    def test_missing_backlog_is_started_with_the_closed_card(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(tmp, 'tasks.json')
        seen = {q: {'id': q, 'title': f'card {q}', 'status': 'todo'} for q in ('q1', 'q2')}
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(qr.paths, 'STATE', tmp), \
                mock.patch.object(qr, 'active', return_value=[]), mock.patch.object(merge_verify, '_SEEN', (None, {})):
            for tasks, want in (({}, {'q1': 'done'}), (seen, {'q1': 'done', 'q2': 'todo'})):
                with self.subTest(seen=len(tasks)):
                    qr.finish_kept(tasks)
                    qr._finish_task('q1', 'closed', result={'ok': 1})
                    got = {t['id']: t for t in nightly.rjson(path)['tasks']}
                    self.assertEqual({q: t['status'] for q, t in got.items()}, want)
                    self.assertEqual((got['q1']['result'], got['q1']['last_run']['summary']), ({'ok': 1}, 'closed'))
                    os.remove(path)

    def test_tick_is_told_of_a_late_result_so_it_does_not_start_the_card_again(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(tmp, 'tasks.json')
        card = {'id': 'q1', 'title': 'x', 'status': 'todo'}
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(qr.paths, 'STATE', tmp), \
                mock.patch.object(qr, 'active', return_value=[]):
            for paused, want in ((None, 'close'), ('why', 'park')):
                with self.subTest(want):
                    with open(path, 'w') as f:
                        f.write('{}')
                    qr._finish_task('q1', 'closed', paused=paused)
                    # still broken when the result is due, then good again: both times the tick holds the card as todo
                    self.assertEqual([(a['id'], a['action']) for a in qr.advance_all({'q1': dict(card)}, {}, now=1)], [('q1', want)])
                    nightly.wjson(path, {'tasks': [card]})
                    self.assertEqual([(a['id'], a['action']) for a in qr.advance_all({'q1': dict(card)}, {}, now=1)], [('q1', want)])
                    self.assertNotEqual(nightly.rjson(path)['tasks'][0]['status'], 'todo')
                    self.assertEqual(qr.advance_all({}, {}, now=1), [])

    def test_a_card_that_runs_again_drops_the_old_result(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(tmp, 'tasks.json')
        with open(path, 'w') as f:
            f.write('{')
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(qr.paths, 'STATE', tmp), \
                mock.patch.object(qr, 'active', return_value=['q1']):
            qr._finish_task('q1', 'closed', paused='why')
            qr.finish_kept()
        self.assertEqual(os.listdir(os.path.join(tmp, 'quest-runs', 'unfinished')), [])


class VerifyWaits(unittest.TestCase):
    def test_merged_card_waits_for_the_backlog_and_is_not_parked(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(tmp, 'tasks.json')
        with open(path, 'w') as f:
            f.write('{"tasks": [')
        st = {'id': 'q1', 'kind': 'change', 'step': 'verify', 'round': 1, 'history': [], 'merge_sha': 'abc'}
        card = lambda *a: merge_verify.open_test_card(['test_a.T.test_x'], 'flaky', st, 1)
        with mock.patch.object(qr, 'BACKLOG', path), mock.patch.object(merge_verify, '_public', return_value=False), \
                mock.patch.object(qr, 'active', return_value=['q1']), mock.patch.object(qr, 'load', return_value=st), \
                mock.patch.object(qr, 'save'), mock.patch.object(qr, 'advance', side_effect=card), \
                mock.patch.object(qr, 'park') as park, mock.patch.object(qr, '_undo_merge') as undo:
            for _ in range(merge_verify.LANDING_ERRORS_MAX + 2):
                self.assertEqual([a['action'] for a in qr.advance_all({'q1': {'id': 'q1'}}, {}, now=1)], ['wait'])
            with open(path, 'w') as f:
                f.write('{}')                   # the tick reads this as a list with no cards: the card is not known to be gone
            self.assertEqual(qr.advance_all({}, {}, now=1), [])
            nightly.wjson(path, {'tasks': [{'id': 'q1'}]})      # good again after the tick has read it: still not gone
            self.assertEqual(qr.advance_all({}, {}, now=1), [])
            park.assert_not_called()
            nightly.wjson(path, {'tasks': []})  # a good list without the card: now it is gone
            qr.advance_all({}, {}, now=1)
            park.assert_called_once()
        undo.assert_not_called()
        self.assertEqual((st['step'], st['verify_errors']), ('verify', 0))


if __name__ == '__main__':
    unittest.main()

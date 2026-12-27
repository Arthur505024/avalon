"""goals_plan: parsing of every kind of item, refused plans and items, storage of waiting items and run records (one commit). Time is passed in."""
import _util
import _api
import hashlib
import json, os, pathlib, shutil, subprocess, tempfile, unittest
from unittest.mock import patch

import config_store as cs
import goals
import goals_plan as gp
import schema_check
from jsonio import rjson
from test_settings_schema import ROOT, doc_names, schema_names, section

NOW = 1_000_000_000

Q = {'text': 'Which day works?', 'options': ['Saturday', 'Sunday', 'other']}
D = {'title': 'Buy shoes', 'kind': 'write', 'why': 'need them', 'what': 'pick a pair', 'estimate': 'small',
     'contract': {'done_when': 'shoes bought', 'allowed_paths': ['notes/'], 'verify': 'tests/run.sh'}, 'after': []}
M = {'action': 'add', 'name': 'Run 5k', 'short': '5k', 'reason': 'first step'}


def plan(**k):
    return {'questions': [Q], 'drafts': [D], 'milestones': [M], **k}


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class GoalsPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'private')
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [{'id': '98438da97c700e53'}]}))
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': self.root}))
        self.enterContext(patch('nightly.BACKLOG', self.backlog))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_each_item_type_parses(self):
        kept, dropped = gp.parse(json.dumps(plan(drafts=[D, {**D, 'title': 'Shoes 2', 'after': ['draft:0', '98438da97c700e53'],
                                                              'milestone': 0}],
                                                 milestones=[M, {'action': 'reorder', 'order': [1, 0], 'reason': 'r'},
                                                             {'action': 'mark', 'index': 0, 'state': 'done', 'reason': 'r'}])))
        self.assertEqual(dropped, [])
        self.assertEqual((len(kept['questions']), len(kept['drafts']), len(kept['milestones'])), (1, 2, 3))

    def test_malformed_plans_are_refused(self):
        for raw in ('not json', '[]', {'questions': [], 'extra': []}, {'drafts': {}}):
            with self.assertRaises(cs.SettingsError, msg=raw):
                gp.parse(raw)

    def test_malformed_items_are_dropped_with_reasons(self):
        bad = plan(questions=[Q, {'text': 'x', 'options': ['only', 'other']}, {'text': 'y', 'options': list('abcde')}],
                   drafts=[{**D, 'contract': {'done_when': 'x'}}, {**D, 'after': ['draft:0']}, {**D, 'after': ['draft:2']}, D],
                   milestones=[{'action': 'add', 'reason': 'r'}, {'action': 'mark', 'index': 0, 'reason': 'r'}, {'action': 'x', 'reason': 'r'}])
        kept, dropped = gp.parse(bad)
        self.assertEqual(list(kept['questions']), [0])
        self.assertEqual(list(kept['drafts']), [3])
        self.assertEqual(kept['milestones'], {})
        why = {(d['type'], d['index']): d['reason'] for d in dropped}
        for k, text in {('question', 1): 'besides other, got 1', ('question', 2): 'got 5', ('draft', 0): 'contract.allowed_paths',
                        ('draft', 1): 'dropped', ('draft', 2): 'not another draft', ('milestone', 0): 'name, short',
                        ('milestone', 1): 'state', ('milestone', 2): 'not allowed'}.items():
            self.assertIn(text, why[k], k)                  # draft 1 depends on dropped draft 0; draft 2 points at itself

    def test_items_the_scheduler_or_goals_would_refuse_are_dropped(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        [goals.add_milestone(g, {'name': n, 'short': n, 'state': 'next', 'needs': []}, 'arthur', 'setup') for n in 'AB']
        run = gp.record(g, plan(drafts=[{**D, 'after': ['draft:1']}, {**D, 'after': ['draft:0']}, {**D, 'after': ['deadbeef']},
                                        {**D, 'after': ['98438da97c700e53']}],
                                milestones=[{'action': 'reorder', 'order': [0, 0], 'reason': 'r'},
                                            {'action': 'mark', 'index': 2, 'state': 'done', 'reason': 'r'},
                                            {'action': 'reorder', 'order': [1, 0], 'reason': 'r'}]),
                        'manual', {}, 0, 'planner', 'x', now=NOW)
        self.assertEqual({(d['type'], d['index']): d['reason'][:20] for d in run['dropped']},
                         {('draft', 0): 'after draft:1, which', ('draft', 1): 'after draft:0, which', ('draft', 2): 'after deadbeef: no s',
                          ('milestone', 0): 'reorder [0, 0] is no', ('milestone', 1): 'mark 2 is not an ord'})
        self.assertEqual([i['type'] for i in gp.waiting(g)], ['question', 'draft', 'milestone'])

    def check(self, drafts, tasks=(), discarded=(), **k):
        kept, dropped = gp.parse({'drafts': drafts})
        gp.check_plan(kept, dropped, tasks, discarded, now=NOW, **k)
        return list(kept['drafts']), {d['index']: d['reason'] for d in dropped}

    def test_check_incomplete_contract(self):
        kept, why = self.check([{**D, 'contract': {**D['contract'], 'verify': '  '}},
                                {**D, 'title': 'B', 'contract': {**D['contract'], 'allowed_paths': []}},
                                {**D, 'title': 'C', 'contract': {**D['contract'], 'allowed_paths': ['../x']}}])
        self.assertEqual(kept, [])
        self.assertEqual([why[i][:20] for i in range(3)], ['incomplete contract:'] * 3)
        self.assertIn('contract.verify: empty', why[0])

    def test_check_protected_path(self):
        other = '.github/x' if os.path.isdir(os.path.join(_util.CORE, '.github')) else 'hub-web/avalon/api_tokens.py'      # an exported copy lacks the folder
        kept, why = self.check([{**D, 'contract': {**D['contract'], 'allowed_paths': ['orchestration/requests.py']}},
                                {**D, 'title': 'B', 'contract': {**D['contract'], 'allowed_paths': [other]}}])
        self.assertEqual(kept, [])
        self.assertIn('protected path orchestration/requests.py', why[0])
        self.assertIn(f'protected path {other}', why[1])

    def test_check_duplicate_of_open_card(self):
        tasks = [{'id': 'aaaa1111', 'title': '  buy   SHOES '}, {'id': 'bbbb2222', 'title': 'Socks', 'status': 'done'},
                 {'id': 'cccc3333', 'title': 'Hat', 'closed_as': 'dropped'}]
        kept, why = self.check([D, {**D, 'title': 'Socks'}, {**D, 'title': 'Hat'}], tasks)
        self.assertEqual(kept, [1, 2])
        self.assertIn('duplicates open Backlog card aaaa1111', why[0])

    def test_check_duplicate_of_recently_discarded_draft(self):
        gone = [{'title': 'Buy shoes', 'at': goals._stamp(NOW - 29 * 86400)}, {'title': 'Socks', 'at': goals._stamp(NOW - 31 * 86400)}]
        kept, why = self.check([D, {**D, 'title': 'socks'}, {**D, 'title': 'BUY shoes'}], discarded=gone)
        self.assertEqual(kept, [1])
        self.assertIn('discarded within 30 days', why[0])

    def test_check_batch_size(self):
        kept, why = self.check([{**D, 'title': f'T{i}'} for i in range(4)], batch=2)
        self.assertEqual(kept, [0, 1])
        self.assertEqual(why, {2: 'beyond the batch size 2', 3: 'beyond the batch size 2'})
        self.assertEqual(len(self.check([{**D, 'title': f'T{i}'} for i in range(10)])[0]), 8)

    def test_check_cost_limit(self):
        kept, why = self.check([{**D, 'title': f'T{i}', 'estimate': e} for i, e in enumerate(['$1', '1.5 usd', 'small', '$0.5'])],
                               budget_left=2)
        self.assertEqual(kept, [0, 2, 3])
        self.assertIn('estimate $1.5 would pass the $2 left', why[1])
        self.assertEqual(self.check([{**D, 'title': 'A', 'estimate': '$0.10'}, {**D, 'title': 'B', 'estimate': '$0.20'}],
                                    budget_left=0.3), ([0, 1], {}))

    def test_check_dropped_dependency_uses_no_budget_or_batch_slot(self):
        kept, why = self.check([{**D, 'title': 'A', 'estimate': '$2', 'after': ['draft:1']},
                                {**D, 'title': 'B', 'estimate': '$5'}, {**D, 'title': 'C', 'estimate': '$2'}], budget_left=2)
        self.assertEqual(kept, [2])
        self.assertIn('after draft:1, which was dropped', why[0])
        ten = [{**D, 'title': 'T0', 'after': ['draft:9']}] + [{**D, 'title': f'T{i}'} for i in range(1, 10)]
        self.assertEqual(len(self.check(ten, batch=8)[0]), 8)

    def test_check_plan_duplicate_keeps_the_one_that_survives(self):
        kept, why = self.check([{**D, 'title': 'A', 'after': ['draft:1']},
                                {**D, 'title': 'K', 'contract': {**D['contract'], 'allowed_paths': ['a.pem']}}, {**D, 'title': 'a'}])
        self.assertEqual(kept, [2])
        self.assertIn('protected path', why[1])
        kept, why = self.check([{**D, 'title': 'A'}, {**D, 'title': ' a '}])
        self.assertEqual((kept, why), ([0], {1: 'duplicates another draft of this plan'}))

    def test_mixed_plan_drops_only_bad_items(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [{'id': '98438da97c700e53', 'title': 'Open card'}]}))
        doc = os.path.join(self.root, 'goals', g, 'plan.json')
        pathlib.Path(doc).write_text(json.dumps({'waiting': [], 'runs': [], '_discarded': [{'title': 'Old', 'at': goals._stamp(NOW - 86400)}]}))
        run = gp.record(g, plan(drafts=[D, {**D, 'title': 'open card'}, {**D, 'title': 'Old'},
                                        {**D, 'title': 'Key', 'contract': {**D['contract'], 'allowed_paths': ['a.pem']}},
                                        {**D, 'title': 'Next', 'after': ['draft:3']}, {**D, 'title': 'Pricey', 'estimate': '$5'},
                                        {**D, 'title': 'Socks', 'after': ['draft:0']}]),
                        'manual', {}, 0, 'planner', 'x', now=NOW, budget_left=3)
        self.assertEqual({d['index']: d['reason'][:24] for d in run['dropped']},
                         {1: 'duplicates open Backlog ', 2: 'duplicates a draft disca', 3: 'protected path a.pem (th',
                          4: 'after draft:3, which was', 5: 'estimate $5 would pass t'})
        self.assertEqual([i['item'].get('title') for i in gp.waiting(g) if i['type'] == 'draft'], ['Buy shoes', 'Socks'])
        self.assertEqual(len(gp.waiting(g)), 4)

    def test_storage_is_one_commit_with_who_and_why(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        run = gp.record(g, plan(drafts=[D, {**D, 'title': 'Socks', 'after': ['draft:0']}, {**D, 'contract': {}}]),
                        'manual', {'background': 120, 'memory': 40}, 0.03, 'planner', 'planning run', now=NOW)
        self.assertEqual(run['trigger'], 'manual')
        self.assertEqual(run['inputs'], {'background': 120, 'memory': 40})
        self.assertEqual(run['at'], goals._stamp(NOW))
        self.assertEqual(len(run['proposed']), 4)
        self.assertEqual([(d['type'], d['index']) for d in run['dropped']], [('draft', 2)])
        items = gp.waiting(g)
        self.assertEqual([i['type'] for i in items], ['question', 'draft', 'draft', 'milestone'])
        self.assertEqual(items[0]['item']['options'], ['Saturday', 'Sunday'])
        self.assertEqual(items[2]['item']['after'], ['waiting:' + items[1]['id']])
        self.assertTrue(all(i['run'] == run['id'] and i['state'] == 'waiting' for i in items))
        msg = subprocess.run(['git', '-C', self.root, 'log', '-1', '--format=%s'], capture_output=True, text=True).stdout.strip()
        self.assertEqual(msg, 'planner: planning run')
        stored = rjson(os.path.join(self.root, 'goals', g, 'plan.json'))
        self.assertEqual(schema_check.validate(stored, goals._schema('goal-plan')), [])

    def test_bad_plan_still_records_a_run_and_runs_append(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        gp.record(g, plan(), 'manual', {}, 0.01, 'planner', 'first', now=NOW)
        run = gp.record(g, 'oops', 'schedule', {'background': 5}, 0.02, 'planner', 'second', now=NOW + 60)
        self.assertEqual(run['dropped'][0]['type'], 'plan')
        self.assertEqual(run['proposed'], [])
        self.assertEqual([r['trigger'] for r in gp.runs(g)], ['manual', 'schedule'])
        self.assertEqual(len(gp.waiting(g)), 3)

    def test_unknown_goal_and_bad_trigger_write_nothing(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        with self.assertRaises(KeyError):
            gp.record('no-such-goal', plan(), 'manual', {}, 0, 'planner', 'x', now=NOW)
        with self.assertRaises(cs.SettingsError):
            gp.record(g, plan(), 'whenever', {}, 0, 'planner', 'x', now=NOW)
        self.assertEqual(gp.waiting(g), [])

    def setup_waiting(self, **k):
        g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(g, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')
        real = {**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}
        gp.record(g, plan(drafts=[{**real, 'milestone': 'base'},
                                  {**real, 'title': 'Socks', 'after': ['draft:0', '98438da97c700e53'], 'milestone': 0}], **k),
                  'manual', {}, 0, 'planner', 'x', now=NOW)
        ids = {(i['type'], i['item'].get('title')): i['id'] for i in gp.waiting(g)}
        return g, ids

    def tasks(self):
        return {t['id']: t for t in rjson(self.backlog)['tasks']}

    def test_open_draft_creates_cards_in_dependency_order(self):
        g, ids = self.setup_waiting()
        state = os.path.join(self.tmp, 'requests')
        with self.assertRaisesRegex(ValueError, 'not been opened as a card yet'):
            gp.open_draft(g, ids[('draft', 'Socks')], 'arthur', 'open', state_dir=state)
        self.assertEqual(len(self.tasks()), 1)
        first = gp.open_draft(g, ids[('draft', 'Buy shoes')], 'arthur', 'open shoes', state_dir=state)
        second = gp.open_draft(g, ids[('draft', 'Socks')], 'arthur', 'open socks', state_dir=state)
        t = self.tasks()
        self.assertEqual((t[first]['goal'], t[first]['milestone'], t[first].get('after')), (g, 0, None))
        self.assertEqual(t[second]['after'], [first, '98438da97c700e53'])
        self.assertEqual(t[second]['contract']['allowed_paths'], ['docs/demo-mode.md'])
        self.assertEqual([i['type'] for i in gp.waiting(g)], ['question', 'milestone'])
        msg = subprocess.run(['git', '-C', self.root, 'log', '-1', '--format=%s'], capture_output=True, text=True).stdout.strip()
        self.assertEqual(msg, 'arthur: open socks')
        with self.assertRaises(KeyError):
            gp.open_draft(g, ids[('draft', 'Socks')], 'arthur', 'again', state_dir=state)

    def test_open_draft_goes_through_request_validation(self):
        g, ids = self.setup_waiting()
        doc = rjson(os.path.join(self.root, 'goals', g, 'plan.json'))
        doc['waiting'][1]['item']['contract']['allowed_paths'] = ['../outside']
        pathlib.Path(self.root, 'goals', g, 'plan.json').write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'allowed_paths'):
            gp.open_draft(g, ids[('draft', 'Buy shoes')], 'arthur', 'open', state_dir=os.path.join(self.tmp, 'requests'))
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual(len(gp.waiting(g)), 4)

    def test_requests_after_must_name_existing_cards(self):
        import requests
        self.assertEqual(requests.after_problems(['98438da97c700e53'], self.backlog), [])
        self.assertIn('no backlog card deadbeef', requests.after_problems(['deadbeef'], self.backlog)[0]['message'])
        self.assertIn('list of card ids', requests.after_problems('98438da97c700e53', self.backlog)[0]['message'])
        with self.assertRaisesRegex(ValueError, 'no backlog card deadbeef'):
            requests.submit('after01', 'T', 'n', 'test', state_dir=os.path.join(self.tmp, 'requests'), backlog_path=self.backlog,
                            allowed_paths=['docs/demo-mode.md'], after=['deadbeef'])

    def test_discard_draft_blocks_the_title_for_30_days(self):
        g, ids = self.setup_waiting()
        gp.discard_draft(g, ids[('draft', 'Buy shoes')], 'arthur', 'not now', now=NOW)
        stored = rjson(os.path.join(self.root, 'goals', g, 'plan.json'))
        self.assertEqual(stored['_discarded'], [{'title': 'Buy shoes', 'at': goals._stamp(NOW)}])
        self.assertNotIn(ids[('draft', 'Buy shoes')], [i['id'] for i in gp.waiting(g)])
        run = gp.record(g, plan(questions=[], milestones=[]), 'manual', {}, 0, 'planner', 'again', now=NOW + 86400)
        self.assertIn('discarded within 30 days', run['dropped'][0]['reason'])
        run = gp.record(g, plan(questions=[], milestones=[]), 'manual', {}, 0, 'planner', 'later', now=NOW + 31 * 86400)
        self.assertEqual(run['dropped'], [])

    def test_answer_question_stores_owner_words_in_memory(self):
        g, ids = self.setup_waiting()
        with self.assertRaises(ValueError):
            gp.answer_question(g, ids[('question', None)], '  ', 'chat', 'arthur', 'answer', now=NOW)
        with self.assertRaises(KeyError):
            gp.answer_question(g, ids[('milestone', None)], 'Sunday', 'chat', 'arthur', 'answer', now=NOW)
        self.assertEqual(gp.answer_question(g, ids[('question', None)], 'Sunday, early', 'chat 1', 'arthur', 'answer', now=NOW), 0)
        self.assertEqual(goals.read(g)['memory']['decided'][0],
                         {'title': 'Which day works?', 'words': 'Sunday, early', 'date': goals._stamp(NOW)[:10], 'source': 'chat 1'})
        self.assertEqual([i['type'] for i in gp.waiting(g)], ['draft', 'draft', 'milestone'])

    def test_accept_milestone_change_each_action(self):
        g, ids = self.setup_waiting(milestones=[M, {'action': 'mark', 'index': 0, 'state': 'done', 'reason': 'r'}])
        waits = [i['id'] for i in gp.waiting(g) if i['type'] == 'milestone']
        gp.accept_milestone_change(g, waits[0], 'arthur', 'add')
        gp.accept_milestone_change(g, waits[1], 'arthur', 'mark')
        self.assertEqual([(m['name'], m['state']) for m in goals.milestones_of(g)], [('Base', 'done'), ('Run 5k', 'next')])
        gp.record(g, {'milestones': [{'action': 'reorder', 'order': [1, 0], 'reason': 'r'},
                                     {'action': 'reorder', 'order': [0, 1], 'reason': 'r'}]}, 'manual', {}, 0, 'p', 'x', now=NOW)
        r1, r2 = [i['id'] for i in gp.waiting(g) if i['type'] == 'milestone']
        gp.accept_milestone_change(g, r1, 'arthur', 'reorder')
        self.assertEqual([m['short'] for m in goals.milestones_of(g)], ['5k', 'base'])
        goals.add_milestone(g, {'name': 'C', 'short': 'c', 'state': 'later', 'needs': []}, 'arthur', 'more')
        gp.accept_milestone_change(g, r2, 'arthur', 'reorder')  # proposed for 2 milestones, 3 now: the added one stays last
        self.assertEqual([m['short'] for m in goals.milestones_of(g)], ['base', '5k', 'c'])

    def test_reorder_keeps_same_batch_positions_on_the_same_milestone(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        for name in ('Base', 'Race'):
            goals.add_milestone(g, {'name': name, 'short': name.lower(), 'state': 'next', 'needs': []}, 'arthur', 'setup')
        real = {**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}, 'milestone': 0}
        gp.record(g, {'drafts': [real], 'milestones': [{'action': 'reorder', 'order': [1, 0], 'reason': 'r'},
                                                       {'action': 'mark', 'index': 0, 'state': 'done', 'reason': 'r'}]},
                  'manual', {}, 0, 'p', 'x', now=NOW, backlog=self.backlog)
        draft, re_, mark = [i['id'] for i in gp.waiting(g)]
        gp.accept_milestone_change(g, re_, 'arthur', 'reorder')
        gp.accept_milestone_change(g, mark, 'arthur', 'mark')
        self.assertEqual([(m['name'], m['state']) for m in goals.milestones_of(g)], [('Race', 'next'), ('Base', 'done')])
        card = gp.open_draft(g, draft, 'arthur', 'open', backlog=self.backlog, state_dir=os.path.join(self.tmp, 'requests'))
        self.assertEqual(self.tasks()[card]['milestone'], 1)

    def test_accept_failure_writes_nothing_and_retry_applies_once(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        for name in ('Base', 'Race'):
            goals.add_milestone(g, {'name': name, 'short': name.lower(), 'state': 'next', 'needs': []}, 'arthur', 'setup')
        gp.record(g, {'milestones': [{'action': 'reorder', 'order': [1, 0], 'reason': 'r'}]}, 'manual', {}, 0, 'p', 'x', now=NOW)
        wid = gp.waiting(g)[0]['id']
        real = cs._git

        def fail_commit(root, *a):
            if 'commit' in a:
                raise OSError('disk full')
            return real(root, *a)
        with patch.object(cs, '_git', side_effect=fail_commit), self.assertRaises(OSError):
            gp.accept_milestone_change(g, wid, 'arthur', 'reorder')
        self.assertEqual([m['short'] for m in goals.milestones_of(g)], ['base', 'race'])
        self.assertEqual([i['id'] for i in gp.waiting(g)], [wid])
        gp.accept_milestone_change(g, wid, 'arthur', 'reorder')
        self.assertEqual([m['short'] for m in goals.milestones_of(g)], ['race', 'base'])
        self.assertEqual(gp.waiting(g), [])

    def test_open_draft_keeps_the_card_kind(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        real = {**D, 'kind': 'report', 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}
        run = gp.record(g, {'drafts': [real, {**real, 'title': 'Odd', 'kind': 'dance'}]}, 'manual', {}, 0, 'p', 'x', now=NOW)
        self.assertIn("unknown card kind 'dance'", run['dropped'][0]['reason'])   # check_plan drops it, not the opener
        [rep] = [i['id'] for i in gp.waiting(g)]
        card = gp.open_draft(g, rep, 'arthur', 'open', state_dir=os.path.join(self.tmp, 'requests'))
        self.assertEqual(self.tasks()[card]['kind'], 'report')

    def test_docs_match_schema(self):
        text = open(os.path.join(ROOT, 'docs', 'settings', 'goals.md')).read()
        schema = goals._schema('goal-plan')
        page, _, anchor = schema['x-doc'].partition('#')
        self.assertEqual(page, 'docs/settings/goals.md')
        self.assertEqual(doc_names(section(text, anchor)), schema_names(schema))

    # approval: guarded and manual leave all to the owner; auto opens all; model opens what a (fake) reviewer of another vendor approves
    def ready(self, mode):
        g, ids = self.setup_waiting()
        goals.patch_settings(g, {'approval': mode}, 'arthur', 'mode')
        return g, ids, gp.runs(g)[-1]['id']

    def go(self, g, run, **k):
        return {r['item']: r for r in gp.apply_approval(g, run, 'scheduler', 'approve', state_dir=os.path.join(self.tmp, 'rq'),
                                                        now=NOW, **k)}

    def test_guarded_and_manual_leave_everything_for_the_owner(self):
        for mode in ('guarded', 'manual'):
            with self.subTest(mode):
                g, ids, run = self.ready(mode)
                rows = self.go(g, run)
                self.assertEqual({(r['by'], r['result']) for r in rows.values()}, {('owner', 'owner')})
                self.assertEqual(len(gp.waiting(g)), 4)
                self.assertEqual(len(self.tasks()), 1)
                shutil.rmtree(os.path.join(goals.goals_dir(), g))

    def test_auto_opens_every_item_that_passed_check_plan(self):
        g, ids, run = self.ready('auto')
        rows = self.go(g, run)
        self.assertEqual([i['type'] for i in gp.waiting(g)], ['question'])
        self.assertEqual(len(self.tasks()), 3)
        self.assertEqual(rows[ids[('draft', 'Socks')]]['by'], 'auto')
        self.assertEqual(rows[ids[('question', None)]]['result'], 'owner')
        self.assertEqual([m['name'] for m in goals.milestones_of(g)], ['Base', 'Run 5k'])
        self.assertEqual(len(rjson(os.path.join(goals.goals_dir(), g, 'plan.json'))['_decided']), 4)

    def test_model_opens_approved_and_leaves_unsure_for_the_owner(self):
        g, ids, run = self.ready('model')
        seen = []
        def fake(w):
            seen.append(w['type'])
            return 'approve' if w['item'].get('title') == 'Buy shoes' else 'unsure'
        rows = self.go(g, run, planner='gemini', reviewer=('claude', fake))
        self.assertEqual(sorted(seen), ['draft', 'draft', 'milestone'])
        shoes, socks = rows[ids[('draft', 'Buy shoes')]], rows[ids[('draft', 'Socks')]]
        self.assertEqual((shoes['by'], shoes['result']), ('model:claude', 'opened'))
        self.assertEqual((socks['result'], socks['reason']), ('owner', 'reviewer unsure'))
        self.assertEqual(len(self.tasks()), 2)
        self.assertEqual(sorted(i['type'] for i in gp.waiting(g)), ['draft', 'milestone', 'question'])

    def test_model_refuses_same_vendor_or_out_of_boundary_reviewer(self):
        g, ids, run = self.ready('model')
        called = []
        rows = self.go(g, run, planner='Claude', reviewer=('claude', lambda w: called.append(w) or 'approve'))
        self.assertEqual(called, [])
        self.assertTrue(all(r['result'] == 'owner' and 'same vendor' in r['reason'] for r in rows.values()))
        with patch('goals.vendor_allowed', return_value=(False, 'goal_vendor_not_allowed')):
            rows = self.go(g, run, planner='gemini', reviewer=('claude', lambda w: 'approve'))
        self.assertTrue(all('data boundary' in r['reason'] for r in rows.values()))
        self.assertEqual((len(gp.waiting(g)), len(self.tasks())), (4, 1))

    def test_auto_applies_milestone_changes_before_opening_drafts(self):
        g = goals.create('Run a marathon', 'arthur')['id']
        [goals.add_milestone(g, {'name': n, 'short': n, 'state': 'next', 'needs': []}, 'arthur', 'setup') for n in 'AB']
        goals.patch_settings(g, {'approval': 'auto'}, 'arthur', 'mode')
        real = {**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}
        run = gp.record(g, {'drafts': [{**real, 'milestone': 0}, {**real, 'title': 'Socks', 'milestone': 'C'}],
                            'milestones': [{**M, 'name': 'C', 'short': 'C'}, {'action': 'reorder', 'order': [1, 0], 'reason': 'r'}]},
                        'manual', {}, 0, 'planner', 'x', now=NOW)['id']
        rows = self.go(g, run)
        self.assertEqual({r['result'] for r in rows.values()}, {'opened'})
        self.assertEqual([m['name'] for m in goals.milestones_of(g)], ['B', 'A', 'C'])
        cards = {t['title']: t['milestone'] for t in self.tasks().values() if t.get('goal') == g}
        self.assertEqual(cards, {'Buy shoes': 1, 'Socks': 2})

    def test_check_refuses_unknown_card_kind(self):
        kept, why = self.check([{**D, 'kind': 'documen' + 'tation'}])
        self.assertEqual(kept, [])
        self.assertIn('unknown card kind', why[0])

    def test_auto_decision_is_written_with_the_card(self):
        g, ids, run = self.ready('auto')
        write = goals._write_all
        def flaky(gid, files, *a, **k):
            if '_opened' in files.get(gp.FILE, {}):
                raise OSError('disk full')
            return write(gid, files, *a, **k)
        with patch('goals._write_all', flaky), self.assertRaises(OSError):
            self.go(g, run)
        self.assertNotIn(ids[('draft', 'Buy shoes')], {r['item'] for r in rjson(os.path.join(goals.goals_dir(), g, gp.FILE))['_decided']})
        self.assertIn(ids[('draft', 'Buy shoes')], {w['id'] for w in gp.waiting(g)})
        rows = self.go(g, run)
        self.assertEqual(rows[ids[('draft', 'Buy shoes')]]['result'], 'opened')
        decided = rjson(os.path.join(goals.goals_dir(), g, gp.FILE))['_decided']
        self.assertEqual(sorted((r['type'], r['by']) for r in decided if r['result'] == 'opened'),
                         [('draft', 'auto'), ('draft', 'auto'), ('milestone', 'auto')])
        self.assertEqual(len(self.tasks()), 3)


from test_quest_runner import NOW as QNOW, Base as RunnerBase  # noqa: E402
import pipelines, quest_runner as qr, time  # noqa: E402
from steps import goal_plan as goal_steps, plan_kind  # noqa: E402

REAL = {**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class GoalPlanQuestTest(RunnerBase):
    """The goal-plan kind from opening to closing with a fake planner: plan → check-plan → approve → spawn."""
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(os.path.dirname(self.backlog), 'private')}))
        self.enterContext(patch('nightly.BACKLOG', self.backlog))
        self.g = _api.prepared('goal-plan-quest', self.goal)

    @staticmethod
    def goal():
        g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(g, {'name': 'Base miles', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')
        mem = goals.read(g)['memory']
        goals.write(g, 'memory.json', {**mem, 'background': 'BG ' + 'word ' * 2000 + 'TAIL'}, 'arthur', 'bg')
        goals.add_memory(g, 'not_doing', 'No ultras', 'skip ultras', 'talk', 'arthur', 'mem', date='d')
        return g

    def begin(self, mode='guarded'):
        goals.patch_settings(self.g, {'approval': mode}, 'arthur', 'mode')
        path = os.path.join(goals.goals_dir(), self.g, 'goal.json')   # lower the cap after writing (writes refuse text over it)
        goal = rjson(path)
        goal['limits']['background'] = 1000
        pathlib.Path(path).write_text(json.dumps(goal))
        self.cid = gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)
        self.t = self.card(self.cid)
        qr.start(self.t, self.cfg, QNOW)

    def card(self, cid):
        return next(t for t in rjson(self.backlog)['tasks'] if t['id'] == cid)

    def go(self, rc=None, out=''):
        rc is None or self.finish(self.cid, rc, out)
        a, st = qr.advance(qr.load(self.cid), self.t, self.cfg, {}, QNOW), qr.load(self.cid)
        return a, st and st['step']

    def planned(self, raw):
        self.assertEqual(self.go(0, f'PLAN_BEGIN\n{json.dumps(raw)}\nPLAN_END\n')[1], 'check-plan')
        self.assertEqual(self.go()[1], 'approve')
        self.assertEqual(self.go()[1], 'spawn')
        a, step = self.go()
        self.assertEqual((a['action'], step), ('close', None))
        return a

    def test_pipeline_is_plan_family_with_the_approve_gate(self):
        p = pipelines.PIPELINES['goal-plan']
        self.assertEqual((pipelines.validate(p), p['family']), ([], 'plan'))
        self.assertIn("'spawn' reachable without passing 'approve'",
                      ' '.join(pipelines.validate({**p, 'edges': p['edges'] + [pipelines._e('check-plan', 'skip', 'spawn')]})))
        self.assertIs(qr.KIND_STEPS[('goal-plan', 'plan')], goal_steps._step_plan)

    def test_prompt_is_built_from_the_goal_and_cut_to_its_limits(self):
        self.begin()
        self.assertIn('--kind plan', self.launches[-1]['sh'])
        text = pathlib.Path(qr.load(self.cid)['log'][:-4] + '.in').read_text()
        for part in ('BG word', 'Base miles (base) — now', 'not doing: No ultras', '0/1 done', 'PLAN_BEGIN', 'questions'):
            self.assertIn(part, text)
        self.assertNotIn('TAIL', text)                  # background cut to limits.background
        sizes = qr.load(self.cid)['goal_inputs']
        self.assertLessEqual(sizes['background'], 1000)
        self.assertEqual(set(sizes), {'goal', 'background', 'instructions', 'memory', 'milestones', 'files'})
        self.assertIn('name: Run a marathon', text)

    def test_guarded_run_stores_waiting_items_with_a_run_record(self):
        self.begin()
        self.planned({'questions': [Q], 'drafts': [REAL], 'milestones': [M]})
        run = gp.runs(self.g)[-1]
        self.assertEqual((run['trigger'], set(run['inputs']), run['cost']), ('manual', {'goal', 'background', 'instructions', 'memory', 'milestones', 'files'}, 0.0))
        self.assertEqual(len(run['proposed']), 3)
        self.assertEqual(sorted(w['type'] for w in gp.waiting(self.g)), ['draft', 'milestone', 'question'])
        self.assertEqual(self.card(self.cid)['status'], 'done')
        self.assertFalse([t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid])

    def test_auto_run_opens_approved_drafts(self):
        self.begin('auto')
        self.planned({'questions': [Q], 'drafts': [REAL]})
        self.assertEqual([w['type'] for w in gp.waiting(self.g)], ['question'])
        new = [t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid]
        self.assertEqual([t['title'] for t in new], ['Buy shoes'])

    def test_unstructured_plan_is_redrafted(self):
        self.begin()
        self.go(0, 'PLAN_BEGIN\n{"cards": []}\nPLAN_END\n')
        a, step = self.go()
        st = qr.load(self.cid)
        self.assertEqual((step, st['round']), ('plan', 2))
        self.assertIn('structured goal plan', st['fail'])

    def test_start_run_refuses_while_the_goal_is_off_or_busy(self):
        goals.set_switch(self.g, False, 'arthur', 'pause', now=QNOW)
        with self.assertRaisesRegex(ValueError, 'switched off'):
            gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)
        goals.set_switch(self.g, True, 'arthur', 'resume', now=QNOW)
        gp.start_run(self.g, 'schedule', 'arthur', now=QNOW, backlog=self.backlog)
        with self.assertRaisesRegex(ValueError, 'already has a planning run'):
            gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)
        with self.assertRaises(ValueError):
            gp.start_run(self.g, 'whenever', 'arthur')

    def test_started_card_passes_the_live_gate(self):
        import scheduler
        cid = gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)
        day = time.strftime('%Y-%m-%d', time.gmtime(QNOW - 2 * 86400))          # the brief rule was already in force before this card
        for cfg in ({}, {'brief_required_from': day}):
            self.assertIsNone(scheduler.live_gate(self.card(cid), cfg, 0))

    def test_auto_opened_card_carries_a_brief_the_gate_accepts(self):
        import brief, scheduler
        self.begin('auto')
        self.planned({'drafts': [{**REAL, 'why': 'see docs/demo-mode.md first'}]})
        new = next(t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid)
        self.assertEqual(brief.check(new['brief']), [])
        self.assertIn('Buy shoes', new['brief']['what'])
        cfg = {'live_grades': ['simple', 'dev', 'heavy'], 'brief_required_from': time.strftime('%Y-%m-%d', time.gmtime(QNOW - 86400))}
        self.assertIsNone(scheduler.live_gate(new, cfg, 0))        # live_grades as in scheduler.json

    def review(self, verdicts, vendor='reviewer-x'):
        polls = iter(verdicts)
        self.enterContext(patch('rules.proposals._review_vendor', return_value=vendor))
        launch = self.enterContext(patch('rules.proposals._review_launch', return_value={'pid': 0, 'log': '/dev/null'}))
        self.enterContext(patch('rules.proposals._review_poll', side_effect=lambda ap: next(polls)))
        return launch

    def test_model_mode_waits_for_a_reviewer_of_another_vendor(self):
        launch = self.review([None, 'APPROVE'])
        self.begin('model')
        self.assertEqual(self.go(0, f'PLAN_BEGIN\n{json.dumps({"questions": [Q], "drafts": [REAL]})}\nPLAN_END\n')[1], 'check-plan')
        self.assertEqual(self.go()[1], 'approve')
        self.assertEqual(self.go()[1], 'approve')            # launched
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.go()[1], 'approve')            # still running
        self.assertEqual(self.go()[1], 'spawn')              # APPROVE
        self.assertEqual(self.go()[0]['action'], 'close')
        rows = rjson(os.path.join(goals.goals_dir(), self.g, gp.FILE))['_decided']
        self.assertEqual({(r['type'], r['by'], r['result']) for r in rows}, {('draft', 'model:reviewer-x', 'opened'), ('question', 'owner', 'owner')})
        self.assertEqual(launch.call_count, 1)

    def test_model_mode_without_a_reviewer_leaves_everything_for_the_owner(self):
        self.enterContext(patch('rules.proposals._review_vendor', return_value=None))
        self.begin('model')
        self.planned({'drafts': [REAL]})
        self.assertEqual([w['type'] for w in gp.waiting(self.g)], ['draft'])
        self.assertEqual([r['result'] for r in rjson(os.path.join(goals.goals_dir(), self.g, gp.FILE))['_decided']], ['owner'])
        self.assertFalse([t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid])

    def switch(self, on, why='pause', reason='owner'):
        self.raw_write('goal.json', {'limits': dict(goals.LIMITS)})    # default limits, so the switch can be written
        goals.set_switch(self.g, on, 'arthur', why, reason, now=QNOW)

    def planned_cards(self):
        return [t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid]

    def test_spawn_parks_when_the_goal_is_switched_off_after_approval(self):
        """Name kept from before: the card now stops in place (waits, no slot held) instead of being parked. Still nothing is stored or opened."""
        self.begin('auto')
        self.go(0, f'PLAN_BEGIN\n{json.dumps({"drafts": [REAL]})}\nPLAN_END\n')
        self.go()
        self.assertEqual(self.go()[1], 'spawn')
        self.switch(False)
        a, step = self.go()
        self.assertEqual((a['action'], step), ('wait', 'spawn'))
        self.assertIn('switched off', json.dumps(a))
        self.assertNotEqual(self.card(self.cid)['status'], 'paused')
        self.assertEqual((gp.runs(self.g), gp.waiting(self.g)), ([], []))
        self.assertEqual(self.planned_cards(), [])

    def test_a_plan_waits_while_its_goal_is_off_and_goes_on_when_it_is_on_again(self):
        """Parking it would end planning for this goal for good: nothing rescues that park, and an unfinished planning card blocks every later run."""
        for step in ('approve', 'spawn'):
            for reason, code in (('budget', 'goal_budget'), ('owner', 'goal_off')):
                with self.subTest(step=step, reason=reason):
                    self.begin('auto')
                    self.go(0, f'PLAN_BEGIN\n{json.dumps({"drafts": [{**REAL, "title": f"{step} {reason}"}]})}\nPLAN_END\n')
                    while self.go()[1] != step:
                        pass
                    n, runs = len(self.planned_cards()), len(gp.runs(self.g))
                    self.switch(False, reason=reason)
                    a, at = self.go()
                    self.assertEqual((a['action'], at, qr.load(self.cid)['blocked_by']['code']), ('wait', step, code))
                    self.assertIn('switched off', a['reason'])
                    self.go()                                                            # still off: nothing stored, nothing opened
                    self.assertEqual((len(self.planned_cards()), len(gp.runs(self.g))), (n, runs))
                    self.switch(True, 'go on')
                    while self.go()[1]:
                        pass
                    self.assertIn(f'{step} {reason}', [t['title'] for t in self.planned_cards()])
                    self.assertEqual(self.card(self.cid)['status'], 'done')
                    self.assertTrue(gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog))    # and the goal can plan again
                    d = rjson(self.backlog)
                    d['tasks'] = [dict(t, status='done') for t in d['tasks']]
                    pathlib.Path(self.backlog).write_text(json.dumps(d))

    def test_a_goal_switched_on_again_while_the_review_runs_is_unblocked_once_on_disk(self):
        import scheduler
        from rules import blocked
        launch = self.review([None, None, 'APPROVE'])
        self.begin('model')
        self.go(0, f'PLAN_BEGIN\n{json.dumps({"drafts": [REAL]})}\nPLAN_END\n')
        self.go()
        self.assertEqual(self.go()[1], 'approve')            # review launched
        count = lambda kind: sum(e['event'] == kind and e['card'] == self.cid for e in blocked.read())  # noqa: E731
        self.switch(False)
        self.go()
        self.assertEqual(scheduler.slot_step(qr.load(self.cid)), 'blocked')
        self.switch(True, 'go on')
        for _ in range(2):                                   # the review still runs
            self.assertEqual(self.go()[1], 'approve')
            st = qr.load(self.cid)
            self.assertNotIn('blocked_by', st)
            self.assertEqual(scheduler.slot_step(st), 'approve')
            self.assertEqual((count('blocked'), count('unblocked')), (1, 1))
        self.assertEqual(self.go()[1], 'spawn')
        self.assertEqual(launch.call_count, 1)

    def test_a_planner_is_stopped_while_the_goal_is_off_but_a_delivered_plan_is_kept(self):
        self.begin()
        n = len(self.launches)
        self.switch(False)
        with patch.object(qr, 'stop', return_value=True) as stop:
            a, step = self.go()
        self.assertEqual((a['action'], step, stop.call_count), ('wait', 'plan', 1))
        self.go()
        self.assertEqual(len(self.launches), n)                                          # nothing is bought while it is off
        self.switch(True, 'go on')
        self.go()
        self.assertEqual(len(self.launches), n + 1)
        self.switch(False)
        self.assertEqual(self.go(0, 'PLAN_BEGIN\n{"cards": []}\nPLAN_END\n')[1], 'check-plan')
        a, step = self.go()                                                              # a bad plan is not redrafted while off
        self.assertEqual((a['action'], step, len(self.launches)), ('wait', 'check-plan', n + 1))

    def test_a_manual_start_replaces_a_parked_planning_card(self):
        self.begin()
        with patch.object(qr, 'stop', return_value=True):
            qr.park(qr.load(self.cid), 'planner failed twice', QNOW)
        self.assertEqual(self.card(self.cid)['status'], 'paused')
        with self.assertRaises(gp.Busy):
            gp.start_run(self.g, 'schedule', 'scheduler', now=QNOW, backlog=self.backlog)
        new = gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)
        old = self.card(self.cid)
        self.assertEqual((old['status'], old['closed_as'], old['closed_into'], self.card(new)['status']), ('done', 'superseded', new, 'todo'))
        with self.assertRaises(gp.Busy):
            gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)

    def test_a_paused_planning_card_that_still_runs_is_not_replaced(self):
        self.begin()
        d = rjson(self.backlog)
        next(t for t in d['tasks'] if t['id'] == self.cid)['status'] = 'paused'
        pathlib.Path(self.backlog).write_text(json.dumps(d))
        with self.assertRaises(gp.Busy):
            gp.start_run(self.g, 'manual', 'arthur', now=QNOW, backlog=self.backlog)

    def test_spawn_interrupted_after_the_run_record_does_not_record_twice(self):
        self.begin()
        self.go(0, f'PLAN_BEGIN\n{json.dumps({"questions": [Q]})}\nPLAN_END\n')
        self.go()
        self.assertEqual(self.go()[1], 'spawn')
        real = gp.record
        def killed(*a, **k):
            real(*a, **k)
            raise KeyboardInterrupt                      # the process is killed before it saves the card id
        with patch.object(gp, 'record', killed), self.assertRaises(KeyboardInterrupt):
            self.go()
        self.assertIsNone(qr.load(self.cid).get('goal_run'))
        self.assertEqual(self.go()[0]['action'], 'close')
        self.assertEqual((len(gp.runs(self.g)), [w['type'] for w in gp.waiting(self.g)]), (1, ['question']))
        self.assertEqual(gp.runs(self.g)[0]['id'], self.cid)

    def raw_write(self, name, change):
        path = os.path.join(goals.goals_dir(), self.g, name)
        pathlib.Path(path).write_text(json.dumps({**rjson(path), **change}))

    def test_one_sentence_goal_sends_its_name_and_purpose(self):
        g = goals.create('年底前游完一公里', 'arthur')['id']
        head = goal_steps.inputs(g)['goal']
        self.assertIn('name: 年底前游完一公里', head)
        self.assertIn('purpose: 年底前游完一公里', head)

    def test_each_memory_entry_with_its_topic_fits_the_summary_limit(self):
        self.raw_write('goal.json', {'limits': {**goals.LIMITS, 'summary': 100}})
        text = 'swim ' * 400
        self.raw_write('memory.json', {'summaries': [{'topic': '訓練紀錄', 'text': text}]})
        memory = goal_steps.inputs(self.g)['memory'].splitlines()
        self.assertTrue(memory[0].startswith('- 訓練紀錄: swim'))
        self.assertTrue(all(goals.tokens(line) <= 100 for line in memory))

    def test_retry_picks_a_planner_inside_a_boundary_changed_since_the_first_round(self):
        self.cfg = {**self.cfg, 'ladder': {**self.cfg['ladder'], 'vendors': ['claude', 'codex']}}
        self.enterContext(patch.object(qr, '_ranked', lambda v, cfg, *a: [(0, f'{v}-m')]))
        self.begin()
        first = qr.load(self.cid)['built_by'][0]
        other = 'codex' if first == 'claude' else 'claude'
        self.raw_write('goal.json', {'vendors': [other]})
        self.go(0, 'PLAN_BEGIN\nnot json\nPLAN_END\n')
        self.assertEqual(self.go()[1], 'plan')                       # check-plan sent it back
        self.assertEqual(qr.load(self.cid)['built_by'][0], other)
        self.assertIn(f'ask {other} ', self.launches[-1]['sh'])
        self.raw_write('goal.json', {'vendors': ['nobody']})
        st = qr.load(self.cid)
        qr.save({**st, 'max_rounds': 5})
        self.go(0, 'PLAN_BEGIN\nnot json\nPLAN_END\n')
        a, _ = self.go()
        self.assertEqual(a['action'], 'park')
        self.assertIn('goal_vendor_not_allowed', json.dumps(a))

    def test_milestone_positions_follow_a_reorder_made_after_planning(self):
        goals.add_milestone(self.g, {'name': 'Long run', 'short': 'long', 'state': 'next', 'needs': []}, 'arthur', 'setup')
        self.begin('auto')
        raw = {'drafts': [{**REAL, 'milestone': 0}], 'milestones': [{'action': 'mark', 'index': 0, 'state': 'done', 'reason': 'r'}]}
        self.go(0, f'PLAN_BEGIN\n{json.dumps(raw)}\nPLAN_END\n')
        self.go()
        self.raw_write('goal.json', {'limits': dict(goals.LIMITS)})
        goals.reorder_milestones(self.g, [1, 0], 'arthur', 'owner reorder')
        self.assertEqual(self.go()[1], 'spawn')
        self.assertEqual(self.go()[0]['action'], 'close')
        self.assertEqual([(m['name'], m['state']) for m in goals.milestones_of(self.g)], [('Long run', 'next'), ('Base miles', 'done')])
        new = next(t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid)
        self.assertEqual(new['milestone'], 1)

    def test_mode_changed_after_approve_leaves_everything_for_the_owner(self):
        self.begin('manual')
        self.go(0, f'PLAN_BEGIN\n{json.dumps({"drafts": [REAL]})}\nPLAN_END\n')
        self.go()
        self.assertEqual(self.go()[1], 'spawn')
        self.raw_write('goal.json', {'approval': 'auto'})
        a, _ = self.go()
        self.assertIn('(manual; approval changed manual -> auto after approve): 0 opened', a['reason'])
        self.assertEqual([w['type'] for w in gp.waiting(self.g)], ['draft'])
        self.assertFalse([t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g and t['id'] != self.cid])

    def test_model_review_is_billed_to_the_planning_card(self):
        launch = self.review(['APPROVE'])
        self.begin('model')
        self.go(0, f'PLAN_BEGIN\n{json.dumps({"drafts": [REAL]})}\nPLAN_END\n')
        self.go()
        self.go()
        self.assertEqual(launch.call_args.kwargs['request'], self.cid)
        import quest_ledger
        rows = [{'request': self.cid, 'kind': k, 'to': 'claude', 'ts': QNOW} for k in (None, 'review')]
        led = quest_ledger.build(self.cid, QNOW - 60, QNOW + 60, rows, equiv=lambda r: (0.5, None))
        self.assertEqual(led['equiv_usd_total'], 1.0)

    def test_review_launch_sends_the_given_request_id(self):
        from rules import proposals
        with patch.object(proposals.shadow, '_dir', lambda pid, name: os.path.join(os.path.dirname(self.backlog), name)), \
                patch.object(proposals.subprocess, 'Popen') as popen:
            proposals._review_launch({'id': 'goal-plan-x'}, 'codex', request='abcd1234', body='goal plan x review\nbody\n')
        args = popen.call_args.args[0]
        self.assertEqual(args[args.index('--request') + 1], 'abcd1234')
        popen.return_value.stdin.write.assert_called_once_with('goal plan x review\nbody\n')


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class PlanApiTest(unittest.TestCase):
    """/api/v1/goals/<id>/plan…: the planner is fake (its answer goes straight to record), time is pinned."""
    def setUp(self):
        from avalon import api_tokens as tk, api_v1
        self.enterContext(patch('time.time', return_value=NOW))
        self.tk, self.api, self.tmp = tk, api_v1, tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [{'id': '98438da97c700e53'}]}))
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.enterContext(patch('nightly.BACKLOG', self.backlog))
        self.ctx = {'tokens': os.path.join(self.tmp, 'tokens.json'), 'backlog': self.backlog, 'state_dir': self.tmp,
                    'requests_dir': os.path.join(self.tmp, 'requests'), 'now': NOW}
        self.enterContext(patch.object(tk, 'STORE', self.ctx['tokens']))
        self.narrow = tk.create('n', ['goals:read', 'goals:write'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        self.secret = tk.create('t', ['goals:read', 'goals:write', 'quests:create'], {'core': ['docs/']}, per_day=2, path=self.ctx['tokens'])[1]
        self.g = _api.prepared('goal-plan-api', self.goal)
        self.ids = {(i['type'], i['item'].get('title')): i['id'] for i in gp.waiting(self.g)}

    @staticmethod
    def goal():
        _api.switch_all()
        g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(g, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')
        real = {**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}
        fake_planner_answer = plan(drafts=[real, {**real, 'title': 'Socks', 'after': ['draft:0']}])
        gp.record(g, fake_planner_answer, 'manual', {}, 0, 'planner', 'x', now=NOW)
        return g

    def call(self, method, path, b=None):
        if self.secret is None:
            return self.api.handle(method, f'/api/v1/goals/{self.g}{path}', {}, json.dumps(b).encode(), True, lambda: 'owner', self.ctx)
        return self.api.handle(method, f'/api/v1/goals/{self.g}{path}', {'Authorization': f'Bearer {self.secret}'},
                               json.dumps(b).encode() if b is not None else b'', True, lambda: False, self.ctx)

    def item(self, action, kind, title=None, b=None):
        return self.call('POST', f'/plan/waiting/{self.ids[(kind, title)]}/{action}', b)

    def test_start_is_201_then_409_while_open_and_422_when_off(self):
        code, out = self.call('POST', '/plan')
        self.assertEqual((code, out['trigger']), (201, 'manual'))
        card = next(t for t in rjson(self.backlog)['tasks'] if t['id'] == out['run'])
        self.assertEqual((card['kind'], card['goal'], card['added'], card['added_by'][:4]), ('goal-plan', self.g, NOW, 'api:'))
        self.assertEqual(self.call('POST', '/plan')[1]['error'], 'plan_busy')
        self.assertEqual(self.call('POST', '/plan')[0], 409)
        self.assertEqual(self.api.handle('POST', '/api/v1/goals/nope/plan', {'Authorization': f'Bearer {self.secret}'}, b'', True,
                                         lambda: False, self.ctx)[0], 404)
        other = goals.create('Learn piano', 'arthur')['id']
        goals.set_switch(other, False, 'arthur', 'pause', now=NOW)
        self.g = other
        code, out = self.call('POST', '/plan')
        self.assertEqual((code, out['errors'][0]['path']), (422, 'on'))
        self.assertTrue(out['errors'][0]['hint'])

    def test_read_lists_waiting_and_recent_runs(self):
        code, out = self.call('GET', '/plan')
        self.assertEqual(code, 200)
        self.assertEqual([w['type'] for w in out['waiting']], ['question', 'draft', 'draft', 'milestone'])
        self.assertEqual([r['trigger'] for r in out['runs']], ['manual'])
        self.g = 'nope'
        self.assertEqual(self.call('GET', '/plan')[0], 404)

    def test_open_needs_dependencies_first_then_opens_cards(self):
        code, out = self.item('open', 'draft', 'Socks')
        self.assertEqual((code, out['errors'][0]['path']), (422, 'after'))
        self.assertTrue(out['errors'][0]['message'] and out['errors'][0]['hint'])
        code, out = self.item('open', 'draft', 'Buy shoes', {'why': 'go'})
        self.assertEqual(code, 200)
        self.assertIn(out['card'], {t['id'] for t in rjson(self.backlog)['tasks']})
        self.assertEqual(self.item('open', 'draft', 'Socks')[0], 200)
        self.assertEqual(self.item('open', 'draft', 'Socks')[0], 404)        # decided once
        self.assertEqual(self.item('open', 'question')[0], 404)              # wrong type

    def test_discard_answer_and_accept(self):
        code, out = self.item('discard', 'draft', 'Socks')
        self.assertEqual((code, len(out['waiting'])), (200, 3))
        self.assertEqual(self.item('answer', 'question', b={'answer': 'Sunday', 'source': 'chat'})[0], 403)
        token, self.secret = self.secret, None
        code, out = self.item('answer', 'question', b={'answer': ' '})
        self.assertEqual((code, [e['path'] for e in out['errors']]), (422, ['answer', 'source']))
        self.assertEqual(self.item('answer', 'question', b={'answer': 'Sunday', 'source': 'chat', 'x': 1})[1]['errors'][0]['path'], 'x')
        code, out = self.item('answer', 'question', b={'answer': 'Sunday', 'source': 'chat'})
        self.assertEqual((code, out['entry']), (200, 'decided-0'))
        self.assertEqual(goals.read(self.g)['memory']['decided'][0]['words'], 'Sunday')
        self.secret = token
        code, out = self.item('accept', 'milestone')
        self.assertEqual((code, [m['name'] for m in out['milestones']]), (200, ['Base', 'Run 5k']))
        self.assertEqual([w['type'] for w in out['waiting']], ['draft'])

    def auto(self):
        return gp.apply_approval(self.g, gp.runs(self.g)[0]['id'], 'scheduler', 'check', mode='auto', now=NOW,
                                 backlog=self.backlog, state_dir=self.ctx['requests_dir'])

    def test_automatic_drafts_share_api_origin_and_cap(self):
        tid, self.secret = self.tk.create('c', ['goals:write', 'quests:create'], {'core': ['docs/']}, per_day=1, path=self.ctx['tokens'])
        self.assertEqual(self.call('PUT', '/instructions', {'text': 'Check the fit.'})[0], 200)
        goals.patch_settings(self.g, {'approval': 'auto'}, 'owner', 'approve')
        rows = self.auto()
        self.assertTrue(any('a day' in (r['reason'] or '') for r in rows))
        card = rjson(self.backlog)['tasks'][-1]
        self.assertEqual((card['source'], card['api']['token'], card['api']['trust']), ('api', tid, 'outside'))
        self.assertEqual(self.tk.quests_today(tid, self.ctx['tokens']), 1)
        self.secret = None
        self.assertEqual(self.item('open', 'draft', 'Socks')[0], 200)
        self.assertNotIn('api', rjson(self.backlog)['tasks'][-1])

    def test_automatic_drafts_need_live_scope_and_paths(self):
        wrong = self.tk.create('w', ['goals:write', 'quests:create'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        for token, reason in ((self.narrow, 'quests:create'), (wrong, 'outside'), (self.secret, 'revoked')):
            self.g = goals.create('New goal', 'api:' + token.split('_')[1])['id']
            gp.record(self.g, plan(drafts=[REAL], milestones=[]), 'manual', {}, 0, 'planner', 'x', now=NOW)
            if reason == 'revoked':
                self.tk.revoke(token.split('_')[1], self.ctx['tokens'])
            self.assertTrue(any(reason in (r['reason'] or '') for r in self.auto()), reason)
            self.assertEqual(len(rjson(self.backlog)['tasks']), 1)

    def test_open_with_a_token_keeps_the_quest_rules(self):
        self.enterContext(patch('time.time', return_value=float(NOW + 3600)))     # the token store counts a day by the clock: pin it
        cards = lambda: len(rjson(self.backlog)['tasks'])  # noqa: E731
        before, self.secret = cards(), self.narrow
        self.assertEqual(self.item('open', 'draft', 'Buy shoes')[1]['error'], 'insufficient_scope')
        self.secret = self.tk.create('w', ['goals:write', 'quests:create'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        code, out = self.item('open', 'draft', 'Buy shoes')
        self.assertEqual((code, out['error']), (403, 'not_allowed'))
        self.assertEqual(cards(), before)
        self.secret = self.tk.create('c', ['goals:write', 'quests:create'], {'core': ['docs/']}, per_day=1, path=self.ctx['tokens'])[1]
        self.assertEqual(self.item('open', 'draft', 'Buy shoes')[0], 200)
        code, out = self.item('open', 'draft', 'Socks')
        self.assertEqual((code, out['error'], cards()), (429, 'daily_cap', before + 1))

    def test_a_secret_in_why_is_refused_before_anything_is_kept(self):
        own = self.tk.create('x', ['goals:read'], {'core': ['docs/']}, path=os.path.join(self.tmp, 'other.json'))[1]   # a real-shaped avk_ token
        for leak in ('gh' + 'p_' + 'a1' * 15, own):
            code, out = self.item('discard', 'draft', 'Socks', {'why': f'oops {leak}'})
            self.assertEqual((code, out['errors'][0]['path']), (422, 'why'))
            self.assertEqual(len(gp.waiting(self.g)), 4)
            log = subprocess.run(['git', '-C', os.environ['AVALON_PRIVATE'], 'log', '-p', '--all'], capture_output=True, text=True).stdout
            self.assertNotIn(leak, log)
            files = ''.join(f.read_text(errors='ignore') for f in pathlib.Path(self.tmp).rglob('*') if f.is_file() and '.git' not in f.parts)
            self.assertNotIn(leak, files)


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class GoalBuildInstructionsTest(unittest.TestCase):
    """build prompts carry the goal's instructions (cut to limits.instructions) and the ledger records their revision."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.g = goals.create('Run a marathon', 'arthur')['id']
        self.task = {'id': 'q1', 'title': 'T', 'goal': self.g, 'contract': {'done_when': 'x', 'verify': 'v'}}
        self.st = {'id': 'q1', 'max_diff': 10, 'wt': 'w', 'round': 0}

    def test_goal_card_prompt_has_instructions_and_revision(self):
        goals.put_instructions(self.g, 'Always run slow first.', 'arthur', 'set')
        import quest_runner as qr
        out = qr.build_prompt(self.task, self.st)
        self.assertIn('Always run slow first.', out)
        rev = self.st['goal_instructions']['revision']
        goals.put_instructions(self.g, 'Always run fast first.', 'arthur', 'again')
        qr.build_prompt(self.task, self.st)
        self.assertNotEqual(rev, self.st['goal_instructions']['revision'])

    def test_card_without_goal_is_unchanged(self):
        import quest_runner as qr
        task = {'id': 'q2', 'title': 'T', 'contract': {'done_when': 'x', 'verify': 'v'}}
        st = {**self.st, 'id': 'q2'}
        expected = qr.build_prompt(task, st)
        goals.put_instructions(self.g, 'Secret rule.', 'arthur', 'set')
        self.assertEqual(qr.build_prompt(task, st), expected)
        self.assertNotIn('goal_instructions', st)

    def test_over_limit_instructions_are_cut(self):
        import quest_runner as qr
        full = 'word ' * 500 + 'TAIL'
        goals.put_instructions(self.g, full, 'arthur', 'long')
        path = os.path.join(goals.goals_dir(), self.g, 'goal.json')
        goal = rjson(path)
        goal['limits']['instructions'] = 300               # lower the cap after writing (writes refuse text over it)
        pathlib.Path(path).write_text(json.dumps(goal))
        out = qr.build_prompt(self.task, self.st)
        text = out.split(f'目標 {self.g} 的指示:\n', 1)[1].removesuffix('\n')
        self.assertTrue(text.startswith('word '))
        self.assertTrue(full.startswith(text))
        self.assertLessEqual(goals.tokens(text), 300)
        self.assertEqual(self.st['goal_instructions']['revision'], hashlib.sha256(full.encode()).hexdigest()[:12])

    def test_ledger_event_records_revision(self):
        import quest_runner as qr
        import quest_ledger as ql
        sd = pathlib.Path(self.tmp, 'state')
        original = 'Use the flat route.'
        goals.put_instructions(self.g, original, 'arthur', 'set')
        self.st.update(step='build', history=[], started=NOW)
        qr.build_prompt(self.task, self.st)
        goals.put_instructions(self.g, 'Use the hill route.', 'arthur', 'edit after launch')
        with patch.object(qr.paths, 'STATE', str(sd)), patch.object(ql, 'STATE', str(sd)), \
                patch('quest_k.calibrate'), patch.object(qr.observability, 'close'):
            qr._close(self.st, 'done', 'done', 'finished', now=NOW + 100, already_closed=True)
        entry = json.loads((sd / 'quest-events.jsonl').read_text())
        self.assertEqual(entry['ledger']['goal_instructions'],
                         {'goal': self.g, 'revision': hashlib.sha256(original.encode()).hexdigest()[:12]})
        self.assertNotIn(original, json.dumps(entry))
        plain = ql.record_close('q2', NOW, NOW + 100, state_dir=str(sd), now=NOW + 100)
        self.assertNotIn('goal_instructions', plain)

    def test_blank_instructions_still_record_revision(self):
        import quest_runner as qr
        out = qr.build_prompt(self.task, self.st)
        self.assertNotIn('的指示:', out)                               # empty instructions add no line
        self.assertEqual(self.st['goal_instructions']['goal'], self.g)  # the ledger still records the revision
        self.assertEqual(len(self.st['goal_instructions']['revision']), 12)

    def test_vendor_outside_boundary_gets_no_instructions(self):
        import quest_runner as qr
        goals.put_instructions(self.g, 'Private rule.', 'arthur', 'set')
        path = os.path.join(goals.goals_dir(), self.g, 'goal.json')
        goal = rjson(path)
        goal['vendors'] = ['codex']
        pathlib.Path(path).write_text(json.dumps(goal))
        out = qr.build_prompt(self.task, {**self.st, 'built_by': ['claude', 'sonnet']})
        self.assertNotIn('Private rule.', out)
        st = {**self.st, 'step': 'build', 'refresh_fix_crew': ['claude', 'sonnet']}
        with patch.object(qr, '_widen_held', return_value=None), patch.object(qr, 'launch') as launch, \
                patch.object(qr, 'park', side_effect=lambda s, why, now=None, **k: {'parked': why}) as park:
            res = qr._launch_build(st, self.task, {}, now=NOW)
        launch.assert_not_called()                                      # the vendor fixed for the fix round is now excluded: park, do not dispatch
        self.assertIn('goal_vendor_not_allowed', res['parked'])
        park.assert_called_once()

    def test_resumed_close_with_new_revision_appends_ledger(self):
        import quest_ledger as ql
        sd = os.path.join(self.tmp, 'state')
        a, b = {'goal': self.g, 'revision': 'a' * 12}, {'goal': self.g, 'revision': 'b' * 12}
        ql.record_close('q1', NOW, NOW + 100, state_dir=sd, now=NOW + 100, extra={'goal_instructions': a})
        ql.record_close('q1', NOW, NOW + 100, state_dir=sd, now=NOW + 100, extra={'goal_instructions': a})
        led = ql.record_close('q1', NOW, NOW + 900, state_dir=sd, now=NOW + 900, extra={'goal_instructions': b})
        ev = [json.loads(l)['ledger'] for l in pathlib.Path(sd, 'quest-events.jsonl').read_text().splitlines()]
        self.assertEqual([e['goal_instructions']['revision'] for e in ev], ['a' * 12, 'b' * 12])   # same revision: nothing new; a new one: a record
        self.assertEqual(led['goal_instructions'], b)

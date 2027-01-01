"""Cards that grow out of a goal's quest (children of a heavy one, its fix and replacement children, follow-ups, the fix card of a recheck, the
cards of a plan) stay in that goal and project,
also when only a milestone of the goal lists the quest:
their spend counts in the weekly budget, the goal's switch holds them and its vendor limits apply."""
import _util  # noqa: F401  replaces HOME first
import ast, glob, json, os, shutil, unittest
from unittest import mock

import goals, quest_requests, quest_runner as qr, recheck, requests
import test_quest_runner as T
from steps import plan_kind

WAYS = ('child', 'fix', 'replacement', 'follow-up', 'recheck', 'plan')


class Goal(T.Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(os.path.dirname(self.backlog), 'private'),
                                                       'AVALON_REQUESTS_DIR': os.path.join(os.path.dirname(self.backlog), 'requests')}))
        self.g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(self.g, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')
        self.mom = T.task(grade='heavy', goal=self.g, milestone=0, project='shop')
        self.write([self.mom])

    def write(self, tasks):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': tasks}, f)

    def tasks(self):
        return json.load(open(self.backlog))['tasks']


class Inherited(Goal):
    def test_children_of_a_heavy_quest_stay_in_goal_and_project(self):
        kid = qr.write_children(self.mom, [T.CARD], T.NOW)[0]
        card = next(t for t in self.tasks() if t['id'] == kid)
        self.assertEqual((card.get('goal'), card.get('milestone'), card.get('project')), (self.g, 0, 'shop'))
        rows = [{'request': kid, 'ts': T.NOW, 'to': 'claude', 'usd': 50}]
        out = goals.check_budgets(self.tasks(), T.NOW, rows, lambda r: (r['usd'], 'test'), state_dir=os.path.dirname(self.backlog))
        self.assertEqual([n['spent'] for n in out], [50])                       # the breaker sees what the children spend
        self.assertIsNotNone(goals.hold(card))                                  # and now holds them

    def test_the_goals_vendor_limit_applies_to_children(self):
        goal = goals.read(self.g)['goal']
        goals.write(self.g, 'goal.json', {**goal, 'vendors': ['gemini']}, 'arthur', 'only gemini')
        kid = qr.write_children(self.mom, [T.CARD], T.NOW)[0]
        gid = goals.goal_of(next(t for t in self.tasks() if t['id'] == kid))
        self.assertEqual(goals.vendor_allowed(gid, 'claude'), (False, 'goal_vendor_not_allowed'))

    def test_fix_child_stays_in_goal_and_project(self):
        kid = qr.write_fix_child(self.mom, 'page is empty', 1, T.CFG, T.NOW)
        card = next(t for t in self.tasks() if t['id'] == kid)
        self.assertEqual((card.get('goal'), card.get('milestone'), card.get('project')), (self.g, 0, 'shop'))

    def test_replacement_child_stays_in_goal_and_project(self):
        old = T.task(id='old1', parent=self.mom['id'])
        req = quest_requests._Move.__new__(quest_requests._Move)
        req.tasks, req.now = {self.mom['id']: self.mom, 'old1': old}, T.NOW
        card = req._replacement(self.mom['id'], 'old1', 'again')
        self.assertEqual((card.get('goal'), card.get('milestone'), card.get('project')), (self.g, 0, 'shop'))

    def follow(self, parent):
        st = {'id': 't1', 'merge_sha': 'abc', 'followups': [{'text': 'BLOCKER: docs/demo-mode.md lacks a line (could be a follow-up)', 'files': ['docs/demo-mode.md']}]}
        said = []
        requests.open_followups(st, parent, T.NOW, self.backlog, lambda *a: said.append(a), lambda *a: said.append(a))
        return next((t for t in self.tasks() if t.get('followup_of') == 't1'), said)

    def test_follow_up_card_stays_in_the_goal(self):
        parent = T.task(goal=self.g, milestone=0)
        self.write([parent])
        card = self.follow(parent)
        self.assertEqual((card.get('goal'), card.get('milestone')), (self.g, 0))

    def test_follow_up_is_still_opened_when_the_goal_is_gone(self):
        parent = T.task(goal='gone', milestone=3)
        self.write([parent])
        card = self.follow(parent)
        self.assertEqual((card.get('followup_of'), card.get('goal')), ('t1', None))

    def test_follow_up_keeps_the_goal_when_only_the_milestone_is_gone(self):
        parent = T.task(goal=self.g, milestone=7)
        self.write([parent])
        card = self.follow(parent)
        self.assertEqual((card.get('goal'), card.get('milestone')), (self.g, None))


class Listed(Goal):
    """The same rules for a quest without a goal field: the second milestone lists it by id."""
    def setUp(self):
        super().setUp()
        goals.add_milestone(self.g, {'name': 'Race', 'short': 'race', 'state': 'next', 'needs': [], 'quests': ['listed']}, 'arthur', 'setup')
        self.other = goals.create('Another goal', 'arthur')['id']       # its folder is read before the one of the first goal
        self.listed = T.task(id='listed', grade='heavy')
        self.write([self.listed])

    def grown(self, mom):
        """What each way to grow a card out of mom gives: {way: (goal, milestone, project)}."""
        mom = {**mom, 'children': []}
        self.write([mom])
        kids = {'child': qr.write_children(mom, [T.CARD], T.NOW)[0], 'fix': qr.write_fix_child(mom, 'page is empty', 1, T.CFG, T.NOW)}
        cards = {k: next(t for t in self.tasks() if t['id'] == cid) for k, cid in kids.items()}
        req = quest_requests._Move.__new__(quest_requests._Move)
        req.tasks, req.now = {mom['id']: mom, 'old1': T.task(id='old1', parent=mom['id'])}, T.NOW
        cards['replacement'] = req._replacement(mom['id'], 'old1', 'again')
        self.write([mom])
        st = {'id': mom['id'], 'merge_sha': 'abc', 'followups': [{'text': 'BLOCKER: docs/demo-mode.md lacks a line (could be a follow-up)', 'files': ['docs/demo-mode.md']}]}
        requests.open_followups(st, mom, T.NOW, self.backlog, lambda *a: None, lambda *a: None)
        cards['follow-up'] = next((t for t in self.tasks() if t.get('followup_of') == mom['id']), {'goal': 'not opened'})
        kid = plan_kind.write_cards({'id': mom['id']}, mom, [dict(T.CARD, brief={'what': 'x', 'see': ['y']})], T.NOW)[0]
        cards['plan'] = next(t for t in self.tasks() if t['id'] == kid)
        item, before = {'id': mom['id'], 'merge_sha': 'abc', 'files': ['docs/demo-mode.md'], 'project': mom.get('project')}, [t['id'] for t in self.tasks()]
        recheck._open_card({'cards': []}, {'item': item, 'blockers': ['BLOCKER: x']}, T.NOW)
        cards['recheck'] = next((t for t in self.tasks() if t['id'] not in before), {'goal': 'not opened'})
        shutil.rmtree(os.environ['AVALON_REQUESTS_DIR'], True)          # the next round opens its follow-up and fix card again
        return {k: (c.get('goal'), c.get('milestone'), c.get('project')) for k, c in cards.items()}

    def all_are(self, mom, want):
        self.assertEqual(self.grown(mom), dict.fromkeys(WAYS, want))

    def test_a_listed_quest_passes_on_goal_and_position(self):
        self.all_are(self.listed, (self.g, 1, None))

    def test_a_goal_field_without_milestone_takes_the_position_that_lists_it(self):
        self.all_are({**self.listed, 'goal': self.g}, (self.g, 1, None))

    def test_what_is_written_on_the_quest_wins(self):
        self.all_are({**self.listed, 'goal': self.g, 'milestone': 0}, (self.g, 0, None))
        self.all_are({**self.listed, 'goal': self.other}, (self.other, None, None))
        goals.patch_settings(self.g, {'project': 'core'}, 'arthur', 'setup')
        self.all_are(self.listed, (self.g, 1, None))                    # the project of the goal is not that of the quest
        got = self.grown({**self.listed, 'project': 'shop'})            # follow-up and recheck are not opened here: there is no repository shop
        self.assertEqual([got[k] for k in ('child', 'fix', 'replacement', 'plan')], [(self.g, 1, 'shop')] * 4)

    def test_a_quest_of_no_goal_passes_on_none(self):
        self.all_are(T.task(id='free', grade='heavy'), (None, None, None))

    def test_what_a_child_of_a_listed_quest_spends_trips_the_budget_and_the_switch_holds_it(self):
        kid = qr.write_children(self.listed, [T.CARD], T.NOW)[0]
        card = next(t for t in self.tasks() if t['id'] == kid)
        self.assertIsNone(goals.hold(card))
        rows = [{'request': kid, 'ts': T.NOW, 'to': 'claude', 'usd': 50}]
        out = goals.check_budgets(self.tasks(), T.NOW, rows, lambda r: (r['usd'], 'test'), state_dir=os.path.dirname(self.backlog))
        self.assertEqual([(n['goal'], n['spent']) for n in out], [(self.g, 50)])
        self.assertEqual(goals.hold(card)[1]['reason'], 'budget')
        goals.set_switch(self.g, True, 'arthur', 'go on')
        self.assertIsNone(goals.hold(card))
        goals.set_switch(self.g, False, 'arthur', 'stop')
        self.assertEqual(goals.hold(card)[1], {'goal': self.g, 'switch': 'goal', 'reason': 'owner'})

    def reordered_before_the_lock(self, module, name, grow):
        """Runs grow(); the owner swaps the two milestones just before module.name takes the lock of the Backlog."""
        real, todo = getattr(module, name), [1]

        def late(*a, **k):
            if todo:
                todo.clear()
                goals.reorder_milestones(self.g, [1, 0], 'arthur', 'swap')
            return real(*a, **k)
        with mock.patch('nightly.BACKLOG', self.backlog), mock.patch.object(module, name, late):
            grow()
        self.assertEqual(todo, [])
        self.assertEqual([m['short'] for m in goals.milestones_of(self.g)], ['race', 'base'])

    def test_a_new_order_while_a_follow_up_is_opened_does_not_move_it_to_another_milestone(self):
        for own in ({}, {'goal': self.g, 'milestone': 1}):              # listed by the milestone, or written on the quest
            with self.subTest(own):
                mom = {**self.listed, **own}
                self.write([mom])
                st = {'id': 'listed', 'merge_sha': 'abc', 'followups': [{'text': 'BLOCKER: docs/demo-mode.md lacks a line (could be a follow-up)', 'files': ['docs/demo-mode.md']}]}
                self.reordered_before_the_lock(requests, '_backlog', lambda: requests.open_followups(
                    st, dict(mom), T.NOW, self.backlog, lambda *a: None, lambda *a: None))
                card = next(t for t in self.tasks() if t.get('followup_of') == 'listed')
                self.assertEqual((card.get('goal'), card.get('milestone')), (self.g, 0))
                goals.reorder_milestones(self.g, [1, 0], 'arthur', 'back')
                shutil.rmtree(os.environ['AVALON_REQUESTS_DIR'], True)

    def test_a_new_order_while_a_child_is_replaced_does_not_move_it_to_another_milestone(self):
        for own in ({}, {'goal': self.g, 'milestone': 1}):
            with self.subTest(own):
                mom, old = {**self.listed, **own, 'children': ['old1']}, T.task(id='old1', parent='listed')
                self.write([mom, old])
                req = quest_requests._Move({'quests': []}, T.CFG, {'listed': dict(mom), 'old1': old}, set(), T.NOW, self.backlog)
                new = req._replacement('listed', 'old1', 'again')
                self.assertEqual(new['milestone'], 1)
                self.reordered_before_the_lock(quest_requests, '_edit', lambda: req.apply({new['id']: new}))
                card = next(t for t in self.tasks() if t.get('replaces') == 'old1')
                self.assertEqual((card.get('goal'), card.get('milestone')), (self.g, 0))
                self.assertEqual(req.tasks[new['id']]['milestone'], 0)  # the rest of the tick sees the same
                goals.reorder_milestones(self.g, [1, 0], 'arthur', 'back')

    def broken(self, gid, name, text):
        with open(os.path.join(goals.goals_dir(), gid, name), 'w') as f:
            f.write(text)

    def test_a_broken_folder_never_stops_a_card(self):
        bad = ('', '[]', '{"milestones": null}', '{"milestones": {}}', '{"milestones": [1, null, {"quests": null}, {"quests": "listed"}]}')
        for text in bad:                                                # another goal is broken: the right one is still found
            with self.subTest(other=text):
                self.broken(self.other, 'milestones.json', text)
                self.all_are(self.listed, (self.g, 1, None))
        for text in bad:                                                # its own goal: the field stays, a list that cannot be read gives none
            with self.subTest(own=text):
                self.broken(self.g, 'milestones.json', text)
                self.all_are(self.listed, (None, None, None))
                self.all_are({**self.listed, 'goal': self.g}, (self.g, None, None))
        self.broken(self.other, 'goal.json', '{"id": ')
        self.broken(self.g, 'goal.json', '[]')
        self.all_are(self.listed, (None, None, None))
        shutil.rmtree(goals.goals_dir())
        self.all_are(self.listed, (None, None, None))


# Every function in orchestration that opens a card. One that opens it from another card names the way of Listed.grown that tries it.
FROM_A_CARD = {'quest_runner.py:write_children': 'child', 'quest_runner.py:write_fix_child': 'fix', 'quest_requests.py:_replacement': 'replacement',
               'requests.py:open_followups': 'follow-up', 'recheck.py:_fix_card': 'recheck', 'steps/plan_kind.py:write_cards': 'plan'}
NOT_FROM_A_CARD = {
    'quest_requests.py:child_card': 'the shape that write_fix_child and _replacement fill',
    'requests.py:_backlog': 'writes what submit was given', 'avalon_cli.py:apply': 'a card from the command line or a file',
    'goals_plan.py:open_draft': 'a draft of the goal itself, with its goal', 'goals_plan.py:_append': 'the planning card of a goal, with its goal',
    'heal.py:open_fix_card': 'from an incident', 'heal.py:backlog_add': 'from an incident', 'clock_shift.py:open_cards': 'from a nightly test run',
    'steps/merge_verify.py:open_test_card': 'tests of main that fail without the change of the card that met them: one card for all who meet them'}


def openers(source):
    """Functions that write a new card (a dict with an id and status todo) or hand one over (submit, submit_draft, child_card)."""
    found = set()

    def visit(node, name):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        fields = {}
        if isinstance(node, ast.Dict):
            fields = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
        elif isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', '')
            fields = {k.arg: k.value for k in node.keywords}
            if called in ('submit_draft', 'child_card') or called == 'submit' and ({'title', 'done_when', 'allowed_paths', None} & set(fields) or len(node.args) > 2):
                found.add(name)
        if 'id' in fields and getattr(fields.get('status'), 'value', None) == 'todo':
            found.add(name)
        for child in ast.iter_child_nodes(node):
            visit(child, name)
    visit(ast.parse(source), '<module>')
    return found


class EveryPlace(unittest.TestCase):
    def test_each_place_that_opens_a_card_from_a_card_is_tried(self):
        """A new one is added to a list above; in FROM_A_CARD, Listed tries it with a quest that has a goal, one that is only listed, and broken goals."""
        root, found = f'{_util.CORE}/orchestration', set()
        for path in glob.glob(f'{root}/**/*.py', recursive=True):
            rel = os.path.relpath(path, root)
            if not rel.startswith('tests/'):
                with open(path, encoding='utf-8') as f:
                    found |= {f'{rel}:{name}' for name in openers(f.read())}
        known = {**FROM_A_CARD, **NOT_FROM_A_CARD}
        self.assertEqual(found, {k for k in known if os.path.exists(f'{root}/{k.split(":")[0]}')})
        self.assertEqual(sorted(FROM_A_CARD.values()), sorted(WAYS))

    def test_the_search_finds_each_way_to_open_a_card(self):
        for body in ("tasks.append({'id': 1, 'status': 'todo'})", "tasks.append(dict(id=1, status='todo'))", "requests.submit('r', 't', 'n', 'me')",
                     'requests.submit(**card)', "submit(rid, title='t')", 'api_tokens.submit_draft(t, p, **d)', 'child_card(mom, 1)'):
            self.assertEqual(openers(f'def f():\n    {body}'), {'f'}, body)
        self.assertEqual(openers("def f():\n    pool.submit(run, x)\n    return {'id': 1, 'status': 'done'}"), set())


if __name__ == '__main__':
    unittest.main()

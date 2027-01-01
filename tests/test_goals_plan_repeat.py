"""A goal never plans the same work twice: what already waits for the owner, and cards outside every milestone, are shown to the planner and refused a second time."""
import _util  # noqa: F401  replaces HOME first
import json, os, pathlib, re, unittest
from unittest.mock import patch

import goals, goals_plan as gp, language, requests
import test_goals_plan as P
from steps import goal_plan as goal_steps

D, M, NOW, Q = P.D, P.M, P.NOW, P.Q


class PlanRepeat(unittest.TestCase):
    def setUp(self):
        P.GoalsPlanTest.setUp(self)
        self.g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(self.g, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')

    def run_plan(self, i=0, **k):
        plan = {'questions': [Q], 'drafts': [{**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}], 'milestones': [M], **k}
        return gp.record(self.g, plan, 'manual', {}, 0, 'planner', 'x', now=NOW + i, backlog=self.backlog)

    def test_a_second_run_does_not_leave_the_same_items_waiting_again(self):
        self.run_plan()
        second = self.run_plan(60, questions=[{**Q, 'text': ' which  day works?'}])
        self.assertEqual([w['type'] for w in gp.waiting(self.g)], ['question', 'draft', 'milestone'])
        self.assertEqual(second['proposed'], [])
        self.assertEqual({d['type'] for d in second['dropped']}, {'question', 'draft', 'milestone'})
        self.assertTrue(all('already waits' in d['reason'] for d in second['dropped']), second['dropped'])

    def test_the_owner_cannot_open_the_same_work_twice(self):
        self.run_plan()
        self.run_plan(60)
        cards = [gp.open_draft(self.g, w['id'], 'arthur', 'go', backlog=self.backlog, state_dir=os.path.join(self.tmp, 'requests'))
                 for w in gp.waiting(self.g) if w['type'] == 'draft']
        self.assertEqual(len(cards), 1)

    def test_a_milestone_that_exists_is_not_added_again(self):
        run = self.run_plan(milestones=[{'action': 'add', 'name': 'base', 'short': 'b', 'reason': 'r'}])
        self.assertIn('already is a milestone', run['dropped'][0]['reason'])

    def test_the_planner_sees_waiting_items_and_cards_without_a_milestone(self):
        self.run_plan()
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [
            {'id': 'aaaa1111', 'title': 'Draw the route map', 'status': 'done', 'goal': self.g},
            {'id': 'bbbb2222', 'title': 'Unrelated', 'status': 'done'}]}))
        text = '\n'.join(goal_steps.inputs(self.g, self.backlog).values())
        self.assertIn('Draw the route map [done]', text)
        self.assertIn('Buy shoes', text)
        self.assertIn('Which day works?', text)
        self.assertNotIn('Unrelated', text)

    def raw(self, name, change):
        path = pathlib.Path(goals.goals_dir(), self.g, name)
        path.write_text(json.dumps({**json.loads(path.read_text()), **change}))

    def test_each_card_in_the_input_carries_its_id_also_when_the_list_is_too_long(self):
        ids = [f'{i:016x}' for i in range(100, 700)]
        tasks = [{'id': q, 'title': f'Run number {i} around the lake', 'status': 'done', 'goal': self.g, **({} if i % 2 else {'milestone': 0})} for i, q in enumerate(ids)]
        for n in (4, 600):
            with self.subTest(n):
                pathlib.Path(self.backlog).write_text(json.dumps({'tasks': tasks[-n:]}))
                text = goal_steps.inputs(self.g, self.backlog)['milestones']
                shown = re.findall(r'(?:- |cards: |, )(\S+) Run number (\d+) around the lake \[done\]', text)
                self.assertEqual([ids[int(i)] for _, i in shown], [q for q, _ in shown])
                self.assertEqual(len(shown), text.count('Run '))        # no card without an id, none cut in two
                self.assertTrue({'598', '599'} <= {i for _, i in shown})
                self.assertEqual(text.count('older left out'), 0 if n == 4 else 2)
                line, rest = text.split('Cards without')
                self.assertLessEqual(goals.tokens(line.splitlines()[1]), goals.LIMITS['summary'])
                self.assertLessEqual(goals.tokens('Cards without' + rest), goals.LIMITS['background'])

    def memory(self, notes=0, decided=0, not_doing=0, size=60, **limits):
        entry = lambda kind, i: {'title': f'{kind}{i}.', 'words': 'word ' * size, 'date': 'd', 'source': 's'}  # noqa: E731
        self.raw('goal.json', {'limits': {**goals.LIMITS, **limits}})
        self.raw('memory.json', {'summaries': [{'topic': f'n{i}.', 'text': 'note ' * size} for i in range(notes)],
                                 'decided': [entry('d', i) for i in range(decided)], 'not_doing': [entry('x', i) for i in range(not_doing)]})
        text = goal_steps.inputs(self.g, self.backlog)['memory']
        self.assertLessEqual(goals.tokens(text), {**goals.LIMITS, **limits}['background'])
        return text, {k: [int(i) for i in re.findall(rf'^- .*?\b{k}(\d+)\.', text, re.M)] for k in 'ndx'}

    def test_too_many_decisions_leave_out_the_oldest_and_say_so(self):
        text, got = self.memory(notes=2, decided=60, not_doing=5)
        self.assertEqual((got['n'], got['x']), ([0, 1], [0, 1, 2, 3, 4]))
        self.assertEqual(got['d'], [*range(got['d'][0], 60)])
        self.assertGreater(len(got['d']), 20)
        self.assertEqual(text.splitlines()[0], f'(left out for lack of room: {got["d"][0]} older decisions)')

    def test_long_notes_do_not_push_out_the_newest_decisions(self):
        text, got = self.memory(notes=40, decided=30, not_doing=5)
        self.assertEqual((got['x'], got['d'][-1], got['n'][-1]), ([0, 1, 2, 3, 4], 29, 39))
        self.assertGreater(len(got['d']), 5)
        self.assertEqual(text.splitlines()[0], f'(left out for lack of room: {got["d"][0]} older decisions, {got["n"][0]} older notes)')

    def test_what_is_ruled_out_goes_last(self):
        self.assertEqual(self.memory(notes=3, decided=30, not_doing=35)[1]['x'], [*range(35)])
        got = self.memory(notes=3, decided=30, not_doing=60)[1]
        self.assertEqual((got['n'], got['d'], got['x']), ([], [29], [*range(60)]))      # shortened, none left out
        got = self.memory(decided=2, not_doing=2, size=1500, background=1000, summary=2000)[1]
        self.assertEqual((got['d'], got['x']), ([1], [0, 1]))           # one entry alone is longer than the limit
        text, got = self.memory(decided=2, not_doing=300)               # too many for even a short line each
        self.assertEqual((got['d'], got['x']), ([1], [*range(got['x'][0], 300)]))
        self.assertGreater(len(got['x']), 100)
        self.assertEqual(text.splitlines()[0], f'(left out for lack of room: 1 older decisions, {got["x"][0]} older entries of not doing)')

    def test_a_long_newest_decision_is_shortened_before_anything_ruled_out_goes(self):
        long = {'title': 'd0.', 'words': 'word ' * 1000, 'date': 'd', 'source': 's'}
        ruled = [{**long, 'title': f'x{i}.', 'words': 'never on a Sunday'} for i in range(2)]
        text = goal_steps.memory_text({'decided': [long], 'not_doing': ruled}, 2000, 1000)
        rows = text.splitlines()
        self.assertEqual(rows[1:], [f'- not doing: x{i}. — never on a Sunday' for i in range(2)])       # whole
        self.assertTrue(rows[0].startswith('- decided: d0. — word word'))
        self.assertTrue(850 < goals.tokens(text) <= 1000)               # the decision gets the room that is left

    def test_nothing_is_left_out_or_said_when_all_fits(self):
        text, got = self.memory(notes=2, decided=3, not_doing=1)
        self.assertEqual((got, len(text.splitlines())), ({'n': [0, 1], 'd': [0, 1, 2], 'x': [0]}, 6))

    def test_the_prompt_says_how_to_name_a_card_and_what_no_draft_may_touch(self):
        lists = [*requests.API_NEVER, *requests.API_NEVER_FILES, *requests.API_NEVER_NAMES]
        for work, word in (('en', 'copied exactly'), ('zh-TW', '照抄'), ('zh-CN', '照抄'), ('ja', 'copied exactly')):
            with self.subTest(work), patch.object(language, 'work_language', return_value=work):
                text = goal_steps.plan_prompt({'id': 'p1', 'goal': self.g, 'kind': 'goal-plan'}, {'id': 'p1', 'round': 1})
                self.assertIn('draft:N', text)
                self.assertIn(word, text)
                self.assertEqual([p for p in lists if p not in text], [])

    def test_the_prompt_and_the_check_read_the_same_list(self):
        with patch.object(requests, 'API_NEVER', ('garden/shed',)), patch.object(requests, 'API_NEVER_FILES', ('gate.sh',)), \
                patch.object(requests, 'API_NEVER_NAMES', ('*Moat*',)):
            text = goal_steps.plan_prompt({'id': 'p1', 'goal': self.g, 'kind': 'goal-plan'}, {'id': 'p1', 'round': 1})
            for p in ('garden/shed', 'gate.sh', '*Moat*'):
                self.assertIn(p, text)
            self.assertNotIn('quest_runner.py', text)
            self.assertEqual([requests.api_never(p) for p in ('garden', 'garden/shed/a', 'gate.sh', 'old/my-moat.md', 'gate.sh.md', 'orchestration/heal.py')],
                             [True, True, True, True, False, False])

    def test_the_names_refused_before_are_refused_now(self):
        for p in ('.env', 'a/.ENV.local', '.git/config', '.github', '.gitlab-ci.yml', 'x/.claude/a', 'policies/a.md', 'docs/settings/goals.md', 'AGENTS.md', 'AGENTS-BASE.md',
                  'claude.md', 'GEMINI.md', 'a/my-secrets.txt', 'credentials', 'tls/site.pem', 'site.KEY'):
            self.assertTrue(requests.api_never(p), p)
        for p in ('a/environment.py', 'git', 'docs/agents.html', 'setting', 'keys.py', 'pem', 'a.gitlab-ci.yml'):
            self.assertFalse(requests.api_never(p), p)


if __name__ == '__main__':
    unittest.main()

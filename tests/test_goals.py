"""goals: created from one sentence, refused by the schema, one write = one commit (who: why), undone when the commit fails, documented fields."""
import _util
import os, shutil, subprocess, tempfile, unittest
from unittest.mock import patch

import config_store as cs
import context_budget
import goals
from test_settings_schema import ROOT, doc_names, schema_names, section


def log(root):
    return subprocess.run(['git', '-C', root, 'log', '--format=%s'], capture_output=True, text=True).stdout.split('\n')[:-1]


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class GoalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'private')
        p = patch.dict(os.environ, {'AVALON_PRIVATE': self.root})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_create_from_one_sentence(self):
        g = goals.create('Learn to cook ten dinners!', 'arthur')
        self.assertEqual(g['id'], 'learn-to-cook-ten-dinners')
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, 'goals', g['id']))), sorted(goals.FILES))
        self.assertEqual((g['approval'], g['on'], g['automation']), ('guarded', True, {'batch': True, 'sched': False, 'every': 'week'}))
        self.assertEqual(g['limits'], {'background': 3000, 'instructions': 800, 'file_list': 2000, 'summary': 400,
                                       'per_talk': 6000, 'files_per_quest': 3, 'talk_idle_minutes': 30})
        self.assertEqual((g['data_boundary'], g['conversation']), (['This host.', 'Every vendor you use.'], 'ready'))
        r = goals.read(g['id'])
        self.assertEqual((r['goal'], r['milestones'], r['instructions']), (g, [], ''))
        self.assertEqual(r['memory'], {'background': '', 'summaries': [], 'files': []})
        self.assertEqual(goals.create('learn to cook ten dinners', 'arthur')['id'], 'learn-to-cook-ten-dinners-2')
        self.assertEqual(goals.create('學做菜', 'arthur')['id'], 'goal')
        self.assertEqual([x['id'] for x in goals.list()], ['goal', 'learn-to-cook-ten-dinners', 'learn-to-cook-ten-dinners-2'])
        self.assertEqual(log(self.root)[0], 'arthur: create goal goal')
        self.assertRaises(KeyError, goals.read, 'missing'), self.assertRaises(ValueError, goals.create, '  ', 'arthur')

    def test_schema_and_limits_refuse_with_field_errors(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        before = log(self.root)
        bad = dict(goals.read(gid)['goal'], approval='yolo')
        with self.assertRaises(cs.SettingsError) as e:
            goals.write(gid, 'goal.json', bad, 'arthur', 'typo')
        self.assertEqual(e.exception.errors[0]['path'], 'approval')
        with self.assertRaises(cs.SettingsError) as e:
            goals.write(gid, 'memory.json', {'background': '', 'summaries': [{'topic': 't', 'text': 'x' * 1601}], 'files': []}, 'a', 'b')
        self.assertEqual(e.exception.errors[0]['path'], 'summaries[0].text')
        self.assertRaises(cs.SettingsError, goals.write, gid, 'instructions.md', 'x' * 3201, 'a', 'big original')
        self.assertEqual((goals.read(gid)['goal']['approval'], goals.read(gid)['instructions']), ('guarded', ''))
        self.assertEqual(log(self.root), before)

    def test_limit_ranges_steps_and_budget(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        self.assertEqual(goals.read(gid)['goal']['weekly_budget'], 2)
        before = log(self.root)
        for change, path in [({'limits': {'background': 500}}, 'limits.background'),
                             ({'limits': {'background': 1250}}, 'limits.background'),
                             ({'limits': {'instructions': 3100}}, 'limits.instructions'),
                             ({'limits': {'file_list': 750}}, 'limits.file_list'),
                             ({'limits': {'summary': 150}}, 'limits.summary'),
                             ({'limits': {'per_talk': 41000}}, 'limits.per_talk'),
                             ({'limits': {'files_per_quest': 11}}, 'limits.files_per_quest'),
                             ({'limits': {'talk_idle_minutes': 1445}}, 'limits.talk_idle_minutes'),
                             ({'limits': {'talk_idle_minutes': 33}}, 'limits.talk_idle_minutes'),
                             ({'weekly_budget': 1}, 'weekly_budget'), ({'weekly_budget': 61}, 'weekly_budget'),
                             ({'weekly_budget': None}, 'weekly_budget'), ({'conversation': 'busy'}, 'conversation')]:
            with self.assertRaises(cs.SettingsError, msg=change) as e:
                goals.patch_settings(gid, change, 'arthur', 'try')
            self.assertEqual(e.exception.errors[0]['path'], path, change)
        self.assertEqual(self._err(gid, {'limits': {'background': 1250}})[0]['message'],
                         'limits.background = 1250 is outside 1000-20000 in steps of 500')
        self.assertEqual(log(self.root), before)
        new = {'name': 'Marathon', 'on': False, 'approval': 'manual', 'automation': {'sched': True}, 'weekly_budget': 60,
               'relations': [{'goal': 'health', 'kind': 'part_of'}], 'data_boundary': ['This host.'],
               'limits': {'background': 20000, 'instructions': 300, 'file_list': 500, 'summary': 2000,
                          'per_talk': 1000, 'files_per_quest': 0, 'talk_idle_minutes': 45}}
        self.assertTrue(goals.patch_settings(gid, new, 'arthur', 'tune'))
        g = goals.read(gid)['goal']
        self.assertEqual((g['limits'], g['automation']['sched'], g['automation']['every'], g['weekly_budget']),
                         (new['limits'], True, 'week', 60))
        self.assertEqual(log(self.root)[0], 'arthur: tune')

    def _err(self, gid, change):
        with self.assertRaises(cs.SettingsError) as e:
            goals.patch_settings(gid, change, 'a', 'b')
        return e.exception.errors

    def test_token_limits_refuse_writes_and_lowering(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        self.assertTrue(goals.put_instructions(gid, '跑' * 800, 'arthur', 'fits'))
        before = log(self.root)
        with self.assertRaises(cs.SettingsError) as e:
            goals.put_instructions(gid, '跑' * 801, 'arthur', 'too long')
        err = e.exception.errors[0]
        self.assertEqual(err['path'], 'instructions')
        self.assertEqual(err['message'], 'instructions is 801 tokens, over limits.instructions = 800')
        self.assertIn('raise limits.instructions', err['hint'])
        mem = {'background': '字' * 3001, 'summaries': [], 'files': []}
        self.assertEqual(self._write_err(gid, 'memory.json', mem)['path'], 'background')
        mem = {'background': '', 'summaries': [], 'files': [{'path': '檔' * 2100}]}
        self.assertIn('over limits.file_list = 2000', self._write_err(gid, 'memory.json', mem)['message'])
        err = self._err(gid, {'limits': {'instructions': 700}})[0]
        self.assertEqual(err['message'], 'instructions is 800 tokens, over limits.instructions = 700')
        self.assertEqual(goals.read(gid)['goal']['limits']['instructions'], 800)
        self.assertEqual(log(self.root), before)

    def _write_err(self, gid, name, obj):
        with self.assertRaises(cs.SettingsError) as e:
            goals.write(gid, name, obj, 'a', 'b')
        return e.exception.errors[0]

    def test_estimator_is_the_single_path(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        seen = []
        with patch.object(context_budget, 'estimate_tokens', side_effect=lambda t: seen.append(t) or 10 ** 6):
            self.assertRaises(cs.SettingsError, goals.put_instructions, gid, 'hi', 'a', 'b')
            mem = {'background': 'bg', 'summaries': [], 'files': [{'path': 'p'}]}
            self.assertEqual(self._write_err(gid, 'memory.json', mem)['path'], 'background')
        self.assertEqual(seen[:2], ['hi', 'bg'])
        self.assertIn('[{"path": "p"}]', seen)
        self.assertEqual(goals.read(gid)['instructions'], '')

    def test_each_write_is_one_commit_with_who_and_why(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        ms = {'milestones': [{'name': 'Run 10 km', 'short': '10 km', 'state': 'now', 'needs': []}]}
        self.assertTrue(goals.write(gid, 'milestones.json', ms, 'planner', 'first step'))
        self.assertFalse(goals.write(gid, 'milestones.json', ms, 'planner', 'same again'))
        self.assertTrue(goals.write(gid, 'instructions.md', 'Mornings only.\n', 'arthur', 'set instructions'))
        self.assertEqual(log(self.root), ['arthur: set instructions', 'planner: first step', 'arthur: create goal run-a-marathon'])
        files = subprocess.run(['git', '-C', self.root, 'show', '--name-only', '--format=', 'HEAD~1'],
                               capture_output=True, text=True).stdout.split()
        self.assertEqual(files, [f'goals/{gid}/milestones.json'])
        self.assertEqual(goals.read(gid)['milestones'], ms['milestones'])

    def _ms_err(self, fn, *a):
        with self.assertRaises(cs.SettingsError) as e:
            fn(*a, 'a', 'b')
        return e.exception.errors

    def test_milestones_add_edit_reorder(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        m = lambda n, needs=(): {'name': f'Step {n}', 'short': n, 'state': 'later', 'needs': list(needs)}
        self.assertEqual([goals.add_milestone(gid, m('a'), 'planner', 'add a'),
                          goals.add_milestone(gid, m('b', [0]), 'planner', 'add b'),
                          goals.add_milestone(gid, m('c', [0, 1]), 'planner', 'add c')], [0, 1, 2])
        self.assertTrue(goals.edit_milestone(gid, 0, {'state': 'now'}, 'arthur', 'started'))
        self.assertTrue(goals.reorder_milestones(gid, [2, 0, 1], 'arthur', 'c first'))
        self.assertEqual(log(self.root)[:5], ['arthur: c first', 'arthur: started', 'planner: add c', 'planner: add b', 'planner: add a'])
        ms = goals.read(gid)['milestones']
        self.assertEqual([(x['short'], x['needs']) for x in ms], [('c', [1, 2]), ('a', []), ('b', [1])])
        self.assertEqual(ms[1]['state'], 'now')
        before = log(self.root)
        self.assertEqual(self._ms_err(goals.edit_milestone, gid, 1, {'state': 'soon'})[0]['path'], 'milestones[1].state')
        self.assertEqual(self._ms_err(goals.edit_milestone, gid, 5, {})[0]['path'], 'index')
        self.assertEqual(self._ms_err(goals.reorder_milestones, gid, [0, 0, 1])[0]['path'], 'order')
        self.assertEqual(log(self.root), before)

    def test_reorder_corrects_other_goals_in_the_same_commit(self):
        run, rest = goals.create('Run', 'a')['id'], goals.create('Rest', 'a')['id']
        m = lambda n, *needs: {'name': n, 'short': n, 'state': 'later', 'needs': [*needs]}  # noqa: E731
        for x in (m('warm-up'), m('race', 'run · 1'), m('party', 1)):
            goals.add_milestone(run, x, 'a', 'b')
        goals.add_milestone(rest, m('sleep', 'run · 2', 'run · 3'), 'a', 'b')
        before = log(self.root)
        with patch.object(cs, '_commit', side_effect=OSError('disk')):
            self.assertRaises(OSError, goals.reorder_milestones, run, [2, 0, 1], 'a', 'fails')
        self.assertEqual(goals.read(rest)['milestones'][0]['needs'], ['run · 2', 'run · 3'])
        goals.reorder_milestones(run, [2, 0, 1], 'a', 'party first')
        self.assertEqual([x['needs'] for x in goals.read(run)['milestones']], [[2], [], ['run · 2']])
        self.assertEqual(goals.read(rest)['milestones'][0]['needs'], ['run · 3', 'run · 1'])
        self.assertEqual(len(log(self.root)), len(before) + 1)

    def test_a_change_with_an_old_rev_is_refused(self):
        gid = goals.create('Run', 'a')['id']
        for n in ('warm-up', 'race', 'party'):
            goals.add_milestone(gid, {'name': n, 'short': n, 'state': 'later', 'needs': []}, 'a', 'b')
        rev = goals.miles_rev(goals._doc(gid))
        goals.reorder_milestones(gid, [1, 0, 2], 'a', 'swap')
        for change in ({'state': 'done'}, {'position': 1}):
            self.assertEqual(self._ms_err(goals.edit_milestone, gid, 0, {**change, 'rev': rev})[0]['path'], 'rev')
        rev = goals.miles_rev(goals._doc(gid))
        self.assertTrue(goals.edit_milestone(gid, 0, {'position': 2, 'rev': rev}, 'a', 'last'))
        self.assertEqual([(x['name'], x['state']) for x in goals.milestones_of(gid)], [('warm-up', 'later'), ('party', 'later'), ('race', 'later')])
        for bad in ({'position': 3}, {'position': True}, {'position': 0, 'state': 'done'}):
            self.assertEqual(self._ms_err(goals.edit_milestone, gid, 0, bad)[0]['path'], 'position')

    def test_twin_milestones_keep_their_own_keys(self):
        gid = goals.create('Run', 'a')['id']
        for _ in range(2):
            goals.add_milestone(gid, {'name': 'Training', 'short': 't', 'state': 'later', 'needs': []}, 'a', 'b')
        keys, rev = goals.miles_keys(goals._doc(gid)), goals.miles_rev(goals._doc(gid))
        goals.reorder_milestones(gid, [1, 0], 'a', 'swap')
        self.assertEqual((len(set(keys)), goals.miles_keys(goals._doc(gid))), (2, keys[::-1]))
        self.assertEqual(self._ms_err(goals.edit_milestone, gid, 0, {'state': 'done', 'rev': rev})[0]['path'], 'rev')
        old = goals._doc(gid)                               # a file from before there were keys gets them with its first change
        goals.write(gid, 'milestones.json', {'milestones': old['milestones']}, 'a', 'old file')
        was = goals.miles_keys(goals._doc(gid))
        goals.reorder_milestones(gid, [1, 0], 'a', 'swap')
        self.assertEqual(goals.miles_keys(goals._doc(gid)), was[::-1])

    def test_milestone_needs_refs_and_cycles(self):
        run = goals.create('Run', 'arthur')['id']
        swim = goals.create('Swim', 'arthur')['id']
        m = lambda *needs: {'name': 'Step', 'short': 's', 'state': 'later', 'needs': list(needs)}
        goals.add_milestone(run, m(), 'a', 'b')
        before = log(self.root)
        err = self._ms_err(goals.add_milestone, run, m(0, 3))[0]
        self.assertEqual((err['path'], err['message']), ('milestones[1].needs[1]', "3 points to milestone 4 of run, which has 2"))
        err = self._ms_err(goals.add_milestone, run, m('nope · 1'))[0]
        self.assertEqual(err['path'], 'milestones[1].needs[0]')
        self.assertIn("goal 'nope'", err['message'])
        self.assertEqual(self._ms_err(goals.add_milestone, run, m('swim · 1'))[0]['path'], 'milestones[1].needs[0]')
        self.assertEqual(self._ms_err(goals.add_milestone, run, m('swim 1'))[0]['path'], 'milestones[1].needs[0]')
        self.assertEqual(self._ms_err(goals.edit_milestone, run, 0, {'needs': [0]})[0]['message'],
                         'needs form a cycle: run · 1 → run · 1')
        goals.add_milestone(run, m(0), 'a', 'b')
        goals.add_milestone(run, m(1), 'a', 'b')
        self.assertEqual(self._ms_err(goals.edit_milestone, run, 0, {'needs': [2]})[0]['message'],
                         'needs form a cycle: run · 1 → run · 3 → run · 2 → run · 1')
        goals.add_milestone(swim, m('run · 3'), 'a', 'b')
        err = self._ms_err(goals.edit_milestone, run, 0, {'needs': ['swim · 1']})[0]
        self.assertEqual(err['message'], 'needs form a cycle: run · 1 → swim · 1 → run · 3 → run · 2 → run · 1')
        self.assertEqual(err['path'], 'milestones[0].needs')
        self.assertEqual(len(goals.read(run)['milestones']), 3)
        self.assertEqual(goals.read(run)['milestones'][0]['needs'], [])
        self.assertEqual(len(log(self.root)), len(before) + 3)

    def test_failed_commit_leaves_no_changed_file(self):
        gid = goals.create('Run a marathon', 'arthur')['id']
        d = os.path.join(self.root, 'goals', gid)
        real = cs._git

        def fail_commit(repo, *a):
            if 'commit' in a:
                raise subprocess.CalledProcessError(1, 'git commit')
            return real(repo, *a)
        with patch.object(cs, '_git', side_effect=fail_commit):
            self.assertRaises(subprocess.CalledProcessError, goals.write, gid, 'instructions.md', 'new', 'a', 'b')
            self.assertRaises(subprocess.CalledProcessError, goals.create, 'Swim a mile', 'arthur')
        self.assertEqual(goals.read(gid)['instructions'], '')
        self.assertFalse(os.path.exists(os.path.join(self.root, 'goals', 'swim-a-mile')))
        self.assertEqual(sorted(os.listdir(d)), sorted(goals.FILES))
        self.assertEqual(subprocess.run(['git', '-C', self.root, 'status', '--porcelain'], capture_output=True, text=True).stdout, '')

    def test_memory_entries_and_undo(self):
        gid = goals.create('Learn to cook ten dinners', 'arthur')['id']
        words = '  Keep it cheap,\n不要加蒜 '
        self.assertEqual(goals.add_memory(gid, 'decided', 'Budget', words, 'talk', 'arthur', 'note budget', date='2026-12-09'), 0)
        self.assertEqual(goals.add_memory(gid, 'not_doing', 'Fish', 'no fish', 'talk', 'arthur', 'skip fish'), 0)
        self.assertEqual(goals.read(gid)['memory']['decided'][0], {'title': 'Budget', 'words': words, 'date': '2026-12-09', 'source': 'talk'})
        self.assertEqual(log(self.root)[0], 'arthur: skip fish')
        t = goals.edit_memory(gid, 'decided', 0, {'title': 'Cheap'}, 'arthur', 'rename')
        self.assertEqual(goals.read(gid)['memory']['decided'][0]['title'], 'Cheap')
        self.assertEqual(log(self.root)[0], 'arthur: rename')
        n = len(log(self.root))
        goals.undo_memory(gid, t, 'arthur', 'undo rename')
        self.assertEqual((goals.read(gid)['memory']['decided'][0]['title'], len(log(self.root))), ('Budget', n + 1))
        r = goals.remove_memory(gid, 'decided', 0, 'arthur', 'drop')
        self.assertEqual(goals.read(gid)['memory']['decided'], [])
        goals.undo_memory(gid, r, 'arthur', 'undo drop')
        self.assertEqual(goals.read(gid)['memory']['decided'][0]['words'], words)
        for bad in (r, 'nope'):
            with self.assertRaises(cs.SettingsError) as e:
                goals.undo_memory(gid, bad, 'arthur', 'again')
            self.assertEqual(e.exception.errors[0]['path'], 'token')
        self.assertEqual(log(self.root)[0], 'arthur: undo drop')

    def test_undo_edit_after_earlier_entry_removed(self):
        gid = goals.create('Learn to cook ten dinners', 'arthur')['id']
        for x in 'ABC':
            goals.add_memory(gid, 'decided', x, 'words-' + x.lower(), 'talk', 'arthur', 'add')
        t = goals.edit_memory(gid, 'decided', 1, {'title': 'B2'}, 'arthur', 'rename')
        goals.remove_memory(gid, 'decided', 0, 'arthur', 'drop')
        goals.undo_memory(gid, t, 'arthur', 'undo rename')
        got = [(m['title'], m['words']) for m in goals.read(gid)['memory']['decided']]
        self.assertEqual(got, [('B', 'words-b'), ('C', 'words-c')])

    def test_docs_match_schemas(self):
        text = open(os.path.join(ROOT, 'docs', 'settings', 'goals.md')).read()
        for kind in ('goal', 'goal-milestones', 'goal-memory'):
            schema = goals._schema(kind)
            page, _, anchor = schema['x-doc'].partition('#')
            self.assertEqual(page, 'docs/settings/goals.md')
            self.assertIn(f'orchestration/schemas/{kind}.jsonschema', text)
            self.assertEqual(doc_names(section(text, anchor)), schema_names(schema), kind)


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class GoalCardsTest(unittest.TestCase):
    """The goal / milestone fields of cards, the arithmetic of progress, and reading live without copies."""
    def setUp(self):
        import json as _json
        from pathlib import Path
        self.json, self.tmp = _json, Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = patch.dict(os.environ, {'AVALON_PRIVATE': str(self.tmp / 'private'), 'AVALON_STATE': str(self.tmp / 'state')})
        p.start()
        self.addCleanup(p.stop)
        self.req = _util.load('g_requests', f'{_util.CORE}/orchestration/requests.py')
        self.backlog = self.tmp / 'tasks.json'
        self.gid = goals.create('Run a marathon', 'arthur')['id']
        for n, st in (('a', 'done'), ('b', 'now'), ('c', 'later')):
            goals.add_milestone(self.gid, {'name': n, 'short': n, 'state': st, 'needs': []}, 'a', 'b')

    def submit(self, rid, **kw):
        return self.req.submit(rid, 'Title', 'note', 'test', state_dir=self.tmp / 'req', backlog_path=self.backlog,
                               allowed_paths=['docs/cli.md'], **kw)

    def card(self, rid, **kw):
        tid = self.submit(rid, **kw)['backlog_id']
        return next(t for t in self.json.loads(self.backlog.read_text())['tasks'] if t['id'] == tid)

    def test_validation_on_cards(self):
        p = self.req.problems
        self.assertEqual(p(goal=self.gid, milestone=2), [])
        self.assertEqual([e['path'] for e in p(goal='nope')], ['goal'])
        self.assertEqual([e['path'] for e in p(goal=self.gid, milestone=3)], ['milestone'])
        self.assertEqual([e['path'] for e in p(goal=self.gid, milestone=True)], ['milestone'])
        self.assertEqual([e['path'] for e in p(milestone=0)], ['milestone'])
        self.assertTrue(all(set(e) == {'path', 'message', 'hint'} for e in p(goal='nope')))
        self.assertRaises(ValueError, self.submit, 'bad1', goal='nope')
        self.assertRaises(ValueError, self.submit, 'bad2', goal=self.gid, milestone=9)
        self.assertFalse(self.backlog.exists())
        c = self.card('ok1', goal=self.gid, milestone=0)
        self.assertEqual((c['goal'], c['milestone']), (self.gid, 0))
        plain = self.card('plain')
        self.assertNotIn('goal', plain), self.assertNotIn('milestone', plain)

    def test_cards_move_with_their_milestone_and_back_when_it_fails(self):
        import nightly
        self.submit('r1', goal=self.gid, milestone=1)
        self.submit('r2', goal=self.gid)
        places = lambda: [t.get('milestone') for t in self.json.loads(self.backlog.read_text())['tasks']]  # noqa: E731
        with patch.object(nightly, 'BACKLOG', str(self.backlog)):
            with patch.object(cs, '_commit', side_effect=OSError('disk')):
                self.assertRaises(OSError, goals.reorder_milestones, self.gid, [1, 0, 2], 'a', 'fails')
            self.assertEqual((places(), [m['name'] for m in goals.milestones_of(self.gid)]), ([1, None], ['a', 'b', 'c']))
            goals.reorder_milestones(self.gid, [1, 0, 2], 'a', 'swap')
        self.assertEqual((places(), [m['name'] for m in goals.milestones_of(self.gid)]), ([0, None], ['b', 'a', 'c']))

    def test_progress_math_live_reads_and_no_copies(self):
        self.submit('r1', goal=self.gid, milestone=1)
        self.submit('r2', goal=self.gid, milestone=1)
        self.submit('r3', goal=self.gid)
        self.submit('r4')
        folder = self.tmp / 'private' / 'goals' / self.gid
        before = {f: (folder / f).read_bytes() for f in os.listdir(folder)}
        pr = goals.progress(self.gid, backlog_path=self.backlog)
        self.assertEqual((pr['done'], pr['total'], pr['waiting']), (1, 3, 0))
        self.assertEqual([len(m['cards']) for m in pr['milestones']], [0, 2, 0])
        self.assertEqual(len(pr['unassigned']), 1)
        ids = [c['id'] for c in pr['milestones'][1]['cards']]
        data = self.json.loads(self.backlog.read_text())
        for t in data['tasks']:
            if t['id'] == ids[0]:
                t['status'] = 'paused'                       # a card changes its status: the next progress shows it
        self.backlog.write_text(self.json.dumps(data))
        runs = self.tmp / 'state' / 'quest-runs'
        runs.mkdir(parents=True)
        (runs / f'{ids[1]}.json').write_text(self.json.dumps({'id': ids[1], 'step': 'confirm'}))
        pr = goals.progress(self.gid, backlog_path=self.backlog)
        self.assertEqual([c['state'] for c in pr['milestones'][1]['cards']], ['paused', 'confirm'])
        self.assertEqual(pr['waiting'], 2)
        (runs / f'{ids[1]}.json').write_text(self.json.dumps({'id': ids[1], 'step': 'deploy'}))
        goals.edit_milestone(self.gid, 1, {'state': 'done'}, 'a', 'b')
        pr = goals.progress(self.gid, backlog_path=self.backlog)
        self.assertEqual((pr['done'], pr['waiting']), (2, 1))
        after = {f: (folder / f).read_bytes() for f in os.listdir(folder)}
        self.assertEqual(set(after), set(before))
        self.assertNotIn(ids[0].encode(), b''.join(after.values()))   # cards are not copied into the goal's folder
        self.assertRaises(KeyError, goals.progress, 'missing', backlog_path=self.backlog)

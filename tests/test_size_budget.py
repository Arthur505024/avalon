"""Limits on file size (orchestration/size_budget.py): this repository passes; off means no check; a ceiling only goes down; no build_outputs."""
import json, os, subprocess, sys, tempfile, unittest, unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'orchestration'))
import size_budget as sb

# test_select runs this file only when a file named here changes, so every file with a ceiling and every file close to max_lines must be listed.
# Otherwise a file over its limit is found only by the full suite after the merge. WatchList fails when one is missing.
WATCHED = ('size-budget-ceilings.json server.py quest_runner.py index.src.html heal.py test_quest_runner.py quest.html '
           'scheduler.py improve.py decide.py talk.src.html reboot.py')
NEAR = 0.8          # a file longer than this share of max_lines must be in WATCHED


def _core():
    with open(os.path.join(ROOT, 'orchestration', 'projects.json')) as f:
        return json.load(f)['core']


class ThisRepo(unittest.TestCase):
    def test_repo_within_budget(self):
        cfg = _core()
        self.assertIsNotNone(sb.budget(cfg), 'this repo turns the size budget on')
        bad = sb.check(ROOT, cfg)
        self.assertEqual(bad, [], '\n'.join(f'{p}: {n} lines, limit {lim} — {why}' for p, n, lim, why in bad))


class WatchList(unittest.TestCase):
    def test_big_files_select_this_test(self):
        cfg = _core()
        b = sb.budget(cfg)
        names = set(sb.load_ceilings(ROOT, b))
        names |= {f for f in sb.tracked(ROOT, cfg) if not f.startswith(('design/', 'docs/'))
                  and sb.lines(os.path.join(ROOT, f)) > b['max_lines'] * NEAR}
        missing = sorted(f for f in names if os.path.basename(f) not in WATCHED.split())
        self.assertEqual(missing, [], 'add these file names to WATCHED in tests/test_size_budget.py')

    def test_selector_picks_this_test(self):
        import test_select
        import _util        # the real repo's map, built once per run and shared with test_test_select
        graph, _ = _util.repo_graph(test_select, ROOT)
        for path in ('hub-web/quest.html', 'orchestration/quest_runner.py', 'hub-web/server.py'):
            sel = test_select.select([('M', path)], graph, ROOT)['selected']
            self.assertTrue(sel == 'ALL' or 'tests/test_size_budget.py' in sel, path)


class Unit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        subprocess.run(['git', 'init', '-q', self.root], check=True)
        self.cfg = {'build_outputs': ['web/out.html'],
                    'size_budget': {'max_lines': 10, 'ceilings_file': 'ceil.json'}}

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, path, n):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write('x\n' * n)
        subprocess.run(['git', '-C', self.root, 'add', path], check=True)

    def ceil(self, data=None):
        p = os.path.join(self.root, 'ceil.json')
        if data is not None:
            with open(p, 'w') as f:
                json.dump(data, f)
        with open(p) as f:
            return json.load(f)

    def test_off_by_default(self):
        self.put('big.py', 50)
        self.assertEqual(sb.check(self.root, {'build_outputs': []}), [])
        self.assertEqual(sb.ratchet(self.root, {}), [])

    def test_new_file_over_limit_refused_with_hint(self):
        self.put('a.py', 11)
        self.put('ok.js', 10)
        self.put('notes.md', 99)                        # not source code: does not count
        bad = sb.check(self.root, self.cfg)
        self.assertEqual([(p, n, lim) for p, n, lim, _ in bad], [('a.py', 11, 10)])
        self.assertIn('put new code in a module', bad[0][3])

    def test_build_outputs_ignored(self):
        self.put('web/out.html', 500)
        self.assertEqual(sb.check(self.root, self.cfg), [])

    def test_growth_over_ceiling_refused(self):
        self.put('big.py', 30)
        self.ceil({'big.py': {'lines': 30, 'reason': 'over at start'}})
        self.assertEqual(sb.check(self.root, self.cfg), [])
        self.put('big.py', 31)
        self.assertEqual([(p, n, lim) for p, n, lim, _ in sb.check(self.root, self.cfg)], [('big.py', 31, 30)])

    def test_ceiling_needs_reason(self):
        self.put('big.py', 30)
        self.ceil({'big.py': {'lines': 40, 'reason': ''}})
        self.assertEqual(len(sb.check(self.root, self.cfg)), 1)

    def test_ratchet_down_and_never_up(self):
        self.put('big.py', 30)
        self.put('gone.py', 20)
        self.ceil({'big.py': {'lines': 40, 'reason': 'start'}, 'gone.py': {'lines': 20, 'reason': 'start'}})
        self.put('gone.py', 9)
        sb.ratchet(self.root, self.cfg)
        c = self.ceil()
        self.assertEqual(c['big.py']['lines'], 30)
        self.assertNotIn('gone.py', c)                 # removed once the file is below the general limit
        self.put('big.py', 35)
        self.assertEqual(sb.ratchet(self.root, self.cfg), [])
        self.assertEqual(self.ceil()['big.py']['lines'], 30)

    def test_inflight_headroom_kept_until_cards_done(self):
        self.put('big.py', 30)
        self.ceil({'big.py': {'lines': 180, 'reason': 'in-flight cards aaaaaaaa bbbbbbbb'}})
        os.makedirs(os.path.join(self.root, 'backlog'))
        tasks = os.path.join(self.root, 'backlog', 'tasks.json')
        with open(tasks, 'w') as f:
            json.dump({'tasks': [{'id': 'aaaaaaaa', 'status': 'done'}, {'id': 'bbbbbbbb', 'status': 'todo'}]}, f)
        sb.ratchet(self.root, self.cfg)
        self.assertEqual(self.ceil()['big.py']['lines'], 180)
        with open(tasks, 'w') as f:
            json.dump({'tasks': [{'id': 'aaaaaaaa', 'status': 'done'}, {'id': 'bbbbbbbb', 'status': 'done'}]}, f)
        sb.ratchet(self.root, self.cfg)
        self.assertEqual(self.ceil()['big.py']['lines'], 30)

    def test_paused_cards_do_not_hold_headroom(self):
        self.put('big.py', 30)
        self.ceil({'big.py': {'lines': 180, 'reason': 'in-flight cards aaaaaaaa bbbbbbbb'}})
        os.makedirs(os.path.join(self.root, 'backlog'))
        with open(os.path.join(self.root, 'backlog', 'tasks.json'), 'w') as f:
            json.dump({'tasks': [{'id': 'aaaaaaaa', 'status': 'done'}, {'id': 'bbbbbbbb', 'status': 'paused'}]}, f)
        self.assertEqual(sb.ratchet(self.root, self.cfg), [('big.py', 180, 30)])

    def test_ratchet_write_is_atomic(self):
        self.put('big.py', 30)
        self.ceil({'_note': 'kept', 'big.py': {'lines': 40, 'reason': 'start'}})
        p = os.path.join(self.root, 'ceil.json')
        before = os.stat(p).st_ino
        real = json.dump
        def dump(obj, f, **kw):                         # another process reads halfway through the write: the old file is still complete
            self.assertEqual(sb.load_ceilings(self.root, self.cfg['size_budget'])['big.py']['lines'], 40)
            real(obj, f, **kw)
        with unittest.mock.patch.object(sb.json, 'dump', dump):
            sb.ratchet(self.root, self.cfg)
        self.assertNotEqual(os.stat(p).st_ino, before)  # the file is replaced, not cut and rewritten in place
        self.assertEqual(self.ceil(), {'_note': 'kept', 'big.py': {'lines': 30, 'reason': 'ratchet: lowered to the current size'}})
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith('.size-budget.')], [])


if __name__ == '__main__':
    unittest.main()

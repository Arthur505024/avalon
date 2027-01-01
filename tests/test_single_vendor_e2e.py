"""One subscription is enough for a complete run: only claude in the settings, fake dispatch, fake quota readings, a one-vendor matrix.
scheduler.tick runs until a card closes: the vendor builds, reviews one level higher in a fresh context (same-vendor), then merge and verify.
The second review by another vendor is off, which one line says; it is neither queued nor an error. No real model is called."""
import _util  # noqa: F401  replaces HOME first
import json, os, re, shutil, subprocess, tempfile, unittest
from unittest import mock

import decide
import model_catalogue
import model_matrix
import paths
import quest_runner as qr
import recheck
import scheduler

BASE = _util.fixture_config('scheduler.json', load=True)
ONE = dict(BASE, wip_live=1, live_grades=['simple', 'dev'], review_vendors=['claude'], vendor_family={},
           crew_default={'simple': ['claude', 'sonnet'], 'dev': ['claude', 'opus'], 'heavy': ['claude', 'opus']},
           ladder={'models': {'claude': ['sonnet', 'opus']}, 'vendors': ['claude'], 'max_diff': {'simple': 200, 'dev': 400}})
ROLES = {'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'}
WT = 'wt-5eed0001'
MERGE = '2226035'
TASK = {'id': 'q1', 'title': 'Add a greeting', 'status': 'todo', 'grade': 'simple', 'priority': 'P1', 'source': 'arthur',
        'brief': {'what': 'a greeting', 'see': ['the greeting shows']},
        'contract': {'done_when': 'greeting shows', 'allowed_paths': ['orchestration/foo.py'], 'max_diff_lines': 50,
                     'verify': 'tests/run.sh', 'not_doing': 'none'}}


class SingleVendor(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(paths.STATE, ignore_errors=True)
        os.makedirs(paths.STATE)
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.backlog = os.path.join(self.d, 'tasks.json')
        json.dump({'tasks': [json.loads(json.dumps(TASK))]}, open(self.backlog, 'w'))
        matrix = os.path.join(self.d, 'model-matrix.json')        # a matrix with one vendor
        json.dump({'grades': {g: {'claude': {'role': r, 'effort': None}} for g, r in
                              (('simple', 'mid'), ('dev', 'strong'), ('heavy', 'strong'))}}, open(matrix, 'w'))
        self.now = 1_800_000_000                                  # 16:00 in Taipei, outside quiet hours
        self.launches = []
        for p in (mock.patch.object(qr, 'Popen', side_effect=self.fake_cli), mock.patch.object(qr, 'run', side_effect=self.fake_run),
                  mock.patch.object(qr.test_sandbox, 'launch_line', _util.plain_launch_line),        # the work copy is made up
                  mock.patch.object(qr, '_alive', return_value=False), mock.patch.object(qr, '_kill'),
                  mock.patch.object(qr, 'BACKLOG', self.backlog), mock.patch.object(scheduler, 'BACKLOG', self.backlog),
                  mock.patch.object(scheduler, 'load_config', return_value=json.loads(json.dumps(ONE))),
                  mock.patch.object(scheduler, 'quota', side_effect=lambda *a: ({'claude': True}, False, self.now - 30)),
                  mock.patch.object(scheduler, 'unmerged_count', return_value=0), mock.patch.object(scheduler, 'git_files', return_value=[]),
                  mock.patch.object(scheduler, 'psi', return_value=0.0), mock.patch.object(scheduler, 'dispatch_running', return_value=[]),
                  mock.patch.object(model_matrix, 'SHIPPED', model_matrix.Path(matrix)),
                  mock.patch.object(model_catalogue, 'resolve', return_value={'vendors': {'claude': {'roles': dict(ROLES)}}, 'note': None})):
            p.start()
            self.addCleanup(p.stop)

    # ---- fake outside world: the dispatch CLI and git ----
    def fake_cli(self, args, **kw):
        sh = args[2]
        log = re.search(r' >(\S+) 2>&1', sh).group(1).strip("'")
        if ' ask ' in sh and '--kind write' in sh:
            out = f'done\n\nworktree:{WT}(路徑 /tmp/{WT},分支 avalon/{WT})\n'
        elif ' ask ' in sh and '--kind review' in sh:
            out = 'looks fine\nVERDICT: ACCEPT\n'
        else:
            out = 'Ran 3 tests\n\nOK\n'
        self.launches.append(sh)
        open(log, 'w').write(out)
        open(log + '.rc', 'w').write('0\n')
        return mock.Mock(pid=_util.NO_PID + len(self.launches))

    def fake_run(self, cmd, **kw):
        if cmd[0] == 'git':
            sub = cmd[3:]
            out = ('orchestration/foo.py\0' if sub[:2] == ['diff', '--name-only'] else
                   '3\t1\torchestration/foo.py' + '\0\n'['-z' not in sub] if sub[:2] == ['diff', '--numstat'] else
                   '+x\n' if sub[0] == 'diff' else 'abc1234\n' if sub[0] == 'rev-parse' else
                   f'{MERGE}\n' if sub[0] == 'log' else '')
            return subprocess.CompletedProcess(cmd, 0, out, '')
        if cmd[1:3] == ['wt', 'merge']:
            return subprocess.CompletedProcess(cmd, 0, '', '')
        raise AssertionError(f'unexpected command {cmd}')

    def roster(self):
        win = lambda name, h: {'name': name, 'used_pct': 10, 'resets_at': self.now + h * 3600, 'checked_at': self.now - 30}
        json.dump({'checked_at': self.now - 30, 'agents': [{'agent': 'claude', 'ready': True,
                   'quota': {'visible': True, 'checked_at': self.now - 30, 'windows': [win('5h', 3), win('week', 72)]}}]},
                  open(os.path.join(paths.STATE, 'roster.json'), 'w'))

    def actions(self):
        p = os.path.join(paths.STATE, 'scheduler-actions.jsonl')
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def drive(self, n=15):
        acts = []
        for _ in range(n):
            self.now += 60
            self.roster()
            acts += scheduler.tick(self.now)
            if any(a.get('action') == 'close' and a.get('id') == 'q1' for a in acts):
                break
        return acts

    # ---- tests ----
    def test_one_vendor_card_closes_done_with_same_vendor_higher_tier_review(self):
        acts = self.drive()
        steps = [(a.get('action'), a.get('step')) for a in acts if a.get('id') == 'q1']
        self.assertIn(('close', 'done'), steps, acts)
        self.assertFalse([a for a in acts if a.get('action') == 'park'], acts)
        build = [s for s in self.launches if '--kind write' in s]
        review = [s for s in self.launches if '--kind review' in s]
        self.assertEqual(len(build), 1)
        self.assertIn('ask claude', build[0])
        self.assertIn('--model sonnet', build[0])
        self.assertEqual(len(review), 1)
        self.assertIn('ask claude --model opus', review[0])                # same vendor, one level higher
        self.assertTrue(any('tests/run.sh' in s and '--kind' not in s for s in self.launches))   # verify on main
        st = json.load(open(os.path.join(qr.state_dir('done'), 'q1.json')))
        self.assertEqual((st['review_fallback'], st['reviewed_by'], st['merge_sha']), ('same-vendor', 'claude', MERGE))
        card = json.load(open(self.backlog))['tasks'][0]
        self.assertEqual(card['status'], 'done')
        self.assertTrue(card['last_run']['summary'].startswith('same-vendor review'))
        # only one vendor: no second review is queued, no error, and the action log has a single line saying that it is off
        self.assertEqual(recheck._load()['items'], [])
        rows = [r for r in self.actions() if r.get('action') == 'recheck']
        self.assertEqual([r['step'] for r in rows], ['off'], rows)
        self.assertIn('only one vendor', rows[0]['reason'])
        self.assertFalse([r for r in self.actions() if 'no other vendor' in (r.get('reason') or '')])

    def test_recheck_with_one_vendor_neither_queues_nor_errors_and_says_so_once(self):
        st = {'id': 'q1', 'review_fallback': 'same-vendor', 'merge_sha': MERGE, 'built_by': ['claude', 'sonnet'], 'reviewed_by': 'claude'}
        self.assertFalse(recheck.enqueue(st, self.now))
        self.assertEqual(recheck._load()['items'], [])
        first = recheck.advance(ONE, {'claude': True}, set(), self.now)
        self.assertEqual([(a['step'], 'only one vendor' in a['reason']) for a in first], [('off', True)])
        self.assertEqual(recheck.advance(ONE, {'claude': True}, set(), self.now + 60), [])     # said only once
        recheck._save(dict(recheck._load(), items=[{'id': 'old', 'merge_sha': MERGE, 'impl': 'claude', 'grade': 'dev'}]))
        self.assertEqual(recheck.advance(ONE, {'claude': True}, set(), self.now + 120), [])    # an old queue is not dispatched, and is no error
        self.assertEqual(self.launches, [])
        two = dict(ONE, review_vendors=['codex', 'claude'], ladder=dict(ONE['ladder'], vendors=['claude', 'codex']))
        self.assertFalse(recheck.single_vendor(two))                     # with several vendors nothing changes

    def test_same_vendor_model_is_one_tier_up_or_same_when_highest(self):
        self.assertEqual(qr._same_vendor_model('claude', 'sonnet', ONE), ['--model', 'opus'])
        self.assertEqual(qr._same_vendor_model('claude', 'opus', ONE), ['--model', 'opus'])

    def test_gates_and_pick_do_not_need_another_vendor(self):
        self.roster()
        self.assertIsNone(scheduler.quota_gate(TASK, ONE, self.now))
        self.assertEqual(qr._crew(TASK, ONE), ('claude', 'sonnet'))
        self.assertEqual(qr._review_vendors({'grade': 'dev'}, ONE), ['claude'])
        self.assertTrue(decide.gate('claude', '5h', 'simple', now=self.now, cfg=ONE).get('ok'))


if __name__ == '__main__':
    unittest.main()

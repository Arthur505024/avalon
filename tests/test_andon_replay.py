import _util  # noqa: F401  isolate HOME
import json, os, shutil, sys, tempfile, unittest

sys.path.insert(0, os.path.join(_util.CORE, 'orchestration', 'sim'))
import andon_replay as ar

NOW = 1_000_000_000
H = 3600


def _stage(step, start_off, sec, rnd=1, outcome='ok', actor='scheduler', summary=''):
    t0 = NOW + int(start_off)
    return {'step': step, 'round': rnd, 'actor': actor, 'started': t0, 'ended': t0 + int(sec), 'seconds': int(sec), 'outcome': outcome, 'summary': summary}


class AndonReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write_repo(self):
        repo = os.path.join(self.tmp, 'repo')
        os.makedirs(os.path.join(repo, 'orchestration'), exist_ok=True)
        os.makedirs(os.path.join(repo, 'tests'), exist_ok=True)
        for rel, body in (('orchestration/alpha.py', 'X = 1\n'), ('orchestration/beta.py', 'Y = 2\n'),
                          ('tests/test_alpha.py', 'import alpha\n'), ('tests/test_beta.py', 'import beta\n')):
            with open(os.path.join(repo, rel), 'w', encoding='utf-8') as f:
                f.write(body)
        return repo

    def test_extract_test_ids_excludes_noise(self):
        log = '\n'.join([
            'FAILED: hit one-hero failed: LockTimeout: lock busy',
            'test slot busy (1/1 in use: wt-1); queue position 2',
            'FAIL: test_lock (test_alpha.A) — LockTimeout: lock busy',
            'FAIL: test_one (test_alpha.A)',
            'ERROR: test_two (test_beta.B.test_two)',
            'ERROR: setUpClass (test_gamma.G)',
            'ERROR: test_broken (unittest.loader._FailedTest)',
            'see tests/test_alpha.py for details',
        ])
        self.assertEqual(ar.extract_test_ids(log), {
            'test_alpha.A.test_one',
            'test_beta.B.test_two',
            'test_gamma.G.setUpClass',
            'test_broken._FailedTest',
        })

    def test_first_pass_yield_splits_step_cause_grade_vendor(self):
        runs = [
            ('done', {'id': 'p1', 'grade': 'simple', 'history': [{'ts': NOW, 'event': 'launch', 'detail': 'claude sonnet'}, {'ts': NOW + 60, 'event': 'done'}]}),
            ('done', {'id': 'ft', 'grade': 'heavy', 'history': [{'ts': NOW, 'event': 'launch', 'detail': 'claude opus'},
                                                                {'ts': NOW + 60, 'event': 'retry', 'step': 'test', 'cause': 'test_fail', 'detail': 'tests failed (1)'},
                                                                {'ts': NOW + 120, 'event': 'launch', 'detail': 'codex gpt'}, {'ts': NOW + 180, 'event': 'done'}]}),
            ('done', {'id': 'fr', 'grade': 'dev', 'history': [{'ts': NOW, 'event': 'launch', 'detail': 'gemini pro'},
                                                              {'ts': NOW + 60, 'event': 'retry', 'step': 'review', 'cause': 'review_reject', 'detail': 'review REJECT'}]}),
            ('done', {'id': 'fs', 'grade': 'heavy', 'history': [{'ts': NOW, 'event': 'launch', 'detail': 'claude opus'},
                                                                {'ts': NOW + 60, 'event': 'escalate', 'step': 'scope', 'detail': 'files outside allowed_paths ["a.py"]'}]}),
            ('parked', {'id': 'fg', 'grade': 'dev', 'history': [{'ts': NOW, 'event': 'launch', 'detail': 'claude opus'},
                                                                {'ts': NOW + 60, 'event': 'park', 'step': 'parked', 'cause': 'guard', 'detail': '寫死數增加: x.py 0 -> 1'}]}),
            ('parked', {'id': 'fm', 'grade': 'simple', 'history': [{'ts': NOW, 'event': 'accepted', 'step': 'merge'},
                                                                   {'ts': NOW + 60, 'event': 'park', 'step': 'parked', 'detail': 'merge failed: conflict in a.py'}]}),
        ]
        ledgers = {'p1': {'equiv_usd_total': 1.25}, 'ft': {'equiv_usd_total': 3.5}}
        # ft escalated to heavy in run, but initial Backlog grade was dev; ft switched to codex on retry, but round-1 vendor was claude
        tasks = {'ft': {'id': 'ft', 'grade': 'dev'}, 'fs': {'id': 'fs', 'grade': 'simple'}}
        fpy = ar.compute_fpy(runs, ledgers, tasks)
        self.assertEqual((fpy['passed'], fpy['total'], fpy['failed']), (1, 6, 5))
        self.assertEqual((fpy['usd_first_pass'], fpy['usd_reworked']), (1.25, 3.5))
        self.assertEqual(fpy['by_step'], {'test': 1, 'review': 1, 'scope': 1, 'guard': 1, 'merge': 1, 'other': 0})
        self.assertEqual(fpy['by_grade']['simple'], {'passed': 1, 'total': 3, 'rate': round(1 / 3, 4)})
        self.assertEqual(fpy['by_grade']['dev'], {'passed': 0, 'total': 3, 'rate': 0.0})
        self.assertEqual(fpy['by_vendor']['claude'], {'passed': 1, 'total': 4, 'rate': 0.25})
        self.assertEqual(fpy['by_vendor']['gemini'], {'passed': 0, 'total': 1, 'rate': 0.0})

    def test_clustering_and_saved_wasted_hours(self):
        repo = self._write_repo()
        sd = os.path.join(self.tmp, 'state')
        done_d, logs_d = os.path.join(sd, 'quest-runs', 'done'), os.path.join(sd, 'quest-runs', 'logs')
        os.makedirs(done_d); os.makedirs(logs_d)

        def wlog(qid, step, rnd, off, text, rc=1):
            p = os.path.join(logs_d, f'{qid}.{step}.r{rnd}.{NOW + int(off)}.log')
            with open(p, 'w', encoding='utf-8') as f:
                f.write(text)
            with open(p + '.rc', 'w', encoding='utf-8') as f:
                f.write(str(rc))

        fail_a = 'FAIL: test_one (test_alpha.A.test_one)\n'
        # q1 (t=0), q2 (t=+1h), q3 (t=+1.5h, verify + verify-rerun collapsed) trigger test_alpha cluster at +1.5h
        runs = {
            'q1': {'files': ['orchestration/alpha.py'], 'stages': [_stage('build', -600, 600), _stage('test', 0, 300, outcome='fail')]},
            'q2': {'files': ['orchestration/alpha.py'], 'stages': [_stage('build', H - 600, 600), _stage('test', H, 300, outcome='fail')]},
            'q3': {'files': ['orchestration/alpha.py'], 'stages': [_stage('build', H, 900), _stage('verify', int(1.5 * H), 300, outcome='fail')]},
            # q4 starts after trigger (+1.8h), touches covered alpha.py, fails test_alpha on r1 (0.5h) -> saved = 0.50h;
            # passing r2 retry (0.25h) is neither counted as avoided rework nor as clean paused work
            'q4': {'files': ['orchestration/alpha.py'], 'stages': [
                _stage('build', int(1.8 * H), 1200), _stage('test', int(1.8 * H) + 1200, 600, outcome='fail'),
                _stage('build', int(2.35 * H), 600, rnd=2), _stage('test', int(2.35 * H) + 600, 300, rnd=2, outcome='ok')]},
            # q5 starts inside 1.0h fix window (+1.9h), touches covered alpha.py, passes (rc=0 log ignored) -> wasted_h = 0.40h
            'q5': {'files': ['orchestration/alpha.py'], 'stages': [_stage('build', int(1.9 * H), 1080), _stage('test', int(1.9 * H) + 1080, 360)]},
            # q6 starts at +1.9h, touches uncovered beta.py & docs -> NOT paused (0h wasted)
            'q6': {'files': ['orchestration/beta.py', 'docs/x.md'], 'stages': [_stage('build', int(1.9 * H), 1800)]},
            # q_fix is the P0 test_fix card itself -> excluded from saved/wasted
            'qf': {'files': ['tests/test_alpha.py'], 'stages': [_stage('build', int(1.6 * H), 1800)]},
            # Two-quest test_beta failure (even with 2 rounds on qb1) must NOT cluster
            'qb1': {'files': ['orchestration/beta.py'], 'stages': [_stage('build', 0, 300), _stage('test', 300, 300, outcome='fail'),
                                                                   _stage('build', 900, 300, rnd=2), _stage('test', 1200, 300, rnd=2, outcome='fail')]},
            'qb2': {'files': ['orchestration/beta.py'], 'stages': [_stage('build', 600, 300), _stage('test', 900, 300, outcome='fail')]},
        }
        for qid, rec in runs.items():
            rec['id'] = qid
            rec['history'] = [{'ts': rec['stages'][0]['started'], 'event': 'launch', 'detail': 'claude opus'},
                              {'ts': rec['stages'][-1]['ended'], 'event': 'done'}]
            with open(os.path.join(done_d, f'{qid}.json'), 'w', encoding='utf-8') as f:
                json.dump(rec, f)
        wlog('q1', 'test', 1, 0, fail_a)
        wlog('q2', 'test', 1, H, fail_a)
        wlog('q3', 'verify', 1, int(1.5 * H), fail_a)
        wlog('q3', 'verify', 1, int(1.5 * H) + 120, fail_a)   # verify-rerun within 15 min collapsed
        wlog('q4', 'test', 1, int(1.8 * H) + 1200, fail_a)
        wlog('q5', 'test', 1, int(1.9 * H) + 1080, fail_a, rc=0)  # rc=0 passing log ignored
        for off in (300, 1200):
            wlog('qb1', 'test', 1 if off == 300 else 2, off, 'FAIL: test_b (test_beta.B)\n')
        wlog('qb2', 'test', 1, 900, 'FAIL: test_b (test_beta.B)\n')

        bl_p = os.path.join(self.tmp, 'tasks.json')
        with open(bl_p, 'w', encoding='utf-8') as f:
            json.dump({'tasks': [{'id': 'qf', 'priority': 'P0', 'grade': 'simple', 'test_fix': 'test_alpha.A.test_one'}]}, f)
        loaded, ledgers, tasks, rdir = ar.load_inputs(sd, backlog_path=bl_p)
        res = ar.analyse(loaded, ledgers, tasks, os.path.join(rdir, 'logs'), repo_root=repo, fix_hours=1.0)
        w2 = res['windows']['2']
        self.assertEqual(len(w2['clusters']), 1)
        c = w2['clusters'][0]
        self.assertEqual((c['test_id'], c['quest_count'], c['failures']), ('test_alpha.A.test_one', 4, 4))
        self.assertEqual((c['saved_h'], c['wasted_h'], c['wasted_span_h']), (0.5, 0.4, 0.4))
        self.assertFalse(w2['gate_under_fifth'])  # 4/7 >= 0.2

    def test_gate_under_one_fifth_recommends_no_andon_and_cli_sample(self):
        repo = self._write_repo()
        sd = os.path.join(self.tmp, 'state')
        done_d = os.path.join(sd, 'quest-runs', 'done')
        os.makedirs(done_d)
        # 3 clustered quests + 17 unclustered test failures = 3/20 (15% < 20%) -> no andon
        for i in range(3):
            qid = f'c{i}'
            with open(os.path.join(done_d, f'{qid}.json'), 'w', encoding='utf-8') as f:
                json.dump({'id': qid, 'files': ['orchestration/alpha.py'],
                           'history': [{'ts': NOW + i * 600, 'event': 'launch', 'detail': 'claude'},
                                       {'ts': NOW + i * 600 + 300, 'event': 'retry', 'step': 'test', 'cause': 'test_fail',
                                        'detail': 'FAIL: test_one (test_alpha.A)'}]}, f)
        for i in range(17):
            qid = f'u{i}'
            with open(os.path.join(done_d, f'{qid}.json'), 'w', encoding='utf-8') as f:
                json.dump({'id': qid, 'files': ['orchestration/beta.py'],
                           'history': [{'ts': NOW + i * 600, 'event': 'launch', 'detail': 'claude'},
                                       {'ts': NOW + i * 600 + 300, 'event': 'retry', 'step': 'test', 'cause': 'test_fail',
                                        'detail': f'FAIL: test_u{i} (test_beta.B)'}]}, f)
        bl_p, out_p = os.path.join(self.tmp, 'tasks.json'), os.path.join(self.tmp, 'out.md')
        with open(bl_p, 'w', encoding='utf-8') as f:
            json.dump({'tasks': []}, f)
        ar.main(['--state', sd, '--backlog', bl_p, '--repo', repo, '--now', str(NOW), '--sample', '--out', out_p])
        with open(out_p, encoding='utf-8') as f:
            txt = f.read()
        self.assertTrue(txt.startswith('SAMPLE: generated from fixtures'))
        self.assertIn("no andon — only 'run the card's selected tests before build'", txt)


if __name__ == '__main__':
    unittest.main()

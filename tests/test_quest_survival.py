"""Filling in the 7-day survival of merged changes: orchestration/quest_survival.py. Temporary git repository and state folder, no real state."""
import _util  # noqa: F401  replaces HOME first
import json, os, subprocess, tempfile, unittest

import quest_survival as qs

DAY = 86400


class Repo:
    def __init__(self, d):
        self.d = d
        self.env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
        self.g('init', '-q', '-b', 'main')

    def g(self, *a, ts=None):
        env = dict(self.env)
        if ts:
            env['GIT_AUTHOR_DATE'] = env['GIT_COMMITTER_DATE'] = f'{ts} +0000'
        r = subprocess.run(['git', '-C', self.d, *a], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def write(self, name, text):
        with open(os.path.join(self.d, name), 'w') as f:
            f.write(text)

    def commit(self, msg, ts):
        self.g('add', '-A')
        self.g('commit', '-q', '-m', msg, ts=ts)
        return self.g('rev-parse', 'HEAD')

    def merge_branch(self, ts, lines):
        self.g('checkout', '-q', '-b', 'feat')
        self.write('f.txt', '\n'.join(lines) + '\n')
        self.commit('feat', ts)
        self.g('checkout', '-q', 'main')
        self.g('merge', '--no-ff', '-q', '-m', 'merge feat', 'feat', ts=ts)
        return self.g('rev-parse', 'HEAD')


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = os.path.join(self.tmp.name, 'repo')
        os.makedirs(d)
        self.repo = Repo(d)
        self.git = qs._git_default(self.repo.d)
        self.t0 = 1_800_000_000
        self.repo.write('base.txt', 'x\n')
        self.repo.commit('base', self.t0 - DAY)

    def tearDown(self):
        self.tmp.cleanup()

    def test_young_card_not_filled(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b', 'c', 'd'])
        self.assertEqual(qs.analyze(sha, self.t0 + 6 * DAY, self.git), ('young', None))

    def test_untouched_survives(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b', 'c', 'd'])
        self.repo.write('other.txt', 'o\n')
        self.repo.commit('later work', self.t0 + 8 * DAY)
        kind, r = qs.analyze(sha, self.t0 + 9 * DAY, self.git)
        self.assertEqual(kind, 'ok')
        self.assertFalse(r['reverted'])
        self.assertEqual((r['rewritten_ratio'], r['survived_7d'], r['lines_added']), (0.0, True, 4))

    def test_rewrite_after_seven_days_is_not_counted(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b', 'c', 'd'])
        self.repo.write('f.txt', 'z\n')
        self.repo.commit('late rewrite', self.t0 + 8 * DAY)
        kind, r = qs.analyze(sha, self.t0 + 9 * DAY, self.git)
        self.assertEqual(r['rewritten_ratio'], 0.0)

    def test_rewritten_within_seven_days(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b', 'c', 'd'])
        self.repo.write('f.txt', 'a\nX\nY\nZ\n')
        self.repo.commit('rewrite', self.t0 + 2 * DAY)
        kind, r = qs.analyze(sha, self.t0 + 9 * DAY, self.git)
        self.assertEqual((r['rewritten_ratio'], r['lines_kept']), (0.75, 1))
        self.assertFalse(r['survived_7d'])                       # 0.75 > 0.5

    def test_reverted(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b'])
        self.repo.g('revert', '--no-edit', '-m', '1', sha, ts=self.t0 + DAY)
        kind, r = qs.analyze(sha, self.t0 + 9 * DAY, self.git)
        self.assertTrue(r['reverted'])
        self.assertFalse(r['survived_7d'])
        self.assertEqual(r['rewritten_ratio'], 1.0)

    def test_unknown_sha_is_not_guessed(self):
        self.assertEqual(qs.analyze('deadbeef', self.t0 + 30 * DAY, self.git)[0], 'unknown')
        self.assertEqual(qs.analyze('not a sha', self.t0, self.git)[0], 'unknown')

    def test_backfill_writes_once_and_skips_others(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b'])
        sd = os.path.join(self.tmp.name, 'state')
        ddir = os.path.join(sd, 'quest-runs', 'done')
        os.makedirs(ddir)
        for qid, st in (('aaaa', {'id': 'aaaa', 'merge_sha': sha}), ('bbbb', {'id': 'bbbb', 'merge_sha': 'deadbeef'}),
                        ('cccc', {'id': 'cccc'})):
            with open(os.path.join(ddir, f'{qid}.json'), 'w') as f:
                json.dump(st, f)
        now = self.t0 + 8 * DAY
        out = qs.backfill(now, sd, self.git, cfg={'max_rewritten': 0.5})
        self.assertEqual((out['filled'], list(out['skipped'])), (['aaaa'], ['bbbb']))
        saved = json.load(open(os.path.join(ddir, 'aaaa.json')))
        self.assertTrue(saved['survival']['survived_7d'])
        self.assertNotIn('survival', json.load(open(os.path.join(ddir, 'cccc.json'))))
        events = [json.loads(x) for x in open(os.path.join(sd, 'quest-events.jsonl'))]
        self.assertEqual([(e['id'], e['field']) for e in events], [('aaaa', 'survival')])
        self.assertEqual(qs.backfill(now, sd, self.git)['filled'], [])    # what is filled in is not done again
        self.assertEqual(len(open(os.path.join(sd, 'quest-events.jsonl')).readlines()), 1)

    def test_dry_run_writes_nothing(self):
        sha = self.repo.merge_branch(self.t0, ['a'])
        sd = os.path.join(self.tmp.name, 'state')
        os.makedirs(os.path.join(sd, 'quest-runs', 'done'))
        p = os.path.join(sd, 'quest-runs', 'done', 'aaaa.json')
        json.dump({'id': 'aaaa', 'merge_sha': sha}, open(p, 'w'))
        self.assertEqual(qs.backfill(self.t0 + 9 * DAY, sd, self.git, dry=True)['filled'], ['aaaa'])
        self.assertNotIn('survival', json.load(open(p)))
        self.assertFalse(os.path.exists(os.path.join(sd, 'quest-events.jsonl')))

    def test_revert_after_day_seven_is_not_counted(self):
        sha = self.repo.merge_branch(self.t0, ['a', 'b'])
        self.repo.g('revert', '--no-edit', '-m', '1', sha, ts=self.t0 + 7 * DAY + 3600)
        kind, r = qs.analyze(sha, self.t0 + 9 * DAY, self.git)
        self.assertEqual((r['reverted'], r['rewritten_ratio'], r['survived_7d']), (False, 0.0, True))

    def test_run_daily_runs_once_a_day(self):
        sd = os.path.join(self.tmp.name, 'state')
        os.makedirs(os.path.join(sd, 'quest-runs', 'done'))
        qs.MAIN, old = self.repo.d, qs.MAIN
        try:
            self.assertEqual(qs.run_daily(self.t0, sd)['filled'], [])
            self.assertIsNone(qs.run_daily(self.t0 + 3600, sd))
            self.assertIsNotNone(qs.run_daily(self.t0 + 25 * 3600, sd))
        finally:
            qs.MAIN = old

    def test_seed_config(self):
        self.assertEqual(qs._cfg({'survival': {'max_rewritten': 0.3}})['max_rewritten'], 0.3)
        self.assertEqual(qs._cfg({'survival': {'max_rewritten': 9}})['max_rewritten'], 0.5)
        self.assertEqual(qs._cfg()['max_rewritten'], 0.5)


if __name__ == '__main__':
    unittest.main()

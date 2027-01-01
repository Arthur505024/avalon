"""The model matrix layers mine/tuned/auto move into the settings repository once, unchanged; then one commit per change, none without."""
import _util  # noqa: F401
import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

import config_store as cs
import environments
import plans
import projects
import model_matrix as mm
import tune


def log(root):
    return subprocess.run(['git', '-C', root, 'log', '--format=%s'], capture_output=True, text=True).stdout.split('\n')[:-1]


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class MatrixMigrationTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = os.path.join(tmp, 'private')
        self.state = Path(tmp) / 'state'
        self.state.mkdir()
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': self.root}))
        self.enterContext(patch.object(mm, 'STATE', self.state))
        self.enterContext(patch.object(mm, '_HOME_STATE', self.state))   # the live state folder: uses the settings repository
        catalogue = {'vendors': {'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'},
                                            'efforts': ['low', 'high']}}, 'note': None}
        self.enterContext(patch.object(mm.model_catalogue, 'resolve', return_value=catalogue))

    def test_migrates_once_preserving_content(self):
        mine = self.state / 'model-matrix.mine.json'
        raw = '{"grades": {"dev": {"claude": {"role": "strongest", "effort": "high"}}}}\n'
        mine.write_text(raw)
        (self.state / 'model-matrix.auto.json').write_text('{"auto": true, "goal": "saver"}')
        self.assertEqual(mm.cell('dev', 'claude')['layer'], 'mine')
        self.assertEqual(Path(cs.path('model-matrix.mine.json')).read_text(), raw)
        self.assertEqual(mm.auto_settings(), {'auto': True, 'goal': 'saver'})
        self.assertEqual(sorted(log(self.root)), ['avalon: migrate model-matrix.auto.json from state dir',
                                                  'avalon: migrate model-matrix.mine.json from state dir'])
        self.assertEqual(mine.read_text(), raw)              # the old file stays, no data is deleted
        mine.write_text('{"grades": {"dev": {"claude": null}}}')
        mm.matrix()
        self.assertEqual(mm.cell('dev', 'claude')['layer'], 'mine')     # after the move, changes of the old file are not read
        self.assertFalse(cs.migrate('model-matrix.mine.json', str(mine)))
        self.assertEqual(len(log(self.root)), 2)

    def test_writes_commit_with_who_and_why(self):
        mm.set_cell('dev', 'claude', 'strong', 'low')
        mm.set_cell('dev', 'claude', 'strong', 'low')       # no change: no commit
        mm.clear_cell('dev', 'claude')
        mm.set_auto(auto=True, goal='quality')
        mm.write_tuned({'simple': {'claude': {'role': 'fast', 'effort': None}}}, 'quality')
        with patch.dict(os.environ, {'AVALON_ACTOR': 'sam'}):
            mm.main(['set', 'simple', 'claude', 'none'])
        self.assertEqual(mm.reset_mine(), 1)
        self.assertEqual(log(self.root)[::-1], [
            'owner: set dev/claude to strong/low',
            'owner: clear dev/claude (was strong/low)',
            'owner: set auto on, goal quality',
            'ai: tune: auto tune (quality): simple/claude=fast',
            'sam via cli: set simple/claude to none',
            'owner: reset mine, cleared 1 cell(s): simple/claude'])
        self.assertEqual(mm.cell('simple', 'claude')['layer'], 'tuned')
        self.assertEqual(sorted(p.name for p in self.state.iterdir() if p.suffix == '.json'), [])

    def test_unreadable_old_file_is_kept_as_is(self):
        (self.state / 'model-matrix.mine.json').write_bytes(b'\xff')
        notes = []
        mm.matrix(notes)
        self.assertEqual(Path(cs.path('model-matrix.mine.json')).read_bytes(), b'\xff')
        self.assertTrue(any('unreadable' in n for n in notes))
        mm.set_cell('dev', 'claude', 'mid')                  # a broken layer counts as empty and can still be written
        self.assertEqual(json.loads(Path(cs.path('model-matrix.mine.json')).read_text())['grades'],
                         {'dev': {'claude': {'role': 'mid', 'effort': None}}})


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class TuneSplitTest(unittest.TestCase):
    """tune: adjustments go into the settings repository (commit "ai: tune", none when only ts differs); stats/history/ts stay in the state file."""
    A = {'agent': 'claude', 'kind': 'write', 'rule': 'cheaper', 'from': 'opus', 'to': 'sonnet', 'basis': 'reviews', 'reason': 'as good'}

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = os.path.join(tmp, 'private')
        self.out = os.path.join(tmp, 'model-tuning.json')
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': self.root}))
        for k, v in (('STATE', tmp), ('_HOME_STATE', tmp), ('OUT', self.out)):
            self.enterContext(patch.object(tune, k, v))
        self.enterContext(patch.object(tune, 'model_stats', return_value={}))
        self.enterContext(patch.object(tune, 'auto_run', return_value=None))
        self.enterContext(patch.object(tune, '_tiers', return_value={'claude': ['opus', 'sonnet']}))
        self.adj = []
        self.enterContext(patch.object(tune, 'derive', side_effect=lambda *a: [dict(x, evidence_ts=a[2]) for x in self.adj]))

    def test_split_noop_and_commit_messages(self):
        self.adj = [self.A]
        tune.run(now=100)
        tune.run(now=100)
        self.assertEqual(log(self.root), ['ai: tune: added cheaper claude/write opus->sonnet (as good)'])
        stored = json.loads(Path(cs.path('model-tuning.json')).read_text())['adjustments']
        self.assertNotIn('ts', stored[0])
        state = json.loads(Path(self.out).read_text())
        self.assertEqual(sorted(state), ['history', 'live', 'stats', 'ts'])
        self.assertEqual([a['to'] for a in tune.load(now=200)], ['sonnet'])
        self.adj = [dict(self.A, reason='still as good')]   # a new record: evidence_ts and reason changed, the rule did not → no commit
        tune.run(now=150)
        tune.run(now=160)
        self.assertEqual(len(log(self.root)), 1)
        self.assertEqual([(a['evidence_ts'], a['reason']) for a in tune.load(now=200)], [(160, 'still as good')])
        self.adj = []
        tune.run(now=300)
        self.assertEqual(log(self.root)[0], 'ai: tune: removed cheaper claude/write opus->sonnet (evidence no longer supports it)')
        self.assertEqual(tune.load(now=300), [])
        self.assertEqual([h['change'] for h in json.loads(Path(self.out).read_text())['history']], ['added', 'removed'])

    def test_migrates_state_adjustments_once(self):
        Path(self.out).write_text(json.dumps({'ts': 1, 'adjustments': [dict(self.A, ts=1, since=1, evidence_ts=100)], 'history': []}))
        self.assertEqual([a['to'] for a in tune.load(now=200)], ['sonnet'])
        self.assertEqual([a['to'] for a in tune.load(now=200)], ['sonnet'])
        self.assertEqual(log(self.root), ['avalon: migrate model-tuning adjustments from state dir'])
        self.adj = [self.A]
        tune.run(now=100)                                   # the same entry with only ts different and since unchanged: no commit
        self.assertEqual(len(log(self.root)), 1)
        self.assertNotIn('adjustments', json.loads(Path(self.out).read_text()))


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class EngineDefaultsTest(unittest.TestCase):
    """plans/projects/environments.json: settings first, engine files as defaults, path= as given; all three move in one commit."""
    FILES = ('plans.json', 'projects.json', 'environments.json')

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.tmp = tmp
        self.root = os.path.join(tmp, 'private')
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': self.root}))
        self.enterContext(patch.object(cs, '_migrated', set()))
        self.engine = {n: Path(cs.ENGINE, n).read_bytes() for n in self.FILES}

    def readers(self):
        return {'plans.json': plans.table, 'projects.json': projects.load, 'environments.json': environments.load}

    def test_migrates_all_three_once_and_engine_untouched(self):
        for read in self.readers().values():
            read()
        self.assertEqual(log(self.root), ['avalon: migrate engine defaults into settings repo'])
        author = subprocess.run(['git', '-C', self.root, 'log', '--format=%an'], capture_output=True, text=True).stdout.split()
        self.assertEqual(author, ['avalon'])
        for n in self.FILES:
            self.assertEqual(Path(cs.path(n)).read_bytes(), self.engine[n])
            self.assertEqual(Path(cs.ENGINE, n).read_bytes(), self.engine[n])
        cs._migrated.clear()                                  # a new process runs it again: already there, so no move and no commit
        self.assertEqual(cs.migrate_all({n: os.path.join(cs.ENGINE, n) for n in self.FILES}, 'again'), [])
        projects.load()
        self.assertEqual(len(log(self.root)), 1)

    def test_settings_copy_wins_then_engine_then_explicit_path(self):
        data = {'plans.json': {'claude': {'plan': 'settings-plan'}},
                'projects.json': {'core': {'repo': '/x/settings'}},
                'environments.json': {'environments': {}}}
        cs._migrated.add(self.root)                           # not moved: read the engine's file while settings has none
        engine_plans = plans.table(os.path.join(cs.ENGINE, 'plans.json'))
        self.assertEqual(plans.table(), engine_plans)
        self.assertIn('core', projects.load())
        self.assertEqual(environments.load(), environments.load(os.path.join(cs.ENGINE, 'environments.json')))
        for n, v in data.items():
            cs.write(n, v, 'arthur', f'edit {n}')
        got = plans.table()                                   # the owner's values win; keys missing in the copy come from the engine's defaults
        self.assertEqual(got['claude']['plan'], 'settings-plan')
        self.assertEqual({k: v for k, v in got['claude'].items() if k != 'plan'},
                         {k: v for k, v in engine_plans['claude'].items() if k != 'plan'})
        self.assertEqual(set(got), set(engine_plans))
        self.assertEqual(projects.load()['core']['repo'], '/x/settings')
        self.assertEqual(environments.load(), {})
        own = Path(self.tmp, 'own.json')                      # with path=, only that file is read
        own.write_text(json.dumps({'gemini': {'plan': 'own'}, 'environments': {}}))
        self.assertEqual(plans.table(str(own)), {'gemini': {'plan': 'own'}, 'environments': {}})
        self.assertEqual(projects.load(str(own))['gemini']['plan'], 'own')
        self.assertEqual(environments.load(str(own)), {})
        with patch.object(plans, 'PLANS', str(own)):         # the test replaces the default: read the replacement directly
            self.assertEqual(plans.table(), {'gemini': {'plan': 'own'}, 'environments': {}})

    def test_unusable_settings_repo_falls_back_to_engine(self):
        Path(self.root).write_text('not a dir')               # PRIVATE is a file: the settings folder cannot be created
        self.assertIn('core', projects.load())
        self.assertEqual(plans.table(), plans.table(os.path.join(cs.ENGINE, 'plans.json')))


if __name__ == '__main__':
    unittest.main()

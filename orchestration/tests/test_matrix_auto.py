import io, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tests'), os.path.dirname(HERE)]
import _util  # noqa: E402,F401  HOME is isolated before importing the application.
import model_matrix as mm  # noqa: E402
import tune  # noqa: E402

CATALOGUE = {'vendors': {
    'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'}, 'efforts': ['low', 'high']},
    'codex': {'roles': {'strongest': 'astra', 'strong': 'sol'}, 'efforts': ['medium']},
}, 'note': None}


def task(grade, model, ok, provider='claude', n=0):
    return {'id': f'{grade}{model}{ok}{n}', 'grade': grade, 'kind': 'write', 'last_run': {'provider': provider, 'model': model, 'ts': 1},
            'last_review': {'ok': True, 'ts': 2, 'verdict': ok}}


class MatrixAuto(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mm, 'STATE', self.state))
        self.enterContext(patch.object(mm.model_catalogue, 'resolve', return_value=CATALOGUE))
        self.backlog = self.state / 'tasks.json'
        self.backlog.write_text('[]')
        self.enterContext(patch.object(tune, 'BACKLOG', str(self.backlog)))
        self.tuned = self.state / 'model-matrix.tuned.json'

    def tasks(self, *ts):
        self.backlog.write_text(json.dumps(list(ts)))

    def run_auto(self):
        return tune.auto_run(now=3, pol={})

    def test_defaults_off_and_balanced(self):
        self.assertEqual(mm.auto_settings(), {'auto': False, 'goal': 'balanced'})
        self.assertEqual(mm.set_auto(goal='saver'), {'auto': False, 'goal': 'saver'})
        self.assertEqual(json.loads((self.state / 'model-matrix.auto.json').read_text()), {'auto': False, 'goal': 'saver'})
        self.assertEqual(mm.set_auto(auto=True)['goal'], 'saver')
        for bad in (dict(auto='yes'), dict(goal='fast')):
            with self.assertRaises(ValueError):
                mm.set_auto(**bad)
        self.assertEqual(mm.auto_settings(), {'auto': True, 'goal': 'saver'})

    def test_off_writes_nothing(self):
        self.assertIsNone(self.run_auto())
        self.assertFalse(self.tuned.exists())
        with patch.object(tune, 'STATE', str(self.state)), patch.object(tune, 'OUT', str(self.state / 'model-tuning.json')), \
                patch.object(tune, 'LEDGER', str(self.state / 'ledger.jsonl')):
            self.assertIsNone(tune.run(now=3)['auto'])
            mm.set_auto(auto=True)
            self.assertIn('simple', tune.run(now=3)['auto'])
        self.assertTrue(self.tuned.exists())

    def test_goals_pick_roles_and_skip_mine(self):
        mm.set_cell('dev', 'claude', 'fast')
        for goal, simple in (('quality', 'strong'), ('balanced', 'mid'), ('saver', 'fast')):
            mm.set_auto(auto=True, goal=goal)
            grades = self.run_auto()
            self.assertEqual(grades['simple']['claude'], {'role': simple, 'effort': None})
            self.assertNotIn('claude', grades.get('dev', {}))           # mine cell untouched
            self.assertNotIn('local', grades.get('long', {}))           # not connected
            self.assertNotIn('heavy', {g for g, row in grades.items() if 'codex' in row})   # shipped null stays off
            data = json.loads(self.tuned.read_text())
            self.assertEqual((data['source'], data['goal']), ('auto', goal))
            cells = mm.matrix()
            self.assertEqual((cells['simple']['claude']['layer'], cells['dev']['claude']['layer']), ('tuned', 'mine'))
        self.assertEqual(grades['simple']['codex'], {'role': 'strong', 'effort': None})   # nearest role this vendor has
        self.assertEqual(mm.cell('dev', 'claude')['value'], 'fast')

    def test_cross_review_evidence_moves_one_step(self):
        mm.set_auto(auto=True, goal='balanced')
        self.tasks(*[task('heavy', 'opus', i == 0, n=i) for i in range(4)])           # strong fails reviews → strongest
        self.assertEqual(self.run_auto()['heavy']['claude']['role'], 'strongest')
        self.tasks(*[task('dev', 'opus', True, n=i) for i in range(3)], *[task('dev', 'claude:sonnet', True, provider='nightly', n=i) for i in range(3)])
        self.assertEqual(self.run_auto()['dev']['claude']['role'], 'mid')             # cheaper passes as well → mid
        mm.set_auto(goal='quality')
        self.tasks(*[task('simple', 'opus', True, n=i) for i in range(3)], *[task('simple', 'sonnet', True, n=i) for i in range(3)])
        self.assertEqual(self.run_auto()['simple']['claude']['role'], 'strong')       # quality never steps down

    def test_scheduler_stages_count_only_cross_vendor_reviews(self):
        def card(n, outcomes, reviewer='gemini gemini-4-carbon', builder='claude opus'):
            stages = []
            for i, out in enumerate(outcomes):        # as in real logs: the review that rejected round 1 has round 2, and there is no last_review
                stages += [{'step': 'build', 'round': i + 1, 'actor': builder, 'ended': 10, 'outcome': 'ok'},
                           {'step': 'test', 'round': i + 1, 'actor': 'scheduler', 'ended': 11, 'outcome': 'ok'},
                           {'step': 'review', 'round': i + 2, 'actor': reviewer, 'ended': 12, 'outcome': out}]
            return {'id': f's{n}', 'grade': 'heavy', 'kind': 'write', 'stages': stages + [{'step': 'confirm', 'actor': 'auto', 'outcome': 'ok'}],
                    'last_run': {'provider': 'nightly', 'model': 'sonnet', 'ts': 20}}
        self.tasks(card(0, ['reject', 'ok']), card(1, ['reject', 'ok']), card(2, ['ok']),
                   card(3, ['ok']), card(4, ['ok'], reviewer='claude sonnet'), card(5, ['ok'], builder='codex sol'))
        self.assertEqual(tune.grade_reviews(now=13), {('claude', 'heavy', 'opus'): [4, 2], ('codex', 'heavy', 'sol'): [1, 0]})
        self.assertEqual(tune.grade_reviews(now=12 + 15 * 86400, days=14), {})
        mm.set_auto(auto=True, goal='balanced')
        self.assertEqual(self.run_auto()['heavy']['claude']['role'], 'strongest')    # opus 4/6 < 0.7 → step up

    def test_turning_off_hides_auto_cells_without_writing(self):
        mm.set_auto(auto=True, goal='saver')
        self.run_auto()
        self.assertEqual(mm.cell('simple', 'claude')['layer'], 'tuned')
        before = self.tuned.read_bytes()
        mm.set_auto(auto=False)
        self.assertIsNone(self.run_auto())
        self.assertEqual(self.tuned.read_bytes(), before)
        self.assertEqual(mm.cell('simple', 'claude')['layer'], 'shipped')

    def test_no_model_is_called(self):
        mm.set_auto(auto=True)
        with patch('subprocess.run', side_effect=AssertionError('no model call')), \
                patch('urllib.request.urlopen', side_effect=AssertionError('no network')):
            self.run_auto()


server = _util.load('matrix_auto_server', f'{_util.CORE}/hub-web/server.py')


class MatrixAutoApi(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mm, 'STATE', self.state))
        self.enterContext(patch.object(server, 'STATE_DIR', str(self.site)))
        self.test_mode = False

    def call(self, method, body=None, user='owner', origin=None):
        raw = json.dumps(body).encode() if body is not None else b''
        handler = Mock(path='/api/quest-matrix/auto', rfile=io.BytesIO(raw),
                       headers={'Origin': origin or server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(raw))})
        handler.who.return_value = (user, True)
        with patch.object(server, 'TEST_MODE', self.test_mode), patch.object(server, 'audit'):
            getattr(server.Handler, f'do_{method}')(handler)
        status, payload, _ = handler._send.call_args.args
        return status, json.loads(payload)

    def test_read_and_set_owner_only(self):
        self.assertEqual(self.call('GET'), (200, {'auto': False, 'goal': 'balanced'}))
        self.assertEqual(self.call('POST', {'auto': True}), (200, {'ok': True, 'auto': True, 'goal': 'balanced'}))
        self.assertEqual(self.call('POST', {'goal': 'quality'})[1]['goal'], 'quality')
        self.assertEqual(mm.auto_settings(), {'auto': True, 'goal': 'quality'})
        self.assertEqual(self.call('GET', user='local')[0], 403)
        self.assertEqual(self.call('POST', {'auto': False}, user='local')[0], 403)
        self.assertEqual(self.call('POST', {'auto': False}, origin='https://evil.example')[0], 403)
        for bad in ({}, {'auto': 'on'}, {'goal': 'cheap'}, {'auto': True, 'x': 1}):
            self.assertEqual(self.call('POST', bad)[0], 400)
        self.assertEqual(self.call('GET')[1], {'auto': True, 'goal': 'quality'})

    def test_test_site_has_its_own_switch(self):
        self.test_mode = True
        self.call('POST', {'auto': True})
        self.assertEqual(mm.auto_settings(), {'auto': False, 'goal': 'balanced'})
        self.assertTrue((self.site / 'quest-test' / 'model-matrix.auto.json').exists())


if __name__ == '__main__':
    unittest.main()

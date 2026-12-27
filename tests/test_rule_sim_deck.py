import _util  # noqa: F401  (replaces HOME, extends the path)
import importlib.util, json, os, subprocess, sys, tempfile, unittest

DECK = os.path.join(_util.CORE, 'orchestration', 'sim', 'deck.py')
_spec = importlib.util.spec_from_file_location('sim_deck', DECK)
deck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deck)

T0 = 1796500000


def _w(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write('\n'.join(json.dumps(r) for r in data) + '\n' if isinstance(data, list) else json.dumps(data))


class DeckTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.s = os.path.join(self.d, 'state')
        r = os.path.join(self.s, 'quest-runs')
        _w(f'{r}/done/a.json', {'id': 'a', 'started': T0 + 10, 'grade': 'dev', 'crew': ['claude', 'opus'], 'round': 2,
                                'files': ['x.py'], 'history': [{'event': 'retry', 'cause': 'test_fail'}, {'event': 'done'}],
                                'stages': [{'step': 'build', 'seconds': 100, 'outcome': 'ok'},
                                           {'step': 'test', 'seconds': 20, 'outcome': 'fail'},
                                           {'step': 'build', 'seconds': 50, 'outcome': 'ok'},
                                           {'step': 'test', 'seconds': 30, 'outcome': 'ok'},
                                           {'step': 'verify', 'seconds': 5, 'outcome': 'ok'}],
                                'ledger': {'quota_delta_pct': {'claude': {'5h': 3.5, 'week': 0.4}}, 'dirty': False}})
        _w(f'{r}/parked/b.json', {'id': 'b', 'started': T0 + 20, 'history': [{'event': 'park', 'cause': 'review_reject'}]})
        _w(f'{r}/done/h.json', {'id': 'h', 'started': T0 + 30, 'grade': 'heavy', 'history': [{'event': 'plan-launch', 'agent': 'claude'}],
                                'ledger': {'steps': [{'step': 'review', 'provider': 'claude'}], 'quota_delta_pct': {'claude': {'5h': 1}}}})
        _w(f'{r}/done/h2.json', {'id': 'h2', 'started': T0 + 40, 'ledger': {'quota_delta_pct': {'gemini': {'5h': 1}}}})
        _w(f'{r}/done/sw.json', {'id': 'sw', 'started': T0 + 50, 'built_by': ['claude', 'opus'],
                                 'history': [{'event': 'launch', 'agent': 'claude opus'}],
                                 'ledger': {'steps': [{'step': 'build', 'provider': 'gemini'}, {'step': 'build', 'provider': 'claude'}]}})
        _w(f'{r}/done/esc.json', {'id': 'esc', 'started': T0 + 60, 'crew': ['claude', 'opus'],
                                  'history': [{'event': 'launch', 'agent': 'claude'}, {'event': 'escalate', 'agent': 'codex'},
                                              {'event': 'launch', 'agent': 'codex gpt'}],
                                  'ledger': {'steps': [{'step': 'build', 'provider': 'claude'}, {'step': 'build', 'provider': 'codex'},
                                                       {'step': 'build', 'provider': 'codex'}]}})
        _w(f'{r}/done/old.json', {'id': 'old', 'started': T0 - 999, 'grade': 'simple'})
        _w(f'{r}/done/bad.json', 'not json{')
        _w(f'{self.s}/quest-events.jsonl', [{'id': 'b', 'field': 'ledger', 'ledger': {
            'steps': [{'step': 'build', 'provider': 'gemini'}], 'quota_delta_pct': {'gemini': {'5h': 9}}}}])
        _w(f'{self.s}/quota-history.jsonl', [{'ts': T0, 'agent': 'claude', 'window': '5h', 'used': 1}])
        _w(f'{self.s}/scheduler-actions.jsonl', [{'ts': '2026-12-06T12:00:00+0800'}, {'ts': T0 + 5}])
        self.bl = os.path.join(self.d, 'tasks.json')
        _w(self.bl, {'tasks': [{'id': 'a', 'added': T0 + 1, 'priority': 'P1', 'after': 'z', 'chain': 'c1'}]})

    def test_fields_and_exclusion(self):
        out = deck.build(self.s, self.bl)
        h, q = out['header'], {x['id']: x for x in out['quests']}
        self.assertEqual(sorted(q), ['a', 'b', 'esc', 'h', 'h2', 'sw'])
        self.assertEqual(h['excluded'], 2)                       # 'old' before the cutoff, 'bad' unreadable
        self.assertEqual(h['sources']['done'], 7)
        self.assertEqual(h['sources']['parked'], 1)
        self.assertEqual(h['sources']['quota_history'], 1)
        self.assertEqual(h['cutoff_source'], 'scheduler-actions.jsonl')
        a = q['a']
        self.assertEqual((a['arrival_ts'], a['grade'], a['priority'], a['vendor']), (T0 + 1, 'dev', 'P1', 'claude'))
        self.assertEqual(a['stages']['build'], {'seconds': 150, 'attempts': 2, 'outcome': 'ok', 'outcomes': ['ok', 'ok']})
        self.assertEqual(a['stages']['test']['outcomes'], ['fail', 'ok'])
        self.assertIsNone(a['stages']['deploy'])
        self.assertEqual(a['stages']['verify']['seconds'], 5)
        self.assertEqual((a['retries'], a['park_cause'], a['files'], a['after'], a['chain']), (1, None, ['x.py'], ['z'], 'c1'))
        self.assertEqual(a['quota_used_pct'], {'claude': {'5h': 3.5, 'week': 0.4}})
        b = q['b']                                               # no card, no stages, ledger only in quest-events
        self.assertEqual((b['arrival_ts'], b['priority'], b['vendor'], b['park_cause']), (T0 + 20, None, 'gemini', 'review_reject'))
        self.assertFalse(b['has_stages'])
        self.assertEqual(b['quota_used_pct'], {'gemini': {'5h': 9}})
        self.assertEqual((q['h']['vendor'], q['h2']['vendor']), ('claude', 'gemini'))   # heavy: no build step
        self.assertEqual(h['with_stages'], 1)
        # vendor = who finished: a retry that switched gemini -> claude, and an escalation claude -> codex with stale crew
        self.assertEqual((q['sw']['vendor'], q['sw']['build_vendors']), ('claude', ['gemini', 'claude']))
        self.assertEqual(q['esc']['vendor'], 'codex')
        del_bb = deck._vendor({'crew': ['claude', 'opus'], 'history': [{'event': 'escalate', 'agent': 'codex'}]}, None)
        self.assertEqual(del_bb, 'codex')                        # no ledger, no built_by: the escalation still wins over crew

    def test_fallback_cutoff_and_missing_sources(self):
        os.remove(f'{self.s}/scheduler-actions.jsonl')
        self.assertEqual(deck.cutoff(self.s), (deck.FALLBACK_CUTOFF, 'fallback'))
        empty = deck.build(os.path.join(self.d, 'nothing'), None)
        self.assertEqual((empty['quests'], empty['header']['excluded']), ([], 0))

    def test_cli_writes_deck(self):
        out = os.path.join(self.d, 'deck.json')
        p = subprocess.run([sys.executable, DECK, 'export', '--out', out, '--state', self.s, '--backlog', self.bl],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.load(open(out))['header']['quests'], 6)


class FreezeTest(unittest.TestCase):
    RAW = {'header': {'v': 1, 'generated': T0, 'sources': {'done': 3, 'parked': 1}, 'excluded': 1, 'cutoff': T0,
                      'cutoff_source': 'fallback', 'quests': 2, 'with_stages': 1, 'note': 'drop me'},
           'quests': [{'id': 'a', 'outcome': 'done', 'arrival_ts': T0, 'started_ts': T0 + 1, 'merged_ts': T0 + 9,
                       'grade': 'dev', 'priority': 'P1', 'vendor': 'claude', 'build_vendors': ['claude'],
                       'stages': {'build': {'seconds': 5, 'attempts': 1, 'outcome': 'ok', 'outcomes': ['ok'],
                                            'log': 'secret build log'}, 'deploy': None},
                       'has_stages': True, 'rounds': 1, 'retries': 0, 'parks': 0, 'park_cause': None,
                       'quota_used_pct': {'claude': {'5h': 2.5, 'why': 'text'}}, 'quota_dirty': False,
                       'files': ['x.py'], 'after': ['z'], 'chain': 'c1',
                       'title': 'Private title', 'body': 'private body', 'prompt': 'private prompt', 'mystery': 1},
                      {'id': 'b', 'outcome': 'parked', 'park_cause': 'review_reject', 'grade': {'nested': 'text'}}]}

    def test_keeps_allowed_drops_text(self):
        out = deck.freeze(self.RAW)
        a, b = out['quests']
        self.assertEqual(set(a), set(deck.FREEZE_KEYS))
        for k in ('title', 'body', 'prompt', 'mystery'):
            self.assertNotIn(k, a)
        self.assertEqual((a['id'], a['merged_ts'], a['vendor'], a['files'], a['after'], a['chain']),
                         ('a', T0 + 9, 'claude', ['x.py'], ['z'], 'c1'))
        self.assertEqual(a['stages'], {'build': {'seconds': 5, 'attempts': 1, 'outcome': 'ok', 'outcomes': ['ok']},
                                       'deploy': None})
        self.assertEqual(a['quota_used_pct'], {'claude': {'5h': 2.5}})
        self.assertEqual((b['park_cause'], b['grade'], b['files']), ('review_reject', None, []))
        h = out['header']
        self.assertEqual((h['quests'], h['excluded'], h['sources'], h['with_stages']), (2, 1, {'done': 3, 'parked': 1}, 1))
        self.assertNotIn('note', h)
        blob = json.dumps(out)
        for word in ('Private', 'private', 'secret', 'text'):
            self.assertNotIn(word, blob)

    def test_cli_freeze_and_rm(self):
        d = tempfile.mkdtemp()
        raw, fx = os.path.join(d, 'raw.json'), os.path.join(d, 'fx.json')
        _w(raw, self.RAW)
        p = subprocess.run([sys.executable, '-m', 'sim.deck', 'freeze', '--in', raw, '--out', fx, '--rm-in'],
                           capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(DECK)))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(json.load(open(fx))['quests']), 2)
        self.assertFalse(os.path.exists(raw))
        p = subprocess.run([sys.executable, DECK, 'freeze', '--in', raw, '--out', fx], capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)                        # raw missing: refuse, never invent data


if __name__ == '__main__':
    unittest.main()

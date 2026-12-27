"""The board file quest-board.json follows quest-board.schema.json, and every card field that quest.html reads is in that schema."""
import _util  # noqa: F401
import copy, json, os, re, tempfile, unittest
from pathlib import Path

import scheduler
import quest_board

CFG = _util.fixture_config('scheduler.json', load=True)
SCHEMA_PATH = os.path.join(_util.CORE, 'orchestration', 'specs', 'quest-board.schema.json')
PAGE = os.path.join(_util.CORE, 'hub-web', 'quest.html')
NOW = 1_800_000_000
TYPES = {'object': dict, 'array': list, 'string': str, 'boolean': bool, 'null': type(None)}


def _is(value, t):
    if t == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if t == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, TYPES[t])


def validate(value, schema, root=None, at='$'):
    """Small subset validator: $ref (local), type, enum, required, properties, additionalProperties, items."""
    root = root or schema
    if '$ref' in schema:
        node = root
        for part in schema['$ref'].lstrip('#/').split('/'):
            node = node[part]
        return validate(value, node, root, at)
    errors, types = [], schema.get('type')
    types = [types] if isinstance(types, str) else types
    if types and not any(_is(value, t) for t in types):
        return [f'{at}: expected {"/".join(types)}, got {type(value).__name__}']
    if 'enum' in schema and value not in schema['enum']:
        errors.append(f'{at}: {value!r} not in enum')
    if isinstance(value, dict):
        props = schema.get('properties', {})
        errors += [f'{at}: missing required {k}' for k in schema.get('required', []) if k not in value]
        for k, v in value.items():
            if k in props:
                errors += validate(v, props[k], root, f'{at}.{k}')
            elif schema.get('additionalProperties', True) is False:
                errors.append(f'{at}: unexpected field {k}')
    if isinstance(value, list) and 'items' in schema:
        for i, v in enumerate(value):
            errors += validate(v, schema['items'], root, f'{at}[{i}]')
    return errors


def card(id, **kw):
    return {'id': id, 'title': id, 'priority': 'P1', 'status': 'todo', 'added': NOW - 86400, 'source': 'arthur', **kw}


STAGE = {'step': 'build', 'round': 1, 'actor': 'claude', 'started': NOW - 300, 'ended': NOW - 200, 'seconds': 100,
         'outcome': 'ok', 'summary': 'built', 'log': '/tmp/x.log'}


def build_board():
    """Fixed input that fills queued / running / live / parked / dropped plus a needs-owner card."""
    tasks = {'q1': card('q1', contract={'sealed_at': NOW - 10}),
             'ow': card('ow', needs_arthur={'category': 'money', 'because': 'needs a paid plan'}),
             'pk': card('pk', paused=True, paused_reason='waiting for Arthur'),
             'rn': card('rn', chain='c1'),
             'lv': card('lv', status='done', stages=[STAGE]),
             'dp': card('dp', status='done', closed_as='superseded', closed_reason='duplicate',
                        closed_at=NOW - 5, closed_into='q1')}
    snap = {'quests': scheduler._quests(list(tasks.values())), 'running': [{'id': 'rn', 'chain': 'c1'}],
            'unmerged_count': 0, 'now': NOW}
    _tmp = tempfile.TemporaryDirectory()
    d = _tmp.name
    os.makedirs(os.path.join(d, 'quest-runs', 'done'))
    runs = {'quest-runs/rn.json': {'id': 'rn', 'step': 'build', 'round': 1, 'started': NOW - 100, 'stages': [STAGE],
                                   'history': [{'event': 'launch', 'detail': 'claude opus', 'ts': NOW - 100}]},
            'quest-runs/done/lv.json': {'id': 'lv', 'step': 'deploy', 'files': ['a.py'],
                                        'history': [{'event': 'verified', 'step': 'deploy', 'ts': NOW - 50},
                                                    {'event': 'done', 'ts': NOW - 40}]}}
    for rel, row in runs.items():
        Path(d, rel).write_text(json.dumps(row))
    queue = lambda view, cfg, t: [(q['id'], 'next in line') for q in view['quests'] if q['state'] == 'queued']
    quest_board.publish(d, tasks, snap, CFG, [], queue)
    out = _load(os.path.join(d, 'quest-board.json'))
    _tmp.cleanup()
    return out


def _load(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f) if path.endswith('.json') else f.read()


def _body(src, head):
    """Text of a top-level `function name(...){ ... }` inside the board IIFE (ends at the next two-space `}` line)."""
    start = src.index(head)
    return src[start:src.index('\n  }\n', start)]


def page_fields(src):
    """Board fields quest.html reads, as {('card'|'run'|'board'|'drain'|'slots'|'occupant'|'quest'): {names}}."""
    derive, pop, seed = _body(src, 'function derive(b)'), _body(src, 'function drawPop('), _body(src, 'function seed(b)')
    fa = re.findall
    return {'card': set(fa(r'\braw\.(\w+)', src))                        # K(raw) keeps the board card as .raw
                    | set(fa(r'\b[ch]\.(\w+)\b(?!\.\w)', derive)) - {'raw', 'cards'},   # derive loops over raw cards
            'run': set(fa(r'(?<![\w.])run\.(\w+)', pop))                    # drawPop: run = raw.run
                   | set(fa(r'\b(?!D\b)\w+\.run\.(\w+)', src)) | set(fa(r'\(h\.run \|\| \{\}\)\.(\w+)', derive)),
            'board': set(fa(r'\bb\.(\w+)', derive + _body(src, 'function take(b)') + seed)) | set(fa(r'\bsnap\.(\w+)', src)),
            'drain': set(fa(r'\bb\.drain\.(\w+)', src)), 'slots': set(fa(r'\(b\.slots \|\| \{\}\)\.(\w+)', derive)),
            'occupant': set(fa(r'\bo\.(\w+)', derive)), 'quest': set(fa(r'\bq\.(\w+)', derive))}


# Fields the page puts on its own placeholder card (a slot occupant missing from the lanes), not read from the board.
PAGE_ONLY = {'card': {'unknown', 'popId'}}


class BoardSchema(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema, cls.board = _load(SCHEMA_PATH), build_board()

    def test_fixture_covers_the_lanes_it_claims(self):
        lanes = {k: [c['id'] for c in v] for k, v in self.board['lanes'].items()}
        for lane, qid in (('queued', 'q1'), ('queued', 'ow'), ('running', 'rn'), ('live', 'lv'), ('parked', 'pk'), ('dropped', 'dp')):
            self.assertIn(qid, lanes[lane], lanes)
        dropped = self.board['lanes']['dropped'][0]
        self.assertEqual((dropped['closed_into'], dropped['reason']), ('q1', 'duplicate'))
        self.assertTrue(next(c for c in self.board['lanes']['queued'] if c['id'] == 'ow')['needs_owner'])
        self.assertTrue(self.board['lanes']['live'][0]['stages'])
        self.assertEqual(self.board['slots']['model'], {'used': 1, 'limit': CFG['wip_live']})      # rn is building
        self.assertEqual(self.board['slots']['deploy'], {'busy': False, 'waiting': 0})

    def test_rejected_review_carries_readable_blockers(self):
        """The scheduler writes only `summary` on a rejected review; the board turns it into blockers without paths."""
        row = dict(STAGE, step='review', outcome='reject')
        path, plain = '/srv/' + 'agents/core/a.py:12', '白話原因：設定要排除的資料仍會被打包。'
        both = quest_board._stage_row(dict(row, summary=f'BLOCKER: 輸入 `{path}` 壞了\n{plain}\n3 note(s) (non-blocking)'))
        self.assertEqual(both['blockers'], [plain[5:]])
        only = quest_board._stage_row(dict(row, summary=f'BLOCKER: 跑 `git diff main --stat` 看 {path} 與 `wip` 的值'))
        self.assertEqual(only['blockers'], ['跑 … 看 … 與 `wip` 的值'])
        self.assertEqual(quest_board._stage_row(dict(row, summary='VERDICT: REJECT'))['blockers'], [])
        self.assertNotIn('blockers', quest_board._stage_row(STAGE))
        self.assertNotIn('log', both)

    def test_parked_cards_carry_a_short_english_reason(self):
        self.assertEqual(next(c for c in self.board['lanes']['parked'] if c['id'] == 'pk')['reason_short'], 'waiting for Arthur')
        for reason, short in (('tests on main after merge failed (1); reverted abc1234; tail', 'tests failed after merge · rolled back'),
                              ('waiting for quota: codex has no quota to dispatch', 'waiting for quota'),
                              ('scope check failed: files in a locked area: a.py', 'scope check failed'),
                              ('second review still REJECT: BLOCKER: x', 'review rejected twice'), ('Paused by Arthur', 'paused by you'),
                              ('Paused in Backlog', 'paused by you'), ('第一句很長。第二句', '第一句很長。'), ('x' * 90, 'x' * 60)):
            self.assertEqual(quest_board._reason_short(reason), short)

    def test_board_matches_schema(self):
        self.assertEqual(validate(self.board, self.schema), [])

    def test_missing_required_field_fails(self):
        for path in (('updated_at',), ('lanes', 'deploy'), ('slots', 'capacity'), ('sky', 'health')):
            broken = copy.deepcopy(self.board)
            node = broken
            for k in path[:-1]:
                node = node[k]
            del node[path[-1]]
            self.assertTrue(any('missing required ' + path[-1] in e for e in validate(broken, self.schema)), path)
        broken = copy.deepcopy(self.board)
        del broken['lanes']['running'][0]['needs_owner']
        self.assertIn('$.lanes.running[0]: missing required needs_owner', validate(broken, self.schema))
        del broken['lanes']['live'][0]['run']['event_at']
        self.assertIn('$.lanes.live[0].run: missing required event_at', validate(broken, self.schema))

    def test_wrong_type_and_unknown_field_fail(self):
        broken = copy.deepcopy(self.board)
        broken['lanes']['queued'][0]['sealed'] = 'yes'
        broken['lanes']['queued'][0]['surprise'] = 1
        broken['slots']['used'] = True
        errors = validate(broken, self.schema)
        self.assertIn('$.lanes.queued[0].sealed: expected boolean, got str', errors)
        self.assertIn('$.lanes.queued[0]: unexpected field surprise', errors)
        self.assertIn('$.slots.used: expected integer, got bool', errors)

    def test_page_fields_are_in_schema(self):
        found = page_fields(_load(PAGE))
        defs, props = self.schema['$defs'], self.schema['properties']
        known = {'card': defs['card']['properties'], 'run': defs['run']['properties'], 'board': props,
                 'drain': props['drain']['properties'], 'slots': props['slots']['properties'],
                 'occupant': props['slots']['properties']['occupants']['items']['properties'],
                 'quest': props['slots']['properties']['occupants']['items']['properties']['quests']['items']['properties']}
        self.assertTrue(found['card'] >= {'id', 'state', 'reason', 'needs_owner', 'after', 'excl', 'run'}, found['card'])
        self.assertTrue(found['run'] >= {'event', 'event_at', 'agent'}, found['run'])
        missing = sorted(f'{kind}.{name}' for kind, names in found.items()
                         for name in names - set(known[kind]) - PAGE_ONLY.get(kind, set()))
        self.assertEqual(missing, [], 'quest.html reads board fields the schema does not describe')


if __name__ == '__main__':
    unittest.main()

import _util  # noqa: F401
import getpass, json, os, stat, tempfile, unittest
from unittest import mock

import environments, paths, quest_requests, quest_runner as qr, scheduler


def _load(envs):
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
        json.dump({'environments': envs}, f)
    try:
        return environments.load(f.name), f.name
    finally:
        pass


class Env(unittest.TestCase):
    def test_shipped_empty(self):
        self.assertEqual(environments.load(), {})

    def test_errors(self):
        good = {'repo': '/r', 'test': 't'}
        cases = [
            ({'a': {'bogus': 1}}, 'bogus'),
            ({'a': {'account': 'no-such-user-zz9'}}, 'account'),
            ({'a': {'enabled': True}}, 'account'),
            ({'a': {'enabled': True, 'account': getpass.getuser(), 'project': {'repo': '/r'}, 'grades': ['dev']}}, 'project.test'),
            ({'a': {'enabled': True, 'account': getpass.getuser(), 'project': good}}, 'grades'),
            ({'a': {'grades': ['dev', 'huge']}}, 'grades'),
        ]
        for envs, field in cases:
            with self.assertRaises(ValueError) as cm:
                _load(envs)
            self.assertIn(field, str(cm.exception))
            self.assertIn("'a'", str(cm.exception))

    def test_enabled_ok(self):
        cfg = {'enabled': True, 'account': getpass.getuser(), 'project': {'repo': '/r', 'test': 't'}, 'grades': ['simple', 'heavy']}
        envs, p = _load({'x': cfg})
        self.assertEqual(envs['x'], cfg)
        self.assertTrue(environments.enabled('x', p))
        self.assertFalse(environments.enabled('y', p))
        self.assertEqual(environments.get('x', p), cfg)


class Paths(unittest.TestCase):
    def test_defaults_and_override(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith('AVALON_') or k == 'AVALON_TESTS_RUNNING'}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(paths.QUEUE, os.path.join(paths.ROOT, 'queue'))
            self.assertEqual(paths.ENGINE, os.path.join(paths.ROOT, 'engine'))
            os.environ['AVALON_QUEUE'] = '/tmp/q'
            os.environ['AVALON_ENGINE'] = '/tmp/e'
            self.assertEqual((paths.QUEUE, paths.ENGINE), ('/tmp/q', '/tmp/e'))


class Hub(unittest.TestCase):
    def setUp(self):
        self.q, self.e = tempfile.mkdtemp(), tempfile.mkdtemp()
        p = mock.patch.dict(os.environ, {'AVALON_QUEUE': self.q, 'AVALON_ENGINE': self.e})
        p.start(); self.addCleanup(p.stop)

    def test_hub_inbox(self):
        note = environments.ensure_hub_inbox()
        for d in ('in', 'done'):
            m = stat.S_IMODE(os.stat(os.path.join(self.q, 'hub', d)).st_mode)
            self.assertIn(m, (0o3730, 0o1730))
            if not note:
                self.assertEqual(m, 0o3730)
        self.assertEqual(environments.ensure_hub_inbox(), note)    # running it again is no error

    def test_engine_version(self):
        self.assertIsNone(environments.engine_version())
        for n, t in (('abcdef1', 100), ('1234567890ab', 300), ('zzzzzzz', 900), ('abc', 999)):
            os.mkdir(os.path.join(self.e, n)); os.utime(os.path.join(self.e, n), (t, t))
        open(os.path.join(self.e, 'deadbeef'), 'w').close()    # a file does not count
        self.assertEqual(environments.engine_version(), '1234567890ab')

    def test_ticket(self):
        task = {'id': 'abc123', 'title': 'T', 'brief': 'B', 'contract': {
            'done_when': 'd', 'allowed_paths': ['a'], 'verify': 'v', 'not_doing': 'n', 'max_diff_lines': 50}}
        t = environments.build_ticket(task, 'claude', 'sonnet', 2, 3600, 'abcdef1', 1000000)
        self.assertEqual(set(t), {'id', 'seq', 'title', 'brief', 'contract', 'agent', 'model', 'lease_until', 'engine'})
        self.assertEqual(set(t['contract']), {'done_when', 'allowed_paths', 'verify', 'not_doing', 'max_diff_lines'})
        self.assertEqual((t['id'], t['seq'], t['agent'], t['model'], t['engine']), ('abc123', 2, 'claude', 'sonnet', 'abcdef1'))
        with self.assertRaises(OSError) as cm:    # the environment's `in` folder is missing: raise, do not create it
            environments.write_ticket('fit', t)
        self.assertIn(os.path.join(self.q, 'fit', 'in'), str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.q, 'fit')))
        os.makedirs(os.path.join(self.q, 'fit', 'in'))
        p = environments.write_ticket('fit', t)
        self.assertEqual(os.path.basename(p), 'abc123.2.json')
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o640)
        self.assertEqual(json.load(open(p)), t)
        self.assertEqual(os.listdir(os.path.dirname(p)), ['abc123.2.json'])    # no temporary file left behind


NOW = 1_800_000_000
CARD = {'id': 'envc1', 'title': 'T', 'brief': 'B', 'status': 'todo', 'priority': 'P1', 'grade': 'dev', 'source': 'arthur',
        'added': NOW - 86400, 'env': 'fit', 'contract': {'done_when': 'd', 'allowed_paths': ['f.py'], 'verify': 'v', 'max_diff_lines': 40}}


class Reports(unittest.TestCase):
    def setUp(self):
        self.q, self.s = tempfile.mkdtemp(), tempfile.mkdtemp()
        p = mock.patch.dict(os.environ, {'AVALON_QUEUE': self.q, 'AVALON_STATE': self.s})
        p.start(); self.addCleanup(p.stop)
        environments.ensure_hub_inbox()
        self.inb = os.path.join(self.q, 'hub', 'in')

    def put(self, name, obj, raw=None):
        with open(os.path.join(self.inb, name), 'w') as f:
            f.write(raw if raw is not None else json.dumps(obj))

    def test_read_reports(self):
        self.put('abc1234.2.a.json', {'kind': 'progress', 'x': 1})
        self.put('abc1234.2.b.json', {'kind': 'done'})
        self.put('abc1234.2.c.json', {'kind': 'parked'})
        self.put('zzz9999.1.a.json', {'kind': 'done'})
        self.put('abc1234.3.a.json', {'kind': 'done'})
        self.put('abc1234.2.big.json', None, raw=json.dumps({'kind': 'done', 'p': 'x' * 70000}))
        self.put('abc1234.2.bad.json', None, raw='{nope')
        self.put('abc1234.2.k.json', {'kind': 'evil'})
        self.put('abc1234.2.list.json', [1])
        outside = os.path.join(self.s, 'out.json')
        with open(outside, 'w') as f:
            f.write('{"kind": "done"}')
        os.symlink(outside, os.path.join(self.inb, 'abc1234.2.link.json'))
        got = environments.read_reports({'abc1234': 2})
        self.assertEqual([(g['id'], g['seq'], g['kind']) for g in got], [('abc1234', 2, 'progress'), ('abc1234', 2, 'done'), ('abc1234', 2, 'parked')])
        self.assertEqual(got[0]['data']['x'], 1)
        self.assertEqual(os.listdir(self.inb), [])
        self.assertEqual(len(os.listdir(os.path.join(self.q, 'hub', 'done'))), 4)
        self.assertEqual(len(os.listdir(os.path.join(self.q, 'hub', 'done', 'ignored'))), 7)
        rows = [json.loads(x) for x in _read(os.path.join(self.s, 'remote-ignored.jsonl'), str).splitlines()]
        why = {r['file']: r['reason'] for r in rows}
        self.assertEqual(why['zzz9999.1.a.json'], 'name')
        self.assertEqual(why['abc1234.3.a.json'], 'name')
        self.assertEqual(why['abc1234.2.big.json'], 'size')
        self.assertEqual(why['abc1234.2.bad.json'], 'json')
        self.assertEqual(why['abc1234.2.k.json'], 'kind')
        self.assertEqual(why['abc1234.2.list.json'], 'kind')
        self.assertEqual(why['abc1234.2.link.json'], 'json')
        self.assertTrue(os.path.exists(outside))
        self.assertEqual(environments.read_reports({'abc1234': 2}), [])

    def test_hostile_payloads_do_not_crash(self):
        self.put('abc1234.2.l.json', {'kind': []})
        self.put('abc1234.2.d.json', {'kind': {}})
        self.put('abc1234.2.deep.json', None, raw='[' * 60000)
        self.put('abc1234.2.ok.json', {'kind': 'done'})
        got = environments.read_reports({'abc1234': 2})
        self.assertEqual([g['kind'] for g in got], ['done'])
        self.assertEqual(os.listdir(self.inb), [])
        self.assertEqual(len(os.listdir(os.path.join(self.q, 'hub', 'done', 'ignored'))), 3)


class RemoteStart(unittest.TestCase):
    """A card with `env`: its start files a claim ticket and sets step=remote; no process starts on the main machine."""
    def setUp(self):
        self.q, self.e = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_QUEUE': self.q, 'AVALON_ENGINE': self.e}))
        os.makedirs(os.path.join(self.q, 'fit', 'in'))
        self.envs({'enabled': True, 'account': getpass.getuser(), 'project': {'repo': '/r', 'test': 't'}, 'grades': ['dev']})
        self.enterContext(mock.patch.object(qr, '_crew', return_value=('claude', 'sonnet')))
        self.enterContext(mock.patch.object(qr, 'model_quota', side_effect=lambda t, c, crew, *a, **k: (crew, None)))
        self.launch = self.enterContext(mock.patch.object(qr, 'launch'))
        for sub in ((), ('done',), ('parked',)):
            os.path.exists(qr._path('envc1', sub)) and os.remove(qr._path('envc1', sub))
        qr.GATED.clear()

    def envs(self, cfg):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump({'environments': {'fit': cfg}}, f)
        self.enterContext(mock.patch.object(environments, 'DEFAULT_PATH', f.name))

    def engine(self):
        os.mkdir(os.path.join(self.e, 'abcdef1'))

    def test_hands_ticket_to_env(self):
        self.engine()
        act = qr.start(CARD, {'remote_lease_s': 600}, NOW)
        self.assertEqual((act['action'], act['reason']), ('start', 'handed to env fit'))
        self.launch.assert_not_called()
        inbox = os.path.join(self.q, 'fit', 'in')
        self.assertEqual(os.listdir(inbox), ['envc1.1.json'])
        t = _read(os.path.join(inbox, 'envc1.1.json'))
        self.assertEqual(t, environments.build_ticket(CARD, 'claude', 'sonnet', 1, 600, 'abcdef1', NOW))
        st = qr.load('envc1')
        self.assertEqual((st['step'], st['env'], st['seq'], st['engine'], st['agent'], st['model'], st['lease_until']),
                         ('remote', 'fit', 1, 'abcdef1', 'claude', 'sonnet', t['lease_until']))
        self.assertEqual(st['history'][-1]['event'], 'remote')
        self.assertIsNone(qr.advance(st, CARD, {}, None, NOW + 1))      # no report yet: it waits where it is
        os.replace(qr._path('envc1'), qr._path('envc1', ('parked',)))   # sent again: sequence number 2; no lease set, so use the build time limit
        qr.start(CARD, {'timeouts_min': {'dev': 7}}, NOW)
        t2 = _read(os.path.join(inbox, 'envc1.2.json'))
        self.assertEqual(t2['lease_until'], environments.build_ticket(CARD, 'a', 'm', 2, 420, 'e', NOW)['lease_until'])

    def test_not_enabled_or_no_engine_holds_without_state(self):
        with self.assertRaises(qr.EnvHeld) as cm:                       # that engine version does not exist yet
            qr.start(CARD, {}, NOW)
        self.assertIn('no engine export', str(cm.exception))
        self.engine()
        for cfg in ({'enabled': False}, None):
            if cfg is None:
                card = dict(CARD, env='nope')                           # unknown environment
            else:
                card = CARD
                self.envs(cfg)
            with self.assertRaises(qr.QuotaGateHeld) as cm:
                qr.start(card, {}, NOW)
            self.assertIn('not enabled', str(cm.exception))
        self.assertIsNone(qr.load('envc1'))
        self.assertEqual(os.listdir(os.path.join(self.q, 'fit', 'in')), [])
        self.launch.assert_not_called()

    def test_write_failure_parks(self):
        self.engine()
        os.rmdir(os.path.join(self.q, 'fit', 'in'))
        with mock.patch.object(qr, 'park', return_value={'action': 'park'}) as park:
            self.assertEqual(qr.start(CARD, {}, NOW), {'action': 'park'})
        self.assertTrue(park.call_args[0][1].startswith('remote: '))

    def own_backlog(self):
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'tasks.json')
        with open(path, 'w') as f:
            json.dump({'tasks': [CARD]}, f)
        self.enterContext(mock.patch.object(qr, 'BACKLOG', path))
        return path

    def test_failed_resend_keeps_the_sequence_number(self):
        self.engine()
        self.own_backlog()
        inbox = os.path.join(self.q, 'fit', 'in')
        qr.start(CARD, {}, NOW)
        self.assertEqual(os.listdir(inbox), ['envc1.1.json'])
        qr.park(qr.load('envc1'), 'paused by the owner', NOW + 1)
        os.rename(inbox, inbox + '.away')
        for i in (2, 3):                                                # the inbox is gone, more than once
            self.assertEqual(qr.start(CARD, {}, NOW + i)['action'], 'park')
            self.assertEqual(_read(qr._path('envc1', ('parked',)))['seq'], 1)
        with mock.patch.object(qr, '_crew', return_value=(None, None)):     # a park before the work order keeps it too
            self.assertEqual(qr.start(CARD, {}, NOW + 4)['action'], 'park')
        os.rename(inbox + '.away', inbox)
        self.assertEqual(qr.start(CARD, {}, NOW + 5)['action'], 'start')
        self.assertEqual(sorted(os.listdir(inbox)), ['envc1.1.json', 'envc1.2.json'])
        self.assertEqual((_read(os.path.join(inbox, 'envc1.2.json'))['seq'], qr.load('envc1')['seq']), (2, 2))

    def test_start_by_hand_without_inbox_answers_not_started(self):
        self.engine()
        backlog = self.own_backlog()
        os.rmdir(os.path.join(self.q, 'fit', 'in'))
        state, tasks, busy = self.enterContext(tempfile.TemporaryDirectory()), {'envc1': dict(CARD)}, set()
        snap = scheduler_snap(scheduler._quests([CARD]))
        ok, rid = quest_requests.submit(state, 'start', 'envc1', now=NOW)
        self.assertTrue(ok, rid)
        with mock.patch.object(scheduler, '_gate', return_value=None), mock.patch.object(scheduler, 'live_gate', return_value=None), \
             mock.patch.object(scheduler, 'quota_gate', return_value=None), \
             mock.patch.object(quest_requests, 'KEEP_S', float('inf')):      # its clean-up compares NOW with real file times
            acts = quest_requests.process(state, snap, {}, tasks, busy, NOW, backlog)
        answer = quest_requests.status(state, rid)
        self.assertFalse(answer['ok'])
        self.assertIn('environment inbox', answer['msg'])
        self.assertNotIn('undo_s', answer)
        self.assertEqual([a['action'] for a in acts], ['park'])
        self.assertEqual((snap['quests'][0]['state'], snap['running'], busy), ('parked', [], set()))
        self.assertEqual(_read(backlog)['tasks'][0]['status'], 'paused')
        self.launch.assert_not_called()

    def tick(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        cards = {'envc1': CARD}
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(tmp, n)), \
             mock.patch.object(scheduler, 'BACKLOG', os.path.join(tmp, 'tasks.json')), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=scheduler_snap(scheduler._quests(cards.values()))), \
             mock.patch.object(scheduler, 'load_tasks', return_value=cards), \
             mock.patch.object(qr, 'advance_all', return_value=[]), mock.patch.object(qr, 'active', return_value=[]), \
             mock.patch.object(scheduler, 'adoptable', return_value=[]), mock.patch.object(scheduler, 'quota_gate', return_value=None), \
             mock.patch.object(scheduler, 'live_gate', return_value=None):
            acts = scheduler.tick()
        p = os.path.join(tmp, 'shadow_decisions.jsonl')
        return acts, [json.loads(x) for x in _read(p, str).splitlines()] if os.path.exists(p) else []

    def test_tick_shadow_reason(self):
        self.envs({'enabled': False})
        acts, rows = self.tick()
        self.assertFalse([a for a in acts if a.get('action') == 'start'])
        self.assertIn('not enabled', rows[-1]['reason'])
        self.assertIsNone(qr.load('envc1'))
        self.engine()
        self.envs({'enabled': True, 'account': getpass.getuser(), 'project': {'repo': '/r', 'test': 't'}, 'grades': ['dev']})
        acts, _ = self.tick()
        self.assertIn('handed to env fit', [a.get('reason') for a in acts])
        self.assertEqual(os.listdir(os.path.join(self.q, 'fit', 'in')), ['envc1.1.json'])
        self.launch.assert_not_called()


class RemoteAdvance(unittest.TestCase):
    """A card at step=remote moves on by reports (progress / done / parked); when its lease ends it is taken back, not given to another one."""
    setUp, envs, engine = RemoteStart.setUp, RemoteStart.envs, RemoteStart.engine

    def go(self):
        self.engine()
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': tempfile.mkdtemp()}))
        environments.ensure_hub_inbox()
        os.makedirs(os.path.join(self.q, 'other', 'in'))
        self.backlog = os.path.join(tempfile.mkdtemp(), 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(CARD, status='running')]}, f)
        self.enterContext(mock.patch.object(qr, 'BACKLOG', self.backlog))
        qr.start(CARD, {'remote_lease_s': 600}, NOW)
        os.remove(os.path.join(self.q, 'fit', 'in', 'envc1.1.json'))

    def report(self, tag, obj):
        with open(os.path.join(self.q, 'hub', 'in', f'envc1.1.{tag}.json'), 'w') as f:
            json.dump(obj, f)

    def card(self):
        return next(t for t in _read(self.backlog)['tasks'] if t['id'] == 'envc1')

    def test_progress_extends_lease(self):
        self.go()
        until = qr._epoch(qr.load('envc1')['lease_until'])
        self.report('a', {'kind': 'progress', 'stages': [{'step': 'build', 'summary': 's', 'ended': NOW + 5}, 'junk'],
                          'lease_until': NOW + 10_000})
        self.assertIsNone(qr.advance(qr.load('envc1'), CARD, {'remote_lease_max_s': 1200}, None, NOW + 10))
        st = qr.load('envc1')
        self.assertEqual((st['step'], len(st['stages']), st['stages'][-1]['step']), ('remote', 1, 'build'))
        self.assertGreater(qr._epoch(st['lease_until']), until)
        self.assertEqual(qr._epoch(st['lease_until']), NOW + 10 + 1200)    # not above the limit

    def test_done_closes(self):
        self.go()
        self.report('a', {'kind': 'done', 'merge_sha': 'feedbeef1234', 'files': ['f.py'], 'lines': 12, 'usage': {'tokens': 345}})
        a = qr.advance(qr.load('envc1'), CARD, {}, None, NOW + 10)
        self.assertEqual(a['action'], 'close')
        self.assertIsNone(qr.load('envc1'))
        st = _read(qr._path('envc1', ('done',)))
        self.assertEqual((st['merge_sha'], st['files'], st['lines'], st['remote_usage']), ('feedbeef1234', ['f.py'], 12, {'tokens': 345}))
        c = self.card()
        self.assertEqual(c['status'], 'done')
        self.assertIn('feedbee', c['last_run']['summary'])
        self.assertIn('345', c['last_run']['summary'])

    def test_parked_report(self):
        self.go()
        self.report('a', {'kind': 'parked', 'reason': 'tests failed' + 'x' * 600, 'tail': [str(i) for i in range(60)], 'files': ['f.py']})
        a = qr.advance(qr.load('envc1'), CARD, {}, None, NOW + 10)
        self.assertEqual(a['action'], 'park')
        st = _read(qr._path('envc1', ('parked',)))
        self.assertEqual((st['remote_tail'][0], len(st['remote_tail']), st['files']), ('20', 40, ['f.py']))
        c = self.card()
        self.assertEqual(c['status'], 'paused')
        self.assertTrue(c['paused_reason'].startswith('remote:'))
        self.assertLessEqual(len(c['paused_reason']), 400)

    def test_other_remote_card_report_left_for_it(self):
        self.go()
        qr.save(dict(qr.load('envc1'), id='envc2'))              # another card that also waits at remote, also with seq 1
        name = 'envc2.1.done.json'
        with open(os.path.join(self.q, 'hub', 'in', name), 'w') as f:
            json.dump({'kind': 'done', 'merge_sha': 'abc'}, f)
        self.assertIsNone(qr.advance(qr.load('envc1'), CARD, {}, None, NOW + 10))
        self.assertIn(name, os.listdir(os.path.join(self.q, 'hub', 'in')))
        self.assertEqual([r['kind'] for r in environments.read_reports({'envc2': 1})], ['done'])

    def test_lease_expired_parks_without_reassign(self):
        self.go()
        st = qr.load('envc1')
        self.assertIsNone(qr.advance(st, CARD, {}, None, NOW + 599))
        a = qr.advance(qr.load('envc1'), CARD, {}, None, NOW + 601)
        self.assertEqual(a['action'], 'park')
        self.assertIn('節點沒回應', self.card()['paused_reason'])
        self.assertEqual(os.listdir(os.path.join(self.q, 'fit', 'in')), [])
        self.assertEqual(os.listdir(os.path.join(self.q, 'other', 'in')), [])
        self.launch.assert_not_called()


class BoardEnv(unittest.TestCase):
    def test_env_card_published_with_remote_and_schema(self):
        import test_board_schema as tb, quest_board
        tasks = {'q1': tb.card('q1'), 'rn': tb.card('rn', env='fit', chain='c1')}
        snap = {'quests': scheduler._quests(list(tasks.values())), 'running': [{'id': 'rn', 'chain': 'c1'}],
                'unmerged_count': 0, 'now': NOW}
        run = {'id': 'rn', 'step': 'remote', 'round': 1, 'env': 'fit', 'seq': 2, 'lease_until': '2027-01-01T00:00:00+08:00',
               'engine': 'abc123', 'stages': [], 'history': [{'event': 'remote-progress', 'ts': NOW - 5}]}
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'quest-runs', 'done'))
            with open(os.path.join(d, 'quest-runs', 'rn.json'), 'w') as f:
                json.dump(run, f)
            queue = lambda view, cfg, t: [(q['id'], 'next') for q in view['quests'] if q['state'] == 'queued']
            quest_board.publish(d, tasks, snap, tb.CFG, [], queue)
            board = _read(os.path.join(d, 'quest-board.json'))
        cards = {c['id']: c for lane in board['lanes'].values() for c in lane}
        self.assertEqual(cards['rn']['env'], 'fit')
        self.assertEqual(cards['rn']['remote'], {'seq': 2, 'lease_until': '2027-01-01T00:00:00+08:00', 'engine': 'abc123',
                                                 'last_report_at': NOW - 5})
        self.assertNotIn('env', cards['q1'])
        self.assertNotIn('remote', cards['q1'])
        self.assertEqual(tb.validate(board, tb._load(tb.SCHEMA_PATH)), [])


def _read(p, how=json.loads):
    with open(p) as f:
        return how(f.read())


def scheduler_snap(quests):
    return {'quests': quests, 'running': [], 'unmerged_count': 0, 'quota_ok': {'claude': True}, 'quota_waste': False, 'psi_cpu': 1.0,
            'psi_mem': 0.0, 'deploy_busy': False, 'now': NOW, 'data_at': NOW - 60, 'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}


if __name__ == '__main__':
    unittest.main()

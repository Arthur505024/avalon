"""The board of the new pages (orchestration/board_view.py, GET /api/ui/board): small, says what a card cost and how far it came, and never counts
a child as done that was closed without being done. The snapshot is written by quest_board.publish itself."""
import _util
import contextlib
import datetime
import json
import tempfile
import unittest
import zoneinfo
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import board_view
import quest_board
import scheduler
from avalon import edition, ui_routes

TZ = datetime.timezone(datetime.timedelta(hours=8))
MIDNIGHT = int(datetime.datetime(2026, 12, 24, tzinfo=TZ).timestamp())
NOW = MIDNIGHT + 10 * 3600
CFG = _util.fixture_config('scheduler.json', load=True)
USAGE = {'input': 1000, 'output': 100, 'thinking': 0, 'cache_write': 0, 'cache_read': 0}


def stage(step, ended, outcome='ok'):
    return {'step': step, 'round': 1, 'actor': 'claude', 'started': ended - 60, 'ended': ended, 'seconds': 60, 'outcome': outcome, 'summary': 'x' * 300, 'log': None}


def ledger(usd, unpriced=None):
    return {'equiv_usd_total': usd, 'equiv_usd_by_provider': {'claude': usd} if usd else {}, 'unpriced': unpriced or {}}


class BoardView(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backlog = self.state / 'tasks.json'
        self.tasks, self.costs = [], {}
        self.enterContext(patch('estimate.equiv_usd', side_effect=lambda row: (0.5, 'ok') if row.get('model') == 'known' else (None, 'unverified-price')))

    def card(self, qid, **extra):
        self.tasks.append({'id': qid, 'title': qid, 'status': 'todo', 'priority': 'P1', 'grade': 'dev', 'added': NOW - 9 * 86400,
                           'contract': {'done_when': 'done', 'allowed_paths': ['a.py'], 'verify': 'x', 'sealed_at': 1}, **extra})
        return self.tasks[-1]

    def run_of(self, qid, step, where='', history=(), **extra):
        path = self.state / 'quest-runs' / where / f'{qid}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'id': qid, 'step': step, 'started': NOW - 900, 'round': 1, 'history': list(history), **extra}))

    def finished(self, qid, ended, **extra):
        steps = [stage(s, ended - 60 * i) for i, s in enumerate(('deploy', 'verify', 'merge', 'review', 'test', 'scope', 'build'))][::-1]
        self.card(qid, status='done', stages=steps, **extra)
        self.run_of(qid, 'done', 'done', [{'event': 'verified', 'step': 'deploy', 'ts': ended}, {'event': 'done', 'step': 'done', 'ts': ended}], stages=steps)

    def view(self, now=NOW, publish=True):
        self.backlog.write_text(json.dumps({'tasks': self.tasks}))
        with open(self.state / 'quest-events.jsonl', 'w') as f:
            f.writelines(json.dumps({'id': q, 'field': 'ledger', 'ledger': led}) + '\n' for q, led in self.costs.items())
        if publish:
            snap = {'now': NOW - 30, 'running': [], 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True}, 'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1,
                    'quests': scheduler._quests(self.tasks)}
            quest_board.publish(self.state, {t['id']: t for t in self.tasks}, snap, CFG, [], scheduler._board_queue)
        return board_view.view(str(self.state), str(self.backlog), now, TZ)

    @staticmethod
    def find(board, qid):
        return next(c for lane in board['lanes'].values() for c in lane if c['id'] == qid)

    def test_six_hundred_finished_cards_are_numbers_and_their_files_stay_closed(self):
        for i in range(588):
            self.finished(f'old{i}', MIDNIGHT - 3600 * (i + 1))
        for i in range(12):
            self.finished(f'new{i}', MIDNIGHT + 60 * i)
        for i in range(30):
            self.card(f'q{i}', goal='g1', milestone=2, project='site') if i % 2 else self.card(f'q{i}')
        self.view()
        opened, real = [], open
        with patch('builtins.open', side_effect=lambda p, *a, **k: (opened.append(str(p)), real(p, *a, **k))[1]):
            got = self.view(publish=False)
        self.assertLess(len(json.dumps(got, ensure_ascii=False).encode()), 200_000)
        self.assertEqual([p for p in opened if '/old' in p], [])
        self.assertEqual(got['counts'], {'live_today': 12, 'live_week': 12 + 6 * 24, 'live': 600, 'dropped': 0})
        self.assertEqual({c['id'] for c in got['lanes']['live']}, {f'new{i}' for i in range(12)})
        self.assertEqual(got['lanes']['live'][0]['went_live'], MIDNIGHT + 660)
        self.assertEqual((got['updated_at'], got['age_s'], got['day_start']), (NOW - 30, 30, MIDNIGHT))
        self.assertTrue(all({'project', 'goal', 'milestone', 'lights', 'options', 'waiting_for', 'cost_usd'} <= set(c) for lane in board_view.OPEN for c in got['lanes'][lane]))
        self.assertEqual([self.find(got, q)[k] for q in ('q1', 'q2') for k in ('project', 'goal', 'milestone')], ['site', 'g1', 2, 'core', None, None])

    def test_work_that_waits_to_be_accepted_is_never_too_old(self):
        self.finished('gone', MIDNIGHT - 9 * 86400)
        self.finished('accept', MIDNIGHT - 9 * 86400)
        self.tasks[-1]['status'] = 'review'
        got = self.view()
        card = self.find(got, 'accept')
        self.assertEqual(([c['id'] for c in got['lanes']['live']], got['counts']['live']), (['accept'], 1))
        self.assertEqual((card['waiting_for'], card['options'][0]['id'], card['finished_at']), ({'kind': 'confirm', 'step': 'owner'}, 'confirm:owner', None))

    def test_a_stopped_or_dropped_card_keeps_how_far_it_came(self):
        self.card('stopped', status='paused', paused_reason='x', stages=[stage('build', NOW - 900), stage('scope', NOW - 800), stage('test', NOW - 700), stage('review', NOW - 600, 'reject')])
        self.card('dropped', status='done', closed_as='superseded', closed_reason='double', closed_at=NOW - 60, stages=[stage('build', NOW - 900), stage('test', NOW - 700, 'fail')])
        self.card('never', status='done', closed_as='expired', closed_at=NOW - 60)
        self.card('taken', status='done', closed_as='cancelled', closed_at=NOW - 60, cancelled={'at': NOW - 60, 'by': 'owner'})
        self.card('held', status='paused', paused_reason='x')
        self.run_of('held', 'parked', 'parked', [{'event': 'launch', 'step': 'build', 'ts': NOW - 500}, {'event': 'tests-ok', 'step': 'test', 'ts': NOW - 400}, {'event': 'park', 'step': 'review', 'ts': NOW - 300}])
        got = self.view()
        at = lambda q: (self.find(got, q)['lights'] or {}).get('index')  # noqa: E731
        self.assertEqual([at(q) for q in ('stopped', 'dropped', 'never', 'held')], [2, 1, None, 2])
        self.assertEqual([self.find(got, q)['last_step'] for q in ('stopped', 'dropped', 'never')], ['review', 'test', None])
        self.assertEqual({self.find(got, q)['lights']['state'] for q in ('stopped', 'dropped', 'held')}, {'parked'})
        self.assertEqual((self.find(got, 'taken')['undo_until'], self.find(got, 'dropped')['undo_until']), (NOW + 540, None))
        self.assertIsNone(self.find(self.view(NOW + 600), 'taken')['undo_until'])
        self.assertEqual(got['counts']['dropped'], 3)

    def test_a_child_closed_without_being_done_is_not_done_and_says_why(self):
        self.card('mom', children=['a', 'b', 'c', 'd'])
        self.run_of('mom', 'children', children=['a', 'b', 'c', 'd'])
        self.finished('a', NOW - 500, parent='mom')
        self.card('b', parent='mom', status='done', closed_as='cancelled', closed_reason='not needed after all', closed_at=NOW - 60)
        self.card('c', parent='mom')
        self.card('d', parent='mom', status='done', closed_as='merged_by_override')           # merged by hand: that is done
        fleet = self.find(self.view(), 'mom')['fleet']
        self.assertEqual((fleet['total'], fleet['done'], fleet['closed']), (4, 2, 1))
        row = fleet['children'][1]
        self.assertEqual((row['state'], row['closed_as'], row['reason']), ('closed_not_done', 'cancelled', 'not needed after all'))

    def test_a_finished_card_without_a_run_file_keeps_its_times(self):
        auto = {**stage('confirm', NOW - 60), 'actor': 'auto'}
        said = {'ok': True, 'ts': NOW - 60, 'summary': 'same-vendor review; scheduler: deployed at f0a5dca after 1 round(s)'}
        self.card('steps', status='done', last_run=said, stages=[stage('verify', NOW - 300), stage('deploy', NOW - 90), auto])
        self.card('line', status='done', last_run=said)
        self.card('plain', status='done', last_run={'ok': True, 'ts': NOW - 60, 'summary': 'scheduler: merged (no hub-web change, no deploy) at f0a5dca'})
        self.card('week', status='done', last_run={'ok': True, 'ts': MIDNIGHT - 60, 'summary': 'by hand'})
        got = self.view()
        self.assertEqual({q: (self.find(got, q)['finished_at'], self.find(got, q)['went_live']) for q in ('steps', 'line', 'plain')},
                         {'steps': (NOW - 60, NOW - 90), 'line': (NOW - 60, NOW - 60), 'plain': (NOW - 60, None)})
        self.assertEqual({k: got['counts'][k] for k in ('live_today', 'live_week', 'live')}, {'live_today': 3, 'live_week': 4, 'live': 4})

    def test_only_a_wait_or_a_yes_of_the_owner_is_the_step_confirm(self):
        steps = [stage('merge', NOW - 400), stage('verify', NOW - 300)]
        done = steps + [stage('deploy', NOW - 90)]
        self.card('auto', status='done', stages=done + [{**stage('confirm', NOW - 60), 'actor': 'auto'}])
        self.card('yes', status='done', stages=done + [{**stage('confirm', NOW - 60), 'actor': 'owner'}])
        self.card('accept', status='review', stages=done)
        self.card('looks', stages=steps)
        self.run_of('looks', 'parked', 'parked', [{'event': 'owner-wait', 'step': 'confirm', 'ts': NOW - 200}], stages=steps,
                    owner_step='confirm', needs_owner=True, reason_code='awaiting_confirmation')
        got = self.view()
        self.assertEqual({q: self.find(got, q)['last_step'] for q in ('auto', 'yes', 'accept', 'looks')},
                         {'auto': 'deploy', 'yes': 'confirm', 'accept': 'confirm', 'looks': 'confirm'})
        self.assertEqual(self.find(got, 'looks')['waiting_for'], {'kind': 'confirm', 'step': 'deploy'})

    def test_reading_the_board_moves_no_ledger(self):
        self.card('works')
        self.run_of('works', 'build')
        row = json.dumps({'request': 'works', 'ts': NOW - 800, 'to': 'claude', 'model': 'known', 'mode': 'work', 'usage': USAGE}) + '\n'
        new = self.state / 'conductor-ledgers'
        new.mkdir()
        files = {self.state / 'dispatch.jsonl': row, new / 'dispatch.jsonl': row + row[:20], new / f'.dispatch.jsonl.migrating-{len(row)}': row}
        for path, text in files.items():                                                 # old place, new place, and a move that stopped half way
            path.write_text(text)
        got = self.view()
        self.assertEqual((self.find(got, 'works')['cost_usd'], {p: p.read_text() for p in files}), (1.5, files))

    def test_cost_is_known_or_null_and_never_zero(self):
        for q in ('paid', 'odd', 'none'):
            self.finished(q, NOW - 600)
        self.costs = {'paid': ledger(1.25), 'odd': ledger(0.0, {'x': {'unverified-price': 2}}), 'kid': ledger(2.0)}
        self.card('works')
        self.run_of('works', 'build')
        self.card('mom', children=['kid', 'works'])
        self.finished('kid', NOW - 500, parent='mom')
        (self.state / 'dispatch.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in (
            {'request': 'works', 'ts': NOW - 800, 'to': 'claude', 'model': 'known', 'mode': 'work', 'usage': USAGE}, {'request': 'works', 'ts': NOW - 700, 'to': 'claude', 'model': 'new'},
            {'request': 'other', 'ts': NOW - 700, 'to': 'claude', 'model': 'known', 'task': 'works'})))
        got = self.view()
        cost = {q: (self.find(got, q)['cost_usd'], self.find(got, q)['cost_partial']) for q in ('paid', 'odd', 'none', 'works', 'mom')}
        self.assertEqual(cost, {'paid': (1.25, False), 'odd': (None, False), 'none': (None, False), 'works': (.5, True), 'mom': (2.5, True)})

    def test_a_mothership_that_waits_for_its_children_shows_what_it_cost_so_far(self):
        self.card('mom', children=['kid'])
        self.run_of('mom', 'children', children=['kid'])
        self.finished('kid', NOW - 500, parent='mom')
        self.card('again', status='todo')
        self.run_of('again', 'build')                                                    # in work, its lines are gone from the log: the ledger still knows
        self.costs = {'kid': ledger(2.0), 'again': ledger(3.0)}
        (self.state / 'dispatch.jsonl').write_text(json.dumps({'request': 'mom', 'ts': NOW - 800, 'to': 'claude', 'model': 'known', 'mode': 'read', 'usage': USAGE}) + '\n')
        got = self.view()
        self.assertIn('mom', [c['id'] for c in got['lanes']['queued']])
        self.assertEqual([(self.find(got, q)['cost_usd'], self.find(got, q)['cost_partial']) for q in ('mom', 'again')], [(2.5, False), (3.0, False)])

    def test_a_card_that_only_a_milestone_names_has_its_goal(self):
        for q, extra in (('named', {}), ('own', {'goal': 'g2', 'milestone': 5}), ('other', {'goal': 'g2'}), ('free', {})):
            self.card(q, **extra)
        with patch('goals._all_goals', return_value=[{'id': 'g1'}]), patch('goals.milestones_of', return_value=[{'quests': []}, {'quests': ['named', 'own', 'other']}]):
            got = self.view()
        self.assertEqual([(self.find(got, q)['goal'], self.find(got, q)['milestone']) for q in ('named', 'own', 'other', 'free')],
                         [('g1', 1), ('g2', 5), ('g2', None), (None, None)])

    def test_a_card_that_left_the_backlog_offers_nothing(self):
        self.card('gone')
        self.view()
        self.tasks.clear()
        card = self.find(self.view(publish=False), 'gone')
        self.assertEqual((card['waiting_for'], card['options'], card['project']), (None, [], 'core'))

    def test_the_day_begins_at_midnight_of_the_owner(self):
        self.finished('early', MIDNIGHT + 60)
        self.view()
        berlin = zoneinfo.ZoneInfo('Europe/Berlin')                                      # midnight comes seven hours later than in the test's own zone
        before = patch.dict('sys.modules', localtime=None), patch('goals.all_switch', return_value={'tz': 'Europe/Berlin'}), patch('goals._zone', return_value=berlin, create=True)
        after = (patch.dict('sys.modules', localtime=SimpleNamespace(zone=lambda: berlin)),)     # with orchestration/localtime.py, without goals._zone
        for version in (before, after):
            with contextlib.ExitStack() as stack:
                [stack.enter_context(p) for p in version]
                got = board_view.view(str(self.state), str(self.backlog), NOW)
            self.assertEqual((got['day_start'], got['counts']['live_today'], got['counts']['live_week']), (MIDNIGHT + 7 * 3600, 0, 1))
        with patch.object(board_view, '_owner_zone', return_value=None):                 # no zone known: the computer's own
            self.assertIsNotNone(board_view.view(str(self.state), str(self.backlog), NOW))

    def test_the_card_that_holds_a_deploy_has_a_name(self):
        self.assertEqual(board_view.held_by({'reason': f'{quest_board.VISUAL_WAIT} (a1b2)'}), 'a1b2')
        self.assertIsNone(board_view.held_by({'reason': 'next in line'}))

    def test_the_address_answers_and_without_a_snapshot_says_so(self):
        site = ui_routes.Site(str(self.state), str(self.backlog), str(self.state), None)
        self.assertEqual(ui_routes.READS['board'](site, 'owner', ''), (503, {'error': 'no_snapshot'}))
        (self.state / 'quest-board.json').write_text('[]')
        self.assertEqual(ui_routes.READS['board'](site, 'owner', '')[0], 503)
        self.card('q')
        self.view()
        self.enterContext(patch('board_view.time.time', return_value=NOW))
        code, got = ui_routes.READS['board'](site, 'owner', '')
        self.assertEqual((code, [c['id'] for c in got['lanes']['queued']]), (200, ['q']))
        self.assertTrue(edition.served('/api/ui/board'))


if __name__ == '__main__':
    unittest.main()

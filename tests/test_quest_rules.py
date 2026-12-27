import _util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import quest_rules
import scheduler

server = _util.load('quest_rules_server', f'{_util.CORE}/hub-web/server.py')
NOW = 1796354000
DAY = 86400


def run(qid, grade, closed_at, retry=False, climbed=(), end='done'):
    hist = [{'ts': closed_at - 600, 'event': 'launch'}]
    if retry:
        hist.append({'ts': closed_at - 300, 'event': 'retry'})
    hist.append({'ts': closed_at, 'event': end})
    return {'id': qid, 'grade': grade, 'round': 2 if retry else 1, 'climbed': list(climbed), 'history': hist}


class RulesTest(unittest.TestCase):
    def setUp(self):
        import quest_runner
        self.qr = quest_runner
        self.off = Path(self.enterContext(TemporaryDirectory())) / 'model-matrix.off'
        self.off.write_text('')           # the matrix is off by default, so crew_default counts; tests of the matrix change this themselves
        self.enterContext(patch.object(quest_runner, 'MATRIX_OFF', str(self.off)))

    def test_rules_follow_matrix(self):
        cfg = {'crew_default': {'simple': ['claude', 'sonnet'], 'dev': ['claude', 'sonnet']}, 'live_grades': ['simple', 'dev'],
               'ladder': {'models': {'claude': ['sonnet', 'opus'], 'codex': ['gpt-x']}, 'vendors': ['claude', 'codex']}}
        self.off.unlink()
        cell = lambda v, m: {'value': m, 'layer': 'mine', 'resolved_model': m, 'effort': 'high'}
        mx = {'simple': {'claude': cell('claude', 'opus')}, 'dev': {'claude': None, 'codex': cell('codex', 'gpt-x')}}
        with patch('model_matrix.matrix', lambda notes=None: mx), patch.object(self.qr, '_can_work', lambda v: True):
            by = {r['grade']: r for r in quest_rules.rules(cfg)}
            self.assertEqual(by['simple']['implementer'], {'vendor': 'claude', 'model': 'opus'})
            self.assertEqual(by['simple']['reviewer']['fallback'], ['claude', 'opus'])
            self.assertEqual(by['dev']['implementer'], {'vendor': 'codex', 'model': 'gpt-x'})
            # The rung to dev follows next_rung: crew_default[dev] (not the matrix), then a stronger model of the same vendor, then another vendor.
            self.assertEqual([(s['rung'], s['vendor'], s['model']) for s in by['simple']['ladder']],
                             [('grade', 'claude', 'sonnet'), ('model', 'claude', 'opus'), ('vendor', 'codex', 'gpt-x')])
            st, task = {'grade': 'simple', 'step': 'build', 'round': 1, 'history': []}, {'grade': 'simple'}
            seen = []
            for _ in range(3):                                                 # compared rung by rung with a real climb of the scheduler
                r = self.qr.next_rung(st, task, cfg)
                st.setdefault('climbed', []).append(r['rung'])
                st['crew'] = r['crew']
                seen.append(tuple(r['crew']))
            self.assertEqual(seen, [(s['vendor'], s['model']) for s in by['simple']['ladder']])
            mx['simple']['claude'] = cell('claude', 'sonnet')                  # changing the matrix changes the rules data
            self.assertEqual(quest_rules.rules(cfg)[0]['implementer']['model'], 'sonnet')
        self.off.write_text('')                                                # matrix off: back to crew_default
        self.assertEqual(quest_rules.rules(cfg)[1]['implementer'], {'vendor': 'claude', 'model': 'sonnet'})

    def test_rules_match_scheduler_json(self):
        cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
        by = {r['grade']: r for r in quest_rules.rules(cfg)}
        self.assertEqual(list(by), ['simple', 'dev', 'heavy', 'long'])
        for g, r in by.items():
            crew = cfg['crew_default'].get(g)
            self.assertEqual(r['implementer'], {'vendor': crew[0], 'model': crew[1]} if crew else None)
            self.assertEqual(r['timeout_min'], cfg['timeouts_min'].get(g, cfg['timeouts_min'].get(g + '_plan')))
            self.assertEqual(r['max_diff'], cfg['ladder']['max_diff'].get(g))
            self.assertEqual(r['max_rounds'], cfg['max_rounds'])
            self.assertEqual(r['live'], g in cfg['live_grades'])
            self.assertEqual(r['est_5h'], cfg['gate']['est_5h'].get(g))

    def test_ladder_matches_runner_on_fixture_with_matrix(self):
        cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
        self.off.unlink()                                                      # matrix on: use its layers as they are now
        with patch.object(self.qr, '_can_work', lambda v: True):
            for r in quest_rules.rules(cfg):
                if r['grade'] not in quest_rules.RUN_GRADES or not r['implementer']:
                    continue
                st, task, seen = {'grade': r['grade'], 'step': 'build', 'round': 1, 'history': []}, {'grade': r['grade']}, []
                self.assertEqual(tuple(self.qr._impl(dict(st), task, cfg)),
                                 (r['implementer']['vendor'], r['implementer']['model']))
                for _ in r['ladder']:
                    nx = self.qr.next_rung(st, task, cfg)
                    st.setdefault('climbed', []).append(nx['rung'])
                    st['crew'] = nx['crew']
                    seen.append((nx['rung'], *nx['crew']))
                self.assertEqual(seen, [(s['rung'], s['vendor'], s['model']) for s in r['ladder']], r['grade'])

    def test_reviewer_and_ladder_follow_runner(self):
        cfg = {'crew_default': {'simple': ['claude', 'sonnet'], 'dev': ['claude', 'opus']}, 'live_grades': ['simple', 'dev'],
               'ladder': {'models': {'claude': ['sonnet', 'opus']}, 'vendors': ['claude', 'codex']}}
        by = {r['grade']: r for r in quest_rules.rules(cfg)}
        self.assertEqual(by['simple']['reviewer']['fallback'], ['claude', 'opus'])    # same-vendor review: one level higher (_same_vendor_model)
        self.assertEqual(by['simple']['reviewer']['order'], ['codex'])   # no review_vendors: use ladder.vendors
        self.assertEqual(by['dev']['reviewer']['fallback'], ['claude', 'opus'])
        self.assertEqual([s['rung'] for s in by['simple']['ladder']], ['grade', 'vendor'])
        self.assertEqual(by['simple']['ladder'][0]['model'], 'opus')
        self.assertEqual([s['rung'] for s in by['dev']['ladder']], ['vendor'])      # heavy is not live: no higher grade
        cfg['crew_default']['dev'] = ['claude', 'sonnet']
        cfg['live_grades'] = ['simple']
        self.assertEqual([s['rung'] for s in quest_rules.rules(cfg)[1]['ladder']], ['model', 'vendor'])


class StatsTest(unittest.TestCase):
    def test_counts_window_and_costs(self):
        runs = [('done', run('a', 'simple', NOW - DAY)),
                ('done', run('b', 'simple', NOW - 2 * DAY, retry=True, climbed=['grade'])),
                ('parked', run('c', 'simple', NOW - 3 * DAY, retry=True, climbed=['model', 'vendor'], end='park')),
                ('done', run('old', 'simple', NOW - 8 * DAY)),
                ('done', run('d', 'dev', NOW - DAY))]
        ledgers = {'a': {'equiv_usd_total': 1.0, 'unpriced': {}}, 'b': {'equiv_usd_total': 3.0, 'unpriced': {}},
                   'c': {'equiv_usd_total': 0.2, 'unpriced': {'codex': {'no price': 1}}}, 'old': {'equiv_usd_total': 99.0}}
        st = quest_rules.stats(runs, ledgers, NOW)
        s = st['simple']
        self.assertEqual((s['closed'], s['parked'], s['first_pass'], s['first_pass_pct'], s['climbs']), (3, 1, 1, 33, 3))
        self.assertEqual((s['priced'], s['unpriced'], s['avg_usd']), (2, 1, 2.0))
        self.assertEqual((st['dev']['closed'], st['dev']['unpriced'], st['dev']['avg_usd']), (1, 1, None))
        for g in ('heavy', 'long'):
            self.assertEqual(st[g]['closed'], 0)
            self.assertIsNone(st[g]['first_pass_pct'])

    def test_parked_without_retry_is_not_a_first_pass(self):
        runs = [('done', run('a', 'simple', NOW - DAY)),
                ('parked', run('b', 'simple', NOW - 2 * DAY, end='park'))]
        s = quest_rules.stats(runs, {}, NOW)['simple']
        self.assertEqual((s['closed'], s['parked'], s['first_pass'], s['first_pass_pct']), (2, 1, 1, 50))

    def test_load_reads_files_and_empty_shows_no_quests(self):
        with TemporaryDirectory() as temp:
            for sub, st in (('done', run('a', 'dev', NOW - DAY)), ('parked', run('b', 'dev', NOW - DAY, end='park'))):
                p = Path(temp, 'quest-runs', sub)
                p.mkdir(parents=True, exist_ok=True)
                (p / (st['id'] + '.json')).write_text(json.dumps(st))
            Path(temp, 'quest-events.jsonl').write_text(
                json.dumps({'id': 'a', 'field': 'ledger', 'ledger': {'equiv_usd_total': 0.5, 'unpriced': {}}}) + '\nbad\n')
            out = quest_rules.load(temp, scheduler.load_config(_util.fixture_config('scheduler.json')), NOW)
            by = {g['grade']: g['recent'] for g in out['grades']}
            self.assertEqual((by['dev']['closed'], by['dev']['parked'], by['dev']['avg_usd'], by['dev']['unpriced']), (2, 1, 0.5, 1))
            self.assertEqual(by['simple']['closed'], 0)
        html = Path(_util.CORE, 'hub-web', 'quest.html').read_text()
        self.assertIn("tr('tuned.empty')", html)          # the words live in the page's English string table
        self.assertEqual(_strings()['tuned.empty'], 'No quests yet')


def _strings():
    return json.loads(Path(_util.CORE, 'hub-web', 'i18n', 'quest', 'strings.en.json').read_text(encoding='utf-8'))


class ReviewBoxPageTest(unittest.TestCase):
    def setUp(self):
        self.html = Path(_util.CORE, 'hub-web', 'quest.html').read_text()

    def test_status_box_only_while_latest_review_rejects(self):
        self.assertIn("revSt.outcome === 'reject'", self.html)       # latest review stage decides
        self.assertIn("(latestRej ? rv : '')", self.html)
        self.assertNotIn("g.round > 1 || review.verdict", self.html)  # no longer shown just because round > 1

    def test_timeline_review_rows_collapse_behind_underlined_toggle(self):
        self.assertIn('.pop ol.tl button.fold{', self.html)
        self.assertIn("logOpen.has(kb) ? '<div class=\"rv zh\">", self.html)
        self.assertIn("tr('timeline.notes', {n: nt.length})", self.html)
        self.assertEqual(_strings()['timeline.notes'], ['Notes · not blocking · {n} note', 'Notes · not blocking · {n} notes'])
        self.assertIn('data-act="log" data-log="', self.html)


class RouteTest(unittest.TestCase):
    def test_anonymous_and_local_get_nothing(self):
        with TemporaryDirectory() as temp, patch.object(server, 'STATE_DIR', temp):
            handler = Mock(path='/api/quest-rules')
            handler.who.return_value = (None, False)
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 403)
            handler.who.return_value = ('local', True)
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 403)
            handler.who.return_value = ('owner', True)
            server.Handler.do_GET(handler)
            status, payload, _ = handler._send.call_args.args
            self.assertEqual(status, 200)
            self.assertEqual([g['grade'] for g in json.loads(payload)['grades']], ['simple', 'dev', 'heavy', 'long'])


if __name__ == '__main__':
    unittest.main()

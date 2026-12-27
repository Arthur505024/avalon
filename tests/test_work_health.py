"""Did the work succeed (orchestration/heal.py part 1b, c_work in checks.py): groups by shape of failure, an incident at the second failure,
parsing of nightly records and systemd units, notes in the morning summary, waiting for files that others change, verified_fixed only with
evidence. Ledgers, dispatch records, systemctl output and AI tools are all fake; no real state is touched."""
import _util  # noqa: F401  (replaces HOME, extends the path)
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import heal
import checks

NOW = 1796131000          # 2026-12-01 21:16 in Taipei
NIGHT_LOG = """2026-12-01T12:49:59+00:00 gate: {"go": true, "evening": true, "orchestrator": "agclaude"}
2026-12-01T12:49:59+00:00 start: Night maintenance, orchestrator agclaude (claude-opus-5-5-high), stop in 10501s, delegate gemini
Waiting for the test run.
Meanwhile, drafting the step 2 spec.
2026-12-01T13:00:04+00:00 end: exit 1 after 605s
"""
NOSUM = '# 夜間維護 2026-12-01\n\n**沒有留下摘要**(session 結束碼 1,605 秒)。看記錄:/x/2026-12-01.log\n'


def job(to, frm, start, secs, ok, mode='read', kind='review', exit=None, reply='', error=None, stopped=False):
    """One job as (ledger row, dispatch record row)."""
    exit = exit if exit is not None else (0 if ok else 1)
    led = {'to': to, 'frm': frm, 'kind': kind, 'mode': mode, 'model': 'm', 'seconds': secs, 'ok': ok, 'stopped': stopped,
           'ts': int(start + secs)}
    if error:
        led['error'] = error
    disp = {'ts': start, 'from': frm, 'to': to, 'mode': mode, 'model': 'm', 'seconds': secs, 'exit': exit, 'reply': reply, 'error': error}
    return led, disp


def rows_of(*jobs, now=NOW):
    return heal.job_rows(now, ledger=[j[0] for j in jobs], dispatch=[j[1] for j in jobs])


TODAY = [job('gemini', 'claude', NOW - 37000, 600.1, False, exit=124, reply='(超過 600 秒沒有完成)'),
         job('agclaude', 'avalon-night', NOW - 1601, 604.7, False, mode='work', kind='chore', reply='Meanwhile, drafting the step 2 spec.'),
         job('gemini', 'claude', NOW - 30000, 759.0, True),
         job('gemini', 'exam', NOW - 20000, 300.1, False, kind='exam', exit=124),
         job('gemini', 'exam', NOW - 19000, 300.1, False, kind='exam', exit=124)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        st = self.st = f'{self.tmp}/state'
        os.makedirs(f'{st}/nightly')
        for k, v in {'STATE': st, 'INCIDENTS': f'{st}/incidents.json', 'EVENTS': f'{st}/incidents.jsonl', 'CURSOR': f'{st}/cur',
                     'LOCK': f'{st}/heal.lock', 'OFF': f'{st}/heal.off', 'BACKLOG': f'{self.tmp}/tasks.json',
                     'LEDGER': f'{st}/ledger.jsonl', 'DISPATCH_LOG': f'{st}/dispatch.jsonl', 'NIGHTLY': f'{st}/nightly'}.items():
            p = mock.patch.object(heal, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.busy = set()
        self.moved = []
        p = mock.patch.dict(heal.HOOKS, {'unit_results': lambda now=None, window=0: [], 'busy_paths': lambda **k: set(self.busy),
                                         'changed_since': lambda files, ts: list(self.moved)})
        p.start()
        self.addCleanup(p.stop)

        def no_dispatch(*a, **k):
            raise AssertionError('a real agent call was attempted')
        p = mock.patch.object(heal, 'DISPATCH_RUNNER', no_dispatch)
        p.start()
        self.addCleanup(p.stop)

    def write_logs(self, jobs):
        with open(heal.LEDGER, 'w') as f:
            f.writelines(json.dumps(j[0]) + '\n' for j in jobs)
        with open(heal.DISPATCH_LOG, 'w') as f:
            f.writelines(json.dumps(j[1]) + '\n' for j in jobs)

    def night(self, log=NIGHT_LOG, summary=NOSUM, date='2026-12-01'):
        open(f'{self.st}/nightly/{date}.log', 'w').write(log)
        if summary is not None:
            open(f'{self.st}/nightly/{date}.md', 'w').write(summary)

    def scan(self, d, jobs=(), runs=None, units=(), now=NOW):
        return heal.scan(d, now=now, journal=[], checks={'checks': []}, services=[],
                         work={'rows': rows_of(*jobs, now=now), 'runs': heal.nightly_runs(now) if runs is None else runs, 'units': list(units)})

    def items(self, d, kind=None):
        return [i for i in d['items'].values() if kind in (None, i['kind'])]


class Shapes(Base):
    def test_stop_point(self):
        self.assertEqual([heal.stop_point(s) for s in (600.1, 604.7, 586, 614.9, 584, 616, 100, 300.1, 1199)],
                         [600, 600, 600, 600, None, None, None, 300, 1200])

    def test_shape_precedence(self):
        r = {'secs': 604.7, 'exit': 1, 'text': 'whatever', 'error': None}
        self.assertEqual(heal.job_shape(r), 'stop@600s')                 # the exit code does not matter: a killed job may show 1, 124 or 143
        self.assertEqual(heal.job_shape(dict(r, exit=124)), 'stop@600s')
        self.assertEqual(heal.job_shape(dict(r, error='quota_exhausted')), 'quota')     # dispatch's own label comes first
        self.assertEqual(heal.job_shape({'secs': 40, 'exit': 1, 'text': 'HTTP 401 Unauthorized'}), 'unauthorized')
        self.assertEqual(heal.job_shape({'secs': 40, 'exit': 1, 'text': 'model not found'}), 'not found')
        self.assertEqual(heal.job_shape({'secs': 40, 'exit': 1, 'text': '429 Third-party quota reached'}), 'quota')
        self.assertEqual(heal.job_shape({'secs': 40, 'exit': 124, 'text': ''}), 'timeout')
        self.assertEqual(heal.job_shape({'secs': 40, 'exit': 3, 'text': 'boom'}), 'exit 3')

    def test_join_ledger_and_dispatch(self):
        rows = rows_of(*TODAY)
        self.assertEqual(len(rows), 5)                                     # one row per job, no duplicates
        r = next(r for r in rows if r['agent'] == 'agclaude')
        self.assertEqual((r['exit'], r['secs'], r['mode'], r['frm'], r['ok']), (1, 604.7, 'work', 'avalon-night', False))
        self.assertIn('step 2 spec', r['text'])
        only_ledger = heal.job_rows(NOW, ledger=[TODAY[0][0]], dispatch=[])
        only_disp = heal.job_rows(NOW, ledger=[], dispatch=[TODAY[0][1]])
        self.assertEqual((only_ledger[0]['ok'], only_disp[0]['ok'], only_disp[0]['exit']), (False, False, 124))
        old = heal.job_rows(NOW, ledger=[job('gemini', 'claude', NOW - 49 * 3600, 600, False)[0]], dispatch=[])
        self.assertEqual(old, [])                                          # older than 48 hours

    def test_join_tolerates_different_requester_names(self):
        a = job('claude', 'avalon (self-improvement)', NOW - 500, 65.0, True)
        b = job('claude', 'arthur', NOW - 500, 65.8, True)
        self.assertEqual(len(heal.job_rows(NOW, ledger=[a[0]], dispatch=[b[1]])), 1)


class Grouping(Base):
    def test_second_occurrence_triggers(self):
        d = heal.load()
        one = [job('gemini', 'claude', NOW - 5000, 30, False, reply='quota exceeded')]
        self.scan(d, one)
        self.assertEqual(self.items(d, 'jobs'), [])                        # the first time is not an incident yet
        two = one + [job('gemini', 'claude', NOW - 3000, 31, False, reply='429 quota')]
        self.scan(d, two)
        [inc] = self.items(d, 'jobs')
        self.assertEqual((inc['count'], inc['shape'], inc['status'], inc['triage']), (2, 'quota', 'open', 'real'))
        self.scan(d, two, now=NOW + 900)                                   # scanning the same data again leaves the count as it is
        self.assertEqual(inc['count'], 2)
        self.scan(d, two + [job('gemini', 'claude', NOW - 100, 29, False, reply='quota')], now=NOW + 1800)
        self.assertEqual(inc['count'], 3)

    def test_different_shapes_or_agents_do_not_group(self):
        d = heal.load()
        self.scan(d, [job('gemini', 'claude', NOW - 5000, 30, False, reply='quota'),
                      job('gemini', 'claude', NOW - 3000, 30, False, reply='model not found'),
                      job('claude', 'gemini', NOW - 2000, 30, False, reply='model not found')])
        self.assertEqual(self.items(d, 'jobs'), [])

    def test_same_stop_point_across_agents_is_one_incident(self):
        d = heal.load()
        self.scan(d, TODAY)
        [inc] = self.items(d, 'jobs')
        self.assertEqual(inc['key'], '*|*|stop@600s')
        self.assertEqual((inc['agents'], inc['stop_at'], inc['count'], inc['recurring']), (['agclaude', 'gemini'], 600, 2, True))
        self.assertIn('600.1 s', inc['evidence'])                          # the evidence has every row and its seconds
        self.assertIn('604.7 s', inc['evidence'])
        self.assertIn('avalon-night -> agclaude', inc['evidence'])
        self.assertIn('759.0 s', inc['evidence'])                          # a success past 600 seconds by the same vendor, for comparison

    def test_test_exam_and_stopped_jobs_are_excluded(self):
        d = heal.load()
        self.scan(d, [job('gemini', 'exam', NOW - 5000, 300.1, False, kind='exam', exit=124),
                      job('gemini', 'exam', NOW - 4000, 300.1, False, kind='exam', exit=124),
                      job('claude', 'test', NOW - 3000, 3, False, kind='chore'),
                      job('claude', 'test', NOW - 2000, 3, False, kind='chore'),
                      job('claude', 'arthur', NOW - 1000, 44, False, kind='chat', stopped=True),
                      job('claude', 'arthur', NOW - 500, 44, False, kind='chat', stopped=True)])
        self.assertEqual(self.items(d), [])


class NightRuns(Base):
    def test_parse_and_incident_with_summary_note(self):
        self.night()
        [r] = heal.nightly_runs(NOW)
        self.assertEqual((r['rc'], r['secs'], r['allowed'], r['evening'], r['agent'], r['shape'], r['no_summary']),
                         (1, 605, 10501, True, 'agclaude', 'stop@600s', True))
        d = heal.load()
        self.scan(d, TODAY)
        [inc] = self.items(d, 'run')
        self.assertEqual((inc['unit'], inc['doc'], inc['status']), ('avalon-nightly-evening.service', 'nightly/2026-12-01.md', 'open'))
        self.assertIn('no summary was written', inc['title'])
        self.assertIn('exit 1 after 605 s of 10501 s allowed', inc['title'])
        self.assertTrue(inc['recurring'])                                  # the same shape as stop@600s across jobs
        self.assertEqual(inc['related'], self.items(d, 'jobs')[0]['id'])
        text = open(f'{self.st}/nightly/2026-12-01.md').read()
        self.assertTrue(text.startswith(NOSUM))                            # the original summary stays
        self.assertIn(inc['id'], text)
        self.scan(d, TODAY, now=NOW + 900)
        self.assertEqual(open(f'{self.st}/nightly/2026-12-01.md').read().count(inc['id']), 1)   # written only once
        self.assertEqual(oct(os.stat(f'{self.st}/nightly/2026-12-01.md').st_mode & 0o777), '0o600')

    def test_missing_summary_is_created(self):
        self.night(summary=None)
        d = heal.load()
        self.scan(d)
        [inc] = self.items(d, 'run')
        text = open(f'{self.st}/nightly/2026-12-01.md').read()
        self.assertTrue(text.startswith('# 夜間維護 2026-12-01'))
        self.assertIn(inc['id'], text)

    def test_clean_running_and_full_length_runs_are_not_failures(self):
        ok = NIGHT_LOG.replace('end: exit 1 after 605s', 'end: exit 0 after 9000s')
        for log, summ in ((ok, '# done\n'), (NIGHT_LOG.rsplit('\n', 2)[0] + '\n', None),
                          (NIGHT_LOG.replace('end: exit 1 after 605s', 'end: exit 124 after 10501s (hard stop at the time limit)'), '# done\n')):
            self.night(log, summ)
            r = heal.nightly_runs(NOW)[0]
            self.assertIsNone(r['shape'], log)

    def test_missing_summary_note_belongs_to_the_matching_run(self):
        second = '2026-12-01T13:11:36+00:00 start: Night maintenance, orchestrator gemini (g), stop in 9203s, delegate gemini\n'
        self.night(NIGHT_LOG + second)
        a, b = heal.nightly_runs(NOW)
        self.assertEqual((a['no_summary'], b['no_summary'], b['shape']), (True, False, None))   # the second session is still running

    def test_dry_run_logs_are_ignored(self):
        open(f'{self.st}/nightly/2026-12-01-dry.log', 'w').write(NIGHT_LOG)
        self.assertEqual(heal.nightly_runs(NOW), [])


class Units(Base):
    SHOW = ('Result=exit-code\nExecMainExitTimestamp=@{t}\nExecMainStatus=2\nId=avalon-backup.service\nActiveState=failed\n\n'
            'Result=success\nExecMainExitTimestamp=@{t}\nExecMainStatus=0\nId=avalon-checks.service\nActiveState=inactive\n')
    JOURNAL = ('{t}.100 host systemd[1]: avalon-nightly-evening.service: Main process exited, code=exited, status=1/FAILURE\n'
               "{t}.200 host systemd[1]: avalon-nightly-evening.service: Failed with result 'exit-code'.\n"
               "{t}.300 host systemd[1]: hub-web.service: Failed with result 'exit-code'.\n")

    def fake_run(self, args, timeout=60, **kw):
        t = NOW - 600
        out = {'list-units': 'avalon-backup.service loaded failed failed Backup\navalon-checks.service loaded inactive dead Checks\n',
               'show': self.SHOW.format(t=t)}.get(args[2], '') if args[0] == 'systemctl' else self.JOURNAL.format(t=t)
        return subprocess.CompletedProcess(args, 0, out, '')

    def test_unit_failure_parsing(self):
        with mock.patch.object(heal, 'run', self.fake_run):
            res = heal.unit_results(NOW)
        by = {x['unit']: x for x in res}
        self.assertEqual(set(by), {'avalon-backup.service', 'avalon-checks.service', 'avalon-nightly-evening.service'})   # hub-web is not here
        self.assertEqual((by['avalon-backup.service']['result'], by['avalon-backup.service']['status']), ('exit-code', '2'))
        self.assertEqual(by['avalon-nightly-evening.service']['status'], '1')     # a transient unit: filled in from the journal
        self.assertFalse(heal.unit_failed(by['avalon-checks.service']))
        d = heal.load()
        self.scan(d, units=res)
        titles = sorted(i['title'] for i in self.items(d, 'unit'))
        self.assertEqual(len(titles), 2)
        self.assertIn('avalon-backup.service (exit-code exit 2)', titles[0])
        self.scan(d, units=res, now=NOW + 900)
        self.assertEqual([i['count'] for i in self.items(d, 'unit')], [1, 1])     # the same failure is not counted twice
        later = [{'unit': 'avalon-backup.service', 'ts': NOW + 1000, 'result': 'success', 'status': '0'}]
        self.scan(d, units=later, now=NOW + 1800)
        inc = next(i for i in self.items(d, 'unit') if i['unit'] == 'avalon-backup.service')
        self.assertEqual(inc['status'], 'verified_fixed')


class Verify(Base):
    def test_verified_fixed_only_with_evidence(self):
        d = heal.load()
        self.scan(d, TODAY)
        [inc] = self.items(d, 'jobs')
        last = NOW - 1601 + 605           # end time of the last failure
        for j in (job('agclaude', 'claude', last + 100, 300, True),            # did not run past the old point of failure
                  job('claude', 'arthur', last + 100, 900, True),              # another vendor
                  job('agclaude', 'claude', last - 2000, 900, True),           # before the last failure
                  job('agclaude', 'claude', last + 100, 900, False, reply='x'),  # did not succeed
                  job('agclaude', 'test', last + 100, 900, True)):             # test site
            self.scan(d, TODAY + [j], now=NOW + 1000)
            self.assertNotEqual(inc['status'], 'verified_fixed', j)
        self.scan(d, TODAY + [job('agclaude', 'claude', last + 200, 700, True)], now=NOW + 2000)
        self.assertEqual(inc['status'], 'verified_fixed')
        self.assertIn('past the old failure point (600 s)', inc['verified']['evidence'])
        self.assertEqual(heal.summary(d, now=NOW + 2000)[0]['verified'], inc['verified']['evidence'])

    def test_run_verified_by_later_clean_run(self):
        self.night()
        d = heal.load()
        self.scan(d)
        [inc] = self.items(d, 'run')
        later = NIGHT_LOG + ('2026-12-01T14:00:00+00:00 gate: {"evening": true}\n'
                             '2026-12-01T14:00:00+00:00 start: Night maintenance, orchestrator gemini (g), stop in 5000s, delegate gemini\n'
                             '2026-12-01T15:00:00+00:00 end: exit 0 after 3600s\n')
        self.night(later, NOSUM)
        self.scan(d, now=NOW + 8000)
        self.assertEqual(inc['status'], 'verified_fixed')
        self.assertIn('3600 s', inc['verified']['evidence'])

    def test_not_verified_by_time_alone(self):
        d = heal.load()
        self.scan(d, TODAY)
        [inc] = self.items(d, 'jobs')
        self.scan(d, TODAY, now=NOW + 3 * 86400)
        self.assertEqual(inc['status'], 'open')
        self.scan(d, [], now=NOW + 8 * 86400)
        self.assertEqual(inc['status'], 'resolved')                         # not seen for 7 days: closed, but not counted as verified
        self.assertNotIn('verified', inc)


class Pipeline(Base):
    """jobs / run incidents: diagnosis (with rows and seconds) → root cause rules → fix → only `verifying` after the deploy. All fake."""
    def setUp(self):
        super().setUp()
        self.repo = f'{self.tmp}/repo'
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}
        subprocess.run(['git', 'init', '-q', '-b', 'main', self.repo], check=True, env=env)
        subprocess.run(['git', '-C', self.repo, 'commit', '-q', '--allow-empty', '-m', 'init'], check=True, env=env)
        p = mock.patch.object(heal, 'CORE', self.repo)
        p.start()
        self.addCleanup(p.stop)
        self.calls, self.prompts = [], []
        self.dg = {'cause': 'agy stops at 600 s because of X', 'transient': False, 'forbidden': False, 'fix': 'change Y',
                   'files': ['skills/dispatch/dispatch'], 'est_lines': 4, 'confidence': 'high', 'arthur_needed': '',
                   'root_cause_evidence': 'dispatch:812 passes --timeout 600; agy log line E 429', 'parameter_only': False}

        def runner(agent, prompt, mode='read', kind='review', worktree=False, timeout=0):
            self.calls.append((agent, mode, kind))
            self.prompts.append(prompt)
            return {'ok': True, 'reply': '```json\n' + json.dumps(self.dg) + '\n```'}      # only the diagnosis; the repair is the scheduler's work
        for k, v in (('DISPATCH_RUNNER', runner), ('spare_agents', lambda exclude=(): ['gemini', 'agclaude', 'claude']),
                     ('choose', lambda kind, exclude=(), prefer_not=(): next(a for a in ('gemini', 'agclaude', 'claude') if a not in exclude and a not in prefer_not))):
            p = mock.patch.object(heal, k, v)
            p.start()
            self.addCleanup(p.stop)

    def incident(self):
        d = heal.load()
        self.scan(d, TODAY)
        return d, self.items(d, 'jobs')[0]

    def finish_card(self, d, now):
        """Pretend that the scheduler finished the repair card (status done), then let heal look again."""
        data = heal.rjson(heal.BACKLOG)
        for t in data['tasks']:
            t['status'], t['summary'] = 'done', 'scheduler: live at v1'
        heal.wjson(heal.BACKLOG, data)
        heal.card_progress(d, now=now)

    def test_diagnosis_evidence_and_rule_then_card_then_verifying_not_fixed(self):
        d, inc = self.incident()
        heal.process(d, now=NOW + 100)
        p = self.prompts[0]
        self.assertIn('600.1 s', p)
        self.assertIn('604.7 s', p)
        self.assertIn('ROOT-CAUSE diagnosis is mandatory', p)
        self.assertIn('root_cause_evidence', p)
        self.assertEqual(inc['status'], 'queued_for_system', inc['history'])    # a card is open and the scheduler has it
        self.assertEqual(self.calls, [('gemini', 'read', 'review')])
        self.assertEqual(inc['diagnosis']['root_cause_evidence'], self.dg['root_cause_evidence'])
        (card,) = heal.rjson(heal.BACKLOG)['tasks']
        self.assertEqual(card['contract']['allowed_paths'], ['skills/dispatch/dispatch'])
        self.finish_card(d, NOW + 200)
        self.assertEqual(inc['status'], 'verifying')                           # the card is done, but the problem does not count as fixed yet
        rows = TODAY + [job('agclaude', 'claude', NOW + 500, 650, True)]  # ran past the old point of failure: evidence
        self.scan(d, rows, now=NOW + 1300)
        self.assertEqual(inc['status'], 'verified_fixed')

    def test_recurrence_after_fix_reopens(self):
        d, inc = self.incident()
        heal.process(d, now=NOW + 100)
        self.finish_card(d, NOW + 200)
        self.assertEqual(inc['status'], 'verifying')
        self.scan(d, TODAY + [job('gemini', 'claude', NOW + 200, 600.3, False, exit=124)], now=NOW + 1000)
        self.assertEqual((inc['status'], inc['count']), ('open', 3))

    def test_no_root_cause_evidence_means_no_repair(self):
        self.dg['root_cause_evidence'] = ''
        self.dg['parameter_only'] = True
        d, inc = self.incident()
        heal.process(d, now=NOW + 100)
        self.assertEqual([c[1] for c in self.calls], ['read'])             # only the diagnosis, no repair
        self.assertEqual(inc['status'], 'open')
        heal.process(d, now=NOW + 100 + 3600)
        self.assertEqual(inc['status'], 'queued_for_system')
        task = next(t for t in heal.rjson(heal.BACKLOG)['tasks'] if t['id'] == inc['backlog_task'])
        self.assertEqual(task['owner'], 'system')
        self.assertEqual([c[1] for c in self.calls], ['read', 'read'])

    def test_defer_while_another_change_touches_the_area(self):
        self.busy = {'skills/dispatch/dispatch'}
        d, inc = self.incident()
        heal.process(d, now=NOW + 100)
        self.assertEqual(self.calls, [])                                   # no diagnosis, no repair
        self.assertEqual(inc['status'], 'waiting')
        self.assertTrue(inc['note'].startswith('waiting: another change in progress'))
        self.assertEqual(heal.summary(d, now=NOW + 100)[0]['note'], inc['note'])
        heal.process(d, now=NOW + 1000)                                    # still being changed: keep waiting
        self.assertEqual((inc['status'], self.calls), ('waiting', []))
        self.busy, self.moved = set(), ['9b9287d']                         # the others did change those files: wait for evidence, no second repair
        heal.process(d, now=NOW + 2000)
        self.assertEqual(inc['status'], 'verifying')
        self.assertEqual(self.calls, [])

    def test_defer_ends_without_change_goes_back_to_open(self):
        self.busy = {'orchestration/scheduler.py'}
        d, inc = self.incident()
        heal.process(d, now=NOW + 100)
        self.assertEqual(inc['status'], 'waiting')
        self.busy = set()
        heal.process(d, now=NOW + 2000)
        self.assertIn(inc['status'], ('verifying', 'diagnosing', 'queued_for_system'))  # back to open, and handled in the same round
        self.assertNotEqual(self.calls, [])

    def test_defer_after_diagnosis_opens_no_card_until_the_area_is_free(self):
        d, inc = self.incident()
        inc['files'] = []                                                  # nobody can tell beforehand what it will touch
        self.busy = {'skills/dispatch'}                                    # folders count too
        heal.process(d, now=NOW + 100)
        self.assertEqual([c[1] for c in self.calls], ['read'])
        self.assertEqual(inc['status'], 'waiting')
        self.assertIsNone(heal.rjson(heal.BACKLOG))                        # someone is still changing it: no card
        self.busy = set()
        heal.process(d, now=NOW + 2000)
        self.assertEqual(inc['status'], 'queued_for_system')
        self.assertEqual(len(heal.rjson(heal.BACKLOG)['tasks']), 1)


class BusyPaths(unittest.TestCase):
    """Real git in a temporary repository: uncommitted changes and commits of the last hour, without the job's own branch."""
    def test_busy_paths(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}
        g = lambda *a: subprocess.run(['git', '-C', tmp, *a], check=True, env=env, capture_output=True)
        g('init', '-q', '-b', 'main')
        os.makedirs(f'{tmp}/skills/dispatch')
        open(f'{tmp}/a.py', 'w').write('1\n')
        open(f'{tmp}/skills/dispatch/dispatch', 'w').write('1\n')
        g('add', '-A')
        g('commit', '-qm', 'init', '--date=2000-01-01T00:00:00')
        old = {**env, 'GIT_COMMITTER_DATE': '2000-01-01T00:00:00'}
        subprocess.run(['git', '-C', tmp, 'commit', '-q', '--amend', '--no-edit'], check=True, env=old)
        with mock.patch.object(heal, 'CORE', tmp):
            self.assertEqual(heal.busy_paths(), set())                     # an old commit, no changes
            open(f'{tmp}/a.py', 'w').write('2\n')
            self.assertEqual(heal.busy_paths(), {'a.py'})
            g('checkout', '-q', '-b', 'avalon/wt-x')
            open(f'{tmp}/skills/dispatch/dispatch', 'w').write('2\n')
            g('commit', '-qam', 'fix')
            self.assertEqual(heal.busy_paths(), {'a.py', 'skills/dispatch/dispatch'})
            self.assertEqual(heal.busy_paths(exclude_branch='avalon/wt-x'), set())   # its own branch does not count
            with mock.patch.dict(heal.HOOKS, {'busy_paths': heal.busy_paths}):
                self.assertEqual(heal.busy_overlap(['skills/dispatch']), ['skills/dispatch'])


class WorkCheck(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(checks, 'STATE', self.st)
        p.start()
        self.addCleanup(p.stop)

    def test_recent_work_check(self):
        self.write_logs([job('gemini', 'claude', NOW - 3000, 50, True), job('claude', 'gemini', NOW - 2000, 20, True)])
        with mock.patch.object(heal.time, 'time', lambda: NOW), mock.patch.object(checks.time, 'time', lambda: NOW):
            self.assertEqual(checks.c_work(), (True, '2 / 2 jobs succeeded in 24 h'))
            self.write_logs(TODAY[1:] + [job('gemini', 'claude', NOW - 5000, 600.1, False, exit=124)] + [job('gemini', 'claude', NOW - 100 - i, 10, True) for i in range(10)])
            self.night()                                                   # old nightly records left on disk do not count in this check either
            ok, detail = checks.c_work()
        self.assertFalse(ok)
        self.assertIn('recurring: stop@600s x2 (agclaude, gemini)', detail)
        self.assertNotIn('failed runs', detail)
        self.assertTrue(detail.startswith('11 / 13 jobs succeeded'), detail)    # the two exam rows do not count

    def test_registered(self):
        self.assertIn(('work', 'Recent work succeeded'), [(k, n) for k, n, _ in checks.CHECKS])
        self.assertIn('work', heal.SKIP_CHECKS)                            # each shape is already an incident of its own


if __name__ == '__main__':
    unittest.main()

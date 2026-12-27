"""Every step leaves a record (stages), written to the work list and review-notes.jsonl at the close and shown by quest_board. Fake files."""
import _util  # noqa: F401
import contextlib, json, os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import unittest

import paths
import quest_board
import quest_requests
import quest_runner as qr
import scheduler
from test_quest_runner import Base, NOW, WT, task
import test_quest_requests as tqr
import test_confirm_before_deploy as tcbd

FIELDS = {'step', 'round', 'actor', 'started', 'ended', 'seconds', 'outcome', 'summary', 'log'}
NOTES = ('**備註(不擋合併)**\n1. main 版比對會誤判\n2. 命名可以更清楚\n- 少一個邊界測試\n- 註解過時\n\nVERDICT: ACCEPT\n')


class Stages(Base):
    def walk(self, review=NOTES):
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 0, f'改好了\n\n第二行摘要\n最後一行\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\n')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n',
                    'diff': '+x\n', 'rev-parse': 'abc1234\n', 'log': '2226035\n'}
        self.step(now=NOW + 60)                                   # build → scope
        self.step(now=NOW + 61)                                   # scope → test
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(quota={'codex': True}, now=NOW + 120)           # test → review
        self.finish('t1', 0, review)
        return self.step(now=NOW + 200)

    def notes_file(self):
        p = os.path.join(paths.STATE, 'review-notes.jsonl')
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def test_full_run_records_seven_stages_backlog_and_notes(self):
        self.walk()
        self.step(now=NOW + 210)                                  # merge
        self.finish('t1', 0, 'Ran 5 tests in 1.0s\nOK\n')
        self.step(now=NOW + 300)                                  # verify → done
        self.step(now=NOW + 301)                                  # done
        st = json.load(open(os.path.join(qr.state_dir('done'), 't1.json')))
        s = st['stages']
        self.assertEqual([x['step'] for x in s], ['build', 'scope', 'test', 'review', 'merge', 'verify', 'confirm'])
        for x in s:
            self.assertTrue(FIELDS <= set(x), x)
            self.assertEqual(x['seconds'], x['ended'] - x['started'])
            self.assertGreaterEqual(x['seconds'], 0)
            self.assertEqual(x['outcome'], 'ok')
        self.assertEqual((s[0]['seconds'], s[2]['seconds'], s[3]['seconds']), (60, 59, 80))
        self.assertIn('1 file(s), +3 -1', s[0]['summary'])
        self.assertIn('最後一行', s[0]['summary'])
        self.assertTrue(s[0]['actor'].startswith('claude'))
        self.assertEqual(s[2]['summary'], '12 tests OK (3.5s); limit 900 s (fallback)')
        self.assertTrue(s[2]['log'].endswith('.log'))
        self.assertEqual(s[3]['actor'], 'codex')
        self.assertIn('VERDICT: ACCEPT', s[3]['summary'])
        self.assertEqual(len(s[3]['notes']), 4)
        self.assertEqual(s[3]['notes'][0], 'main 版比對會誤判')
        self.assertEqual(s[4]['summary'], 'merged at 2226035')
        self.assertEqual(s[6]['actor'], 'auto')
        self.assertEqual(self.backlog_task()['stages'][3]['notes'], s[3]['notes'])
        rows = self.notes_file()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['card'], rows[0]['round'], rows[0]['reviewer'], len(rows[0]['notes'])), ('t1', 1, 'codex', 4))

    def test_reject_reason_goes_into_summary(self):
        a = self.walk('BLOCKER: input "" -> foo.py:3 -> KeyError\n白話原因：空白輸入會壞\nVERDICT: REJECT\n')
        self.assertEqual(a['action'], 'retry')
        r = qr.load('t1')['stages'][-1]
        self.assertEqual((r['step'], r['outcome']), ('review', 'reject'))
        self.assertIn('KeyError', r['summary'])
        self.assertIn('空白輸入會壞', r['summary'])
        self.assertEqual(self.notes_file(), [])

    def test_unparsable_test_output_is_unknown(self):
        self.assertEqual(qr.test_summary('garbage'), 'unknown')
        self.assertEqual(qr.test_summary(None), 'unknown')
        self.assertEqual(qr.test_summary('Ran 3 tests in 0.2s\n\nFAILED (failures=1, errors=2)\n'),
                         '3 tests FAILED (failures=1, errors=2) (0.2s)')
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 0, f'worktree:{WT}\n')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n'}
        self.step(); self.step()
        self.finish('t1', 1, 'boom\n')
        self.step()
        r = qr.load('t1')['stages'][-1]
        self.assertEqual((r['step'], r['outcome']), ('test', 'fail'))
        self.assertTrue(r['summary'].startswith('unknown'))

    def test_park_writes_stages_and_cap(self):
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 0, f'worktree:{WT}\n')
        self.git = {'diff --name-only': 'other.py\n', 'diff --numstat': '1\t0\tother.py\n'}
        self.step(); self.step()                                  # scope violation: parked
        s = self.backlog_task()['stages']
        self.assertEqual([(x['step'], x['outcome']) for x in s], [('build', 'ok'), ('scope', 'fail')])
        self.assertIn('outside allowed_paths', s[1]['summary'])
        big = [dict(s[0], summary='x' * 600, notes=['n' * 200] * 10) for _ in range(30)]
        cut = qr.capped_stages(big)
        self.assertLessEqual(len(json.dumps(cut, ensure_ascii=False)), qr.STAGES_MAX)
        self.assertTrue(cut and len(cut[-1]['summary']) < 600)


    def close_run(self, t0):
        self.step(now=t0)                                         # merge
        self.finish('t1', 0, 'Ran 5 tests in 1.0s\nOK\n')
        self.step(now=t0 + 90)                                    # verify → done
        self.step(now=t0 + 91)

    def test_send_back_keeps_first_run_and_records_arthur(self):
        self.walk()
        self.close_run(NOW + 210)
        first = self.backlog_task()['stages']
        at = NOW + 3600                                           # the owner presses Send it back: the archived name carries the time of the click
        os.makedirs(qr.state_dir('sent-back'), exist_ok=True)
        os.replace(qr._path('t1', ('done',)), os.path.join(qr.state_dir('sent-back'), f't1-{at}.json'))
        back = dict(self.backlog_task(), status='todo', sent_back=1, origin_words=['退回：按鈕還是歪的'])
        qr.start(back, self.cfg, at + 60)
        self.finish('t1', 0, f'再修\nworktree:{WT}\n')
        self.step(t=back, now=at + 120); self.step(t=back, now=at + 121)
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(t=back, quota={'codex': True}, now=at + 180)
        self.finish('t1', 0, 'VERDICT: ACCEPT\n')
        self.step(t=back, now=at + 200)
        self.step(t=back, now=at + 210)
        self.finish('t1', 0, 'Ran 5 tests in 1.0s\nOK\n')
        self.step(t=back, now=at + 300); self.step(t=back, now=at + 301)
        s = self.backlog_task()['stages']
        self.assertEqual(s[:len(first)], first)                   # the first round, with its review summary, is still there
        arthur = s[len(first)]
        self.assertEqual((arthur['actor'], arthur['outcome'], arthur['ended']), ('owner', 'sent_back', at))
        self.assertIn('按鈕還是歪的', arthur['summary'])
        self.assertEqual([x['step'] for x in s[len(first) + 1:]], ['build', 'scope', 'test', 'review', 'merge', 'verify', 'confirm'])
        self.assertEqual(len(self.notes_file()), 1)               # old notes are not written twice

    def test_pause_during_first_build_records_aborted_build(self):
        card, at = task(), NOW + 45
        qr.start(card, self.cfg, NOW)
        run = qr.load('t1')
        snap = {'quests': scheduler._quests([card]), 'steps': {'t1': 'build'}, 'running': [run]}
        ok, rid = quest_requests.submit(paths.STATE, 'pause', 't1', now=at, who='arthur')
        self.assertTrue(ok, rid)
        with mock.patch.object(qr, 'stop', return_value=True) as stop, \
                mock.patch.object(quest_requests.os.path, 'getmtime', return_value=at), \
                mock.patch.object(qr.time, 'time', return_value=at):
            quest_requests.process(paths.STATE, snap, self.cfg, {'t1': card}, {'t1'}, at, self.backlog)
        stop.assert_called_once_with(run['pid'])
        answer = quest_requests.status(paths.STATE, rid)
        self.assertTrue(answer['ok'], answer)
        saved = self.backlog_task()
        self.assertEqual(saved['status'], 'paused')
        rows = saved['stages']
        self.assertEqual([(x['step'], x['outcome'], x['round'], x['seconds']) for x in rows], [('build', 'fail', 1, 45)])
        self.assertIn('paused by the owner', rows[0]['summary'])

    def test_first_review_reject_is_round_one(self):
        self.walk('BLOCKER: x -> foo.py:3 -> y\nVERDICT: REJECT\n')
        st = qr.load('t1')
        self.assertEqual((st['stages'][-1]['step'], st['stages'][-1]['round'], st['round']), ('review', 1, 2))

    def test_reject_summary_keeps_verdict_and_every_blocker(self):
        text = ''.join(f'BLOCKER: case{i} -> foo.py:{i} -> ' + 'x' * 180 + '\n' for i in range(1, 4)) + '白話原因：壞了\nVERDICT: REJECT\n'
        self.walk(text)
        r = qr.load('t1')['stages'][-1]
        self.assertTrue(r['summary'].startswith('VERDICT: REJECT'))
        for i in range(1, 4):
            self.assertIn(f'BLOCKER: case{i}', r['summary'])
        self.assertIn('壞了', r['summary'])
        self.assertLessEqual(len(r['summary']), 600)
        self.assertLessEqual(len(r['summary'].splitlines()), 3)                # findings of the same kind become one line
        only = dict(r, summary=r['summary'].replace('\n白話原因：壞了', ''))
        self.assertEqual(len(quest_board._stage_row(only)['blockers']), 3)       # the board still lists them one by one

    def test_read_card_actor_is_the_model(self):
        t = task(source='improve', kind='research')
        t['contract']['crew'] = ['claude', 'sonnet']
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [t]}, f)
        qr.start(t, self.cfg, NOW)
        self.finish('t1', 0, json.dumps({'ok': True, 'reply': '研究結果'}) + '\n')
        self.step(t=t, now=NOW + 30)
        read = [x for x in self.backlog_task()['stages'] if x['step'] == 'read']
        self.assertEqual([x['actor'] for x in read], ['claude sonnet'])

    def test_cap_counts_utf8_bytes(self):
        self.walk(NOTES)
        self.close_run(NOW + 210)
        rows = json.load(open(os.path.join(qr.state_dir('done'), 't1.json')))['stages']
        rows[3]['notes'] = ['審' * 200] * 10
        for r in rows:
            r['summary'] = '摘' * 60
        self.assertLessEqual(len(json.dumps(rows, ensure_ascii=False)), qr.STAGES_MAX)     # within the limit in characters, above it in bytes
        cut = qr.capped_stages(rows)
        self.assertLessEqual(len(json.dumps(cut, ensure_ascii=False).encode()), qr.STAGES_MAX)
        self.assertGreater(len(json.dumps(rows, ensure_ascii=False).encode()), qr.STAGES_MAX)

    def test_adopted_fix_after_send_back_keeps_first_run_and_arthur(self):
        self.walk()
        self.close_run(NOW + 210)
        at = NOW + 3600
        os.makedirs(qr.state_dir('sent-back'), exist_ok=True)
        os.replace(qr._path('t1', ('done',)), os.path.join(qr.state_dir('sent-back'), f't1-{at}.json'))
        arthur = {'step': 'confirm', 'round': 1, 'actor': 'Arthur', 'started': at, 'ended': at, 'seconds': 0,
                  'outcome': 'sent_back', 'summary': '退回：按鈕還是歪的', 'log': None}
        first = self.backlog_task()['stages'] + [arthur]
        back = dict(self.backlog_task(), status='todo', sent_back=1, origin_words=['退回：按鈕還是歪的'], stages=first)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [back]}, f)
        qr.adopt(back, WT, self.cfg, at + 60, agent='codex', model='gpt-x')       # someone hands over a fixed branch and the scheduler takes it on
        self.step(t=back, now=at + 121)                                           # scope → test
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(t=back, quota={'codex': True}, now=at + 180)
        self.finish('t1', 0, 'VERDICT: ACCEPT\n')
        self.step(t=back, now=at + 200)
        self.step(t=back, now=at + 210)
        self.finish('t1', 0, 'Ran 5 tests in 1.0s\nOK\n')
        self.step(t=back, now=at + 300); self.step(t=back, now=at + 301)
        s = self.backlog_task()['stages']
        self.assertEqual(s[:len(first)], first)                                   # the first review and the owner's rejection are still there
        self.assertIn('review', [x['step'] for x in s[len(first):]])

    def long_reject_then_pass(self):
        blockers = ''.join(f'BLOCKER: case{i} -> foo.py:{i} -> ' + '錯' * 150 + '\n' for i in range(1, 4))
        notes = '**備註(不擋合併)**\n' + ''.join(f'{i}. ' + '審' * 200 + '\n' for i in range(1, 11))
        build = '改好了:' + '中' * 300 + f'\nworktree:{WT}\n'
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 0, build)
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n',
                    'diff': '+x\n', 'rev-parse': 'abc1234\n', 'log': '2226035\n'}
        self.step(now=NOW + 60); self.step(now=NOW + 61)
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(quota={'codex': True}, now=NOW + 120)
        self.finish('t1', 0, blockers + '白話原因：空白輸入會壞\n' + notes + 'VERDICT: REJECT\n')
        self.assertEqual(self.step(now=NOW + 200)['action'], 'retry')
        self.finish('t1', 0, build)                                               # the second round of fixes
        self.step(now=NOW + 260); self.step(now=NOW + 261)
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(quota={'codex': True}, now=NOW + 320)
        self.finish('t1', 0, notes + 'VERDICT: ACCEPT\n')
        self.step(now=NOW + 400)
        self.close_run(NOW + 410)
        return self.backlog_task()['stages']

    def test_capped_close_keeps_first_reject_summary_whole(self):
        s = self.long_reject_then_pass()
        r = [x for x in s if x['step'] == 'review' and x['outcome'] == 'reject'][0]
        for i in range(1, 4):
            self.assertIn(f'BLOCKER: case{i}', r['summary'])
        self.assertIn('空白輸入會壞', r['summary'])
        self.assertEqual(s[-1]['step'], 'confirm')

    def test_cap_measures_bytes_as_the_backlog_writes_them(self):
        s = self.long_reject_then_pass()
        import nightly
        def written(rows):
            p = os.path.join(paths.STATE, 'size.json')
            nightly.wjson(p, {'tasks': [{'id': 't1', 'stages': rows}]})
            return os.path.getsize(p)
        size = written(s) - written([]) + len('[]')
        self.assertEqual(size, quest_requests._size(s))
        self.assertLessEqual(size, qr.STAGES_MAX)
        with open(os.path.join(qr.state_dir('done'), 't1.json')) as f:
            full = json.load(f)['stages']
        self.assertGreater(written(full) - written([]) + 2, qr.STAGES_MAX)        # untrimmed it is over the limit: the limit really works


    def send_back_and_rerun(self, review='VERDICT: ACCEPT\n', drop_before=False):
        """First round closes → the owner sends it back → the second round closes. drop_before: an old state file from before the update."""
        first = self.backlog_task()['stages']
        at = NOW + 3600
        os.makedirs(qr.state_dir('sent-back'), exist_ok=True)
        os.replace(qr._path('t1', ('done',)), os.path.join(qr.state_dir('sent-back'), f't1-{at}.json'))
        back = dict(self.backlog_task(), status='todo', sent_back=1, origin_words=['退回：按鈕還是歪的'],
                    stages=first + [quest_requests._owner_stage({}, 'sent_back', at, '退回：按鈕還是歪的')['stages'][0]])
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [back]}, f)
        qr.start(back, self.cfg, at + 60)
        if drop_before:
            st = qr.load('t1'); st.pop('stages_before'); qr.save(st)
        self.finish('t1', 0, f'再修\nworktree:{WT}\n')
        self.step(t=back, now=at + 120); self.step(t=back, now=at + 121)
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(t=back, quota={'codex': True}, now=at + 180)
        self.finish('t1', 0, review)
        self.step(t=back, now=at + 200)
        self.step(t=back, now=at + 210)
        self.finish('t1', 0, 'Ran 5 tests in 1.0s\nOK\n')
        self.step(t=back, now=at + 300); self.step(t=back, now=at + 301)
        return back['stages'], self.backlog_task()['stages']

    def test_run_started_before_update_keeps_first_run_on_close(self):
        self.walk()
        self.close_run(NOW + 210)
        before, s = self.send_back_and_rerun(drop_before=True)
        self.assertEqual(s[:len(before)], before)                                 # first review and the owner's rejection, without duplicates
        self.assertEqual([x['step'] for x in s[len(before):]], ['build', 'scope', 'test', 'review', 'merge', 'verify', 'confirm'])

    def test_two_capped_runs_keep_every_reject_reason(self):
        self.long_reject_then_pass()
        with open(os.path.join(qr.state_dir('done'), 't1.json')) as f:
            run = json.load(f)['stages']
        arthur = quest_requests._owner_stage({}, 'sent_back', NOW + 3600, '退回：按鈕還是歪的')['stages'][0]
        cut = qr.capped_stages(run + [arthur] + run)                              # everything written back at the second close
        self.assertLessEqual(quest_requests._size(cut), qr.STAGES_MAX)
        rejects = [x for x in cut if x['outcome'] == 'reject']
        self.assertEqual(len(rejects), 2)
        for r in rejects:
            self.assertTrue(r['summary'].startswith('VERDICT: REJECT'))
            for i in range(1, 4):
                self.assertIn(f'BLOCKER: case{i}', r['summary'])
            self.assertIn('白話原因：空白輸入會壞', r['summary'])
        self.assertIn('按鈕還是歪的', cut[len(run)]['summary'])

    def test_cap_shortens_long_summary_before_notes(self):
        notes = '**備註(不擋合併)**\n' + ''.join(f'{i}. ' + '審' * 180 + '\n' for i in range(1, 11))
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 0, '改好了\n' + '中' * 600 + '\n' + '文' * 600 + f'\nworktree:{WT}\n')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n',
                    'diff': '+x\n', 'rev-parse': 'abc1234\n', 'log': '2226035\n'}
        self.step(now=NOW + 60); self.step(now=NOW + 61)
        self.finish('t1', 0, 'Ran 12 tests in 3.5s\n\nOK\n')
        self.step(quota={'codex': True}, now=NOW + 120)
        self.finish('t1', 0, notes + 'VERDICT: ACCEPT\n')
        self.step(now=NOW + 200)
        self.close_run(NOW + 210)
        with open(os.path.join(qr.state_dir('done'), 't1.json')) as f:
            full = json.load(f)['stages']
        self.assertGreater(quest_requests._size(full), qr.STAGES_MAX)            # without trimming it would be over the limit
        s = self.backlog_task()['stages']
        self.assertLessEqual(quest_requests._size(s), qr.STAGES_MAX)
        self.assertEqual(len(s), 7)
        self.assertEqual(s[3]['notes'], ['審' * 180] * 10)                        # the notes are complete; what shrinks is the build summary
        self.assertLess(len(s[0]['summary']), len(full[0]['summary']))



class OwnerStages(tqr.Base):
    """The owner presses Looks right or Send it back on the board: the card's stages get a record at once, with the time of the click."""
    live, write_run = tqr.OwnerTest.live, tqr.OwnerTest.write_run
    AUTO = {'step': 'confirm', 'round': 1, 'actor': 'auto', 'started': tqr.NOW - 50, 'ended': tqr.NOW - 50, 'seconds': 0,
            'outcome': 'ok', 'summary': 'closed automatically', 'log': None}

    def test_looks_right_adds_arthur_row(self):
        self.load([self.live(stages=[self.AUTO])])
        rid = self.ask('confirm', 'a')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
        s = self.saved()['a']['stages']
        self.assertEqual(s[0], self.AUTO)
        self.assertEqual((s[-1]['actor'], s[-1]['outcome'], s[-1]['ended'], len(s)), ('owner', 'ok', tqr.NOW, 2))

    def test_send_back_adds_arthur_row_with_his_words(self):
        self.load([self.live(stages=[self.AUTO])])
        rid = self.ask('send_back', 'a', words='按鈕還是歪的')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
        s = self.saved()['a']['stages']
        self.assertEqual((s[-1]['actor'], s[-1]['outcome'], s[-1]['ended'], len(s)), ('owner', 'sent_back', tqr.NOW, 2))
        self.assertIn('按鈕還是歪的', s[-1]['summary'])
        self.assertEqual(qr.stages_before(self.saved()['a'], qr.state_dir('sent-back'), tqr.NOW + 60), s)     # the rerun adds no second record

    def test_rows_use_press_time_not_processing_time(self):
        for action, kw, outcome in (('confirm', {}, 'ok'), ('send_back', {'words': '按鈕還是歪的'}, 'sent_back')):
            self.load([self.live(stages=[self.AUTO])])
            ok, rid = quest_requests.submit(str(self.dir), action, 'a', now=tqr.NOW - 55, **kw)       # handled 55 seconds after the click
            self.run_all()
            self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
            last = self.saved()['a']['stages'][-1]
            self.assertEqual((last['outcome'], last['started'], last['ended']), (outcome, tqr.NOW - 55, tqr.NOW - 55))


    def test_owner_send_back_on_review_card_adds_arthur_row(self):
        for option, words, outcome in (('send_back:owner', 'Check the brief', 'sent_back'), ('reject:owner', 'Not needed', 'reject')):
            self.load([self.card('c', status='review', stages=[self.AUTO])])
            ok, rid = quest_requests.submit(str(self.dir), 'choose', 'c', now=tqr.NOW - 40, option=option, words=words)
            self.run_all()
            self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
            s = self.saved()['c']['stages']
            self.assertEqual(s[0], self.AUTO)
            self.assertEqual((s[-1]['actor'], s[-1]['outcome'], s[-1]['ended'], len(s)), ('owner', outcome, tqr.NOW - 40, 2))
            self.assertIn(words, s[-1]['summary'])



class VisualConfirmStages(tcbd.ConfirmState, Base):
    """Waiting for the owner to look at the pages: the record names the owner and the time of the click, not when it was applied."""
    verified = tcbd.Confirm.verified

    def answer_at(self, answer, at, reason=''):
        from owner_wait import confirm_file
        from nightly import wjson
        os.makedirs(os.path.dirname(confirm_file('t1')), exist_ok=True)
        wjson(confirm_file('t1'), {'answer': answer, 'reason': reason, 'ts': at})

    def test_confirm_row_is_arthur_at_press_time(self):
        for answer, reason, want in (('confirm', '', 'confirmed by the owner'), ('reject', 'text is too big', 'text is too big')):
            with self.subTest(answer=answer):
                for sub in ('', 'parked', 'done'):
                    with contextlib.suppress(OSError):
                        os.remove(qr._path('t1', (sub,) if sub else ()))
                self.verified()
                self.answer_at(answer, NOW + 100, reason)
                qr.advance_all({'t1': task(contract=tcbd.VISUAL)}, self.cfg, now=NOW + 160)
                st = qr.load('t1') or json.loads(Path(qr._path('t1', ('parked',))).read_text())
                row = [x for x in st['stages'] if x['step'] == 'confirm'][-1]
                self.assertEqual((row['actor'], row['ended']), ('owner', NOW + 100))
                self.assertIn(want, row['summary'])


class BoardStages(unittest.TestCase):
    def test_board_cards_carry_stages_without_log_paths(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            stage = {'step': 'build', 'round': 1, 'actor': 'claude', 'outcome': 'ok', 'summary': 's', 'log': '/private/path'}
            (root / 'quest-runs' / 'done').mkdir(parents=True)
            (root / 'quest-runs' / 'run.json').write_text(json.dumps({'id': 'run', 'step': 'test', 'round': 1, 'history': [], 'stages': [stage]}))
            (root / 'quest-runs' / 'done' / 'old.json').write_text(json.dumps({'id': 'old', 'step': 'done', 'round': 1, 'history': []}))
            card = {'title': 't', 'priority': 'P1', 'grade': 'simple', 'contract': {'done_when': 'd', 'allowed_paths': ['f'], 'verify': 'v'}}
            tasks = {'run': dict(card, id='run', status='todo'), 'old': dict(card, id='old', status='done', stages=[dict(stage, summary='kept')])}
            snap = {'now': NOW, 'running': [], 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                    'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(list(tasks.values()))}
            cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
            quest_board.publish(root, tasks, snap, cfg, (), scheduler._board_queue)
            body = (root / 'quest-board.json').read_text()
            self.assertNotIn('/private/path', body)
            cards = {c['id']: c for lane in json.loads(body)['lanes'].values() for c in lane}
            self.assertEqual(cards['run']['stages'][0]['summary'], 's')
            self.assertEqual(cards['old']['stages'][0]['summary'], 'kept')
            tasks['old']['confirmed_at'] = NOW + 500                      # the owner presses Looks right
            quest_board.publish(root, tasks, snap, cfg, (), scheduler._board_queue)
            cards = {c['id']: c for lane in json.loads((root / 'quest-board.json').read_text())['lanes'].values() for c in lane}
            last = cards['old']['stages'][-1]
            self.assertEqual((last['step'], last['actor'], last['outcome'], last['ended']), ('confirm', 'owner', 'ok', NOW + 500))


if __name__ == '__main__':
    unittest.main()

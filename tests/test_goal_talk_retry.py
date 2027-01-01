"""An idle talk whose tidy-up fails is tried again after 2, then 4 minutes, and then left alone: every try can cost a model run."""
import _util  # noqa: F401  replaces HOME first
import errno
import json
import os
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import config_store as cs
import goals
import goals_talk as gt
import schema_check
import test_goals_talk as T
from jsonio import rjson

NOW = T.NOW


class IdleRetry(T.GoalCase):
    def setUp(self):
        super().setUp()
        gt._idle_failed.clear()
        self.addCleanup(gt._idle_failed.clear)
        self.sid = self.call('POST', self.url, {'why': 'x'})[1]['id']
        self.minute, self.tries, self.took = 0, [], 0       # took: seconds the model runs of this sweep lasted

    def good(self, prompt, gid, who):
        self.tries.append(self.minute)
        return {'reply': json.dumps({'summary': 'Nothing new.', 'decisions': [], 'background': gt.parse_background(goals.read(gid)['memory']['background'])})}

    def dead(self, prompt, gid, who):
        self.tries.append(self.minute)
        raise RuntimeError('the run failed')

    def sweep(self, model, first, last):
        """One sweep a minute, as the site does. Returns the minutes in which the model was called."""
        self.tries, self.out, self.free = [], [], 0
        for self.minute in range(first, last + 1):
            if self.minute * 60 < self.free:            # the site skips a minute while the last sweep still runs
                continue
            self.took = 0
            self.out += gt.finish_idle(model, NOW + self.minute * 60, clock=lambda: self.took)
            self.free = self.minute * 60 + self.took
        return self.tries

    def rec(self):
        return rjson(os.path.join(self.talks_dir(), self.sid + '.json'))

    def no_commit(self, *only):
        """git refuses every commit, or only those whose message contains one of the words."""
        real = cs._commit

        def commit(root, ps, message, undo=None):
            if only and not any(w in message for w in only):
                return real(root, ps, message, undo=undo)
            undo and undo()
            raise subprocess.CalledProcessError(128, ['git', 'commit'])
        return patch.object(cs, '_commit', commit)

    def test_model_run_fails_three_tries_then_recorded(self):
        self.assertEqual(self.sweep(self.dead, 31, 36), [31, 33])
        self.assertNotIn('idle_rejected', self.rec())
        self.assertEqual(self.sweep(self.dead, 37, 120), [37])
        rec = self.call('GET', f'{self.url}/{self.sid}')[1]
        self.assertIn('the run failed', ' '.join(rec['idle_rejected']['reasons']))
        self.assertNotIn('ended', rec)
        self.assertEqual(schema_check.validate(self.rec(), rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema'))), [])
        gt._idle_failed.clear()                     # the site restarts: the record still holds it back
        self.assertEqual(self.sweep(self.good, 121, 130), [])

    def test_the_wait_counts_from_the_failure_not_from_the_start(self):
        def slow(*a):
            self.took += 180                        # the run fails after three minutes
            self.dead(*a)
        self.assertEqual(self.sweep(slow, 31, 120), [31, 36, 43])       # fails at 34, 39 and 46
        self.assertEqual(gt._at(self.rec()['idle_rejected']['at']), NOW + 46 * 60)

    def test_the_wait_is_whole_when_the_sweep_starts_late(self):
        """The housekeeper's other work takes a minute before the sweep, then the model runs three minutes and fails."""
        import server
        t, failed, waits = [NOW + 31 * 60], [], []

        def passes(seconds):
            t[0] += seconds
            if t[0] > NOW + 120 * 60:
                raise SystemExit

        def slow(*a):
            waits.extend([t[0] - failed[-1]] if failed else [])
            t[0] += 180
            failed.append(t[0])
            raise RuntimeError('the run failed')
        clock = SimpleNamespace(time=lambda: t[0], monotonic=lambda: t[0], sleep=passes)
        with patch.object(server, 'time', clock), patch.object(server, 'state', lambda: passes(60) or {}), \
                patch.object(server, 'goal_idle_sweep', lambda now: gt.finish_idle(slow, now, clock=clock.monotonic)), \
                patch.object(server, 'self_heal'), patch.object(server, 'screen_browser_pids', return_value=[]), \
                patch.object(server, 'decision_maintenance'), patch.object(server, 'talk_auto_archive'), patch.object(server, '_clean_progress'), \
                patch.object(server, '_clean_signins'), patch.object(server, '_clean_uploads'), patch.object(server, '_rotate_jsonl'), \
                patch.object(server, 'auto_accept_proposals'), patch.object(server.readiness, 'spawn'), patch.object(server, '_notify_mod'), \
                patch.object(server.perf, 'record'), patch.dict(server._maint), self.assertRaises(SystemExit):
            server.housekeeper()
        self.assertEqual(len(failed), 3)
        self.assertGreaterEqual(waits[0], 120)
        self.assertGreaterEqual(waits[1], 240)
        self.assertEqual(gt._at(self.rec()['idle_rejected']['at']), failed[-1])

    def test_a_reply_cut_off_by_a_full_disk_is_the_recorded_reason(self):
        import server
        talk, real = os.path.join(self.talks_dir(), 'talk.jsonl'), server._talk_write

        def full_disk(row):
            if row['status'] == 'running':
                return real(row)
            with open(talk, 'ab') as f:                 # half the line lands, then there is no space
                f.write(json.dumps(row).encode()[:40])
            raise OSError(errno.ENOSPC, 'No space left on device')
        proc = SimpleNamespace(pid=999999999, returncode=0, args=[], communicate=lambda *a, **k: ('{"ok": true, "reply": "hi"}', ''))
        self.addCleanup(server._job_died.clear)
        with patch.object(server, 'TALK', talk), patch.object(server, '_talk_write', full_disk), patch.object(server.traceback, 'print_exc'), \
                patch.object(server.brain, 'pick', return_value={'agent': 'claude'}), patch.object(server, '_quota_now', return_value=None), \
                patch.object(server, '_roster', return_value={'hub': {'agent': 'hub'}}), patch.object(server.time, 'sleep'), \
                patch.object(server.subprocess, 'Popen', return_value=proc):
            self.sweep(server._goal_talk_model, 31, 60)
            self.assertEqual([r['status'] for r in server.talk_tail(None)], ['failed'] * 3)     # every start record can be read
        self.assertIn('No space left on device', ' '.join(self.rec()['idle_rejected']['reasons']))

    def test_a_new_message_starts_over(self):
        self.sweep(self.dead, 31, 60)
        gt.send(self.gid, self.sid, 'one more thing', 'api:owner', lambda *a: {'reply': 'ok'}, now=NOW + 60 * 60)
        self.assertEqual(self.sweep(self.dead, 61, 150), [90, 92, 96])

    def test_a_later_try_that_works_finishes_the_talk(self):
        self.sweep(self.dead, 31, 32)
        self.assertEqual(self.sweep(self.good, 33, 60), [33])
        self.assertTrue(self.rec().get('ended'))
        self.assertEqual(gt._idle_failed, {})

    def test_write_fails_three_tries_then_recorded(self):
        with self.no_commit('talk idle'):
            self.assertEqual(self.sweep(self.good, 31, 120), [31, 33, 37])
        self.assertIn('git', self.rec()['idle_rejected']['reasons'][1])

    def test_nothing_can_be_written_still_stops(self):
        with self.no_commit():
            self.assertEqual(self.sweep(self.good, 31, 120), [31, 33, 37])
        self.assertNotIn('idle_rejected', self.rec())
        self.assertIn('not recorded', self.out[-1][2])
        self.assertEqual(self.sweep(self.good, 121, 200), [])

    def test_refused_tidy_up_that_cannot_be_recorded_is_not_bought_again(self):
        def refused(*a):
            self.tries.append(self.minute)
            return {'reply': 'I tidied it.'}
        with self.no_commit():
            self.assertEqual(self.sweep(refused, 31, 120), [31])

    def test_key_error_in_the_model_run_counts(self):
        def broken(*a):
            self.tries.append(self.minute)
            raise KeyError('usage')
        self.assertEqual(self.sweep(broken, 31, 120), [31, 33, 37])

    def test_a_change_meanwhile_does_not_count(self):
        def racing(prompt, gid, who):
            ans = self.good(prompt, gid, who)
            if len(self.tries) < 5:
                goals._write_all(gid, {'memory.json': dict(goals.read(gid)['memory'], background=gt.render_background(
                    dict(T.sample(), state=f'Moved on {self.minute}.')))}, 'test', 'other talk')
            return ans
        self.assertEqual(self.sweep(racing, 31, 60), [31, 32, 33, 34, 35])
        self.assertTrue(self.rec().get('ended'))

    def test_no_free_agent_costs_nothing_and_does_not_count(self):
        import server
        with patch.object(server.brain, 'pick', return_value={}) as pick:
            self.sweep(server._goal_talk_model, 31, 40)
        self.assertEqual(pick.call_count, 10)
        self.assertNotIn('idle_rejected', self.rec())
        self.assertEqual(self.sweep(self.good, 41, 50), [41])


if __name__ == '__main__':
    unittest.main()

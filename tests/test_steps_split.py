"""Guards for the split of quest_runner into the steps package: moved names are still available from quest_runner, and advance() gives the same
actions as before. The expected values were recorded with the undivided quest_runner; no later move may change them."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest
from unittest import mock

import quest_runner as qr
import test_quest_runner as tqr

NOW = tqr.NOW
MOVED = {'read_remote': ['_step_read', '_epoch', '_remote_stage', '_str_list', '_step_remote'],
         'build': ['build_timed_out', 'DISPATCH_TIMEOUT_RE', '_step_build'],
         'scope': ['SCOPE_WIDEN_MAX', '_branch_unchanged', '_widen_card', '_widen_scope', '_REVIEW_CITATION', '_cited_files',
                   '_needs_scope', '_step_scope'],
         'test': ['QUICK_TEST', '_branch_test_cmd', '_launch_tests', 'TT_WAIT_S', '_psi_cpu', 'suite_timed_out', 'TT_TEXT',
                  'tt_pending', 'check_failure', '_step_test'],
         'review': ['_models_desc', '_same_vendor_model', '_review_vendors', '_family', '_ranked', '_review_levels', '_rank_of',
                    'review_basis', 'review_chain', '_reviewer', '_launch_review', '_step_review', 'OWNER_CHOICES', 'owner_file',
                    'answer_owner', '_owner_why', '_step_owner', '_skip_text', '_poll_review', '_review_text', '_review_silent',
                    '_reviewer_failed'],
         'merge_verify': ['_verifying_other', '_refresh', '_remote_mode', '_push', '_step_landing', '_step_merge', '_merge_with_slot',
                          'FAIL_RE', 'QUARANTINE', 'failed_tests', '_own_tests', 'quarantined', 'quarantine', '_blocking', 'open_test_card',
                          '_verify_run', '_clear_verify', '_step_verify'],
         'post_confirm': ['_undo_merge', '_wt_git', '_restore_branch', '_find_revert', '_keep_reverted_branch', '_redo_reverted', '_pm',
                          '_step_post', 'VISUAL_WAIT', '_merged_files', '_confirm_reason', '_to_deploy', '_unconfirmed', '_step_confirm'],
         'deploy': ['_deploys', '_installed', '_timers', '_deploy_holder', '_deploy_turn', '_undone', '_is_reverted', '_guard',
                    'park_reverted_cards', '_log_action', 'dedupe_done_parked', '_reopen_reverted_done', '_step_deploy']}
ISO = lambda dt: __import__('datetime').datetime.fromtimestamp(NOW + dt).astimezone().isoformat(timespec='seconds')
OK = json.dumps({'ok': True, 'reply': 'proposal text'})
# 20 anonymised card states: (step, state fields, exit code or None, log text, node reports, card fields)
CASES = [
    ('read', {}, None, '', [], {}),                                        # still running
    ('read', {}, 0, OK, [], {}),                                           # has a result → closed
    ('read', {}, 1, '', [], {}),                                           # failed → parked
    ('read', {}, 0, json.dumps({'ok': False, 'reply': 'x'}), [], {}),      # ok=false
    ('read', {}, 0, 'not json', [], {}),                                   # cannot be parsed
    ('read', {}, 0, json.dumps({'ok': True, 'reply': '  '}), [], {}),     # empty result
    ('read', {'step_started': NOW - 10 ** 6}, None, '', [], {}),           # timed out
    ('remote', {'lease_until': ISO(600)}, None, '', [], {}),               # no report within the lease
    ('remote', {'lease_until': ISO(-60)}, None, '', [], {}),               # the lease is over
    ('remote', {}, None, '', [], {}),                                      # no lease
    ('remote', {'lease_until': NOW - 1}, None, '', [], {}),                # a lease given as epoch is over
    ('remote', {'lease_until': ISO(60)}, None, '', [('progress', {'stages': [{'step': 'build', 'started': NOW - 90, 'ended': NOW - 30}], 'lease_until': ISO(900)})], {}),
    ('remote', {'lease_until': ISO(60)}, None, '', [('progress', {'stages': 'bad', 'lease_until': 'garbage'})], {}),
    ('remote', {'lease_until': ISO(60)}, None, '', [('done', {'merge_sha': 'abcdef1234', 'files': ['a.py'], 'lines': 3, 'usage': {'in': 1}})], {}),
    ('remote', {'lease_until': ISO(60)}, None, '', [('parked', {'reason': 'tests failed', 'tail': 'l1\nl2', 'files': ['b.py']})], {}),
    ('remote', {'lease_until': ISO(60)}, None, '', [('progress', {'stages': []}), ('done', {'files': 'nope'})], {}),
    ('done', {'merge_sha': 'abc1234', 'files': ['x.py']}, None, '', [], {}),
    ('bogus', {}, None, '', [], {}),                                       # unknown step
    ('build', {}, None, '', [], {}),                                       # the build is still running
    ('read', {}, None, '', [], {'source': 'heal', 'status': 'done', 'summary': 'fixed elsewhere'}),
]
# recorded with the undivided quest_runner: (action, next step, first 60 characters of the reason, number of stages, lease)
EXPECTED = [
    [None, 'read', None, 0, None],
    ['close', 'done', 'proposal text', 0, None],
    ['park', 'parked', 'read-only proposal failed (1)', 0, None],
    ['park', 'parked', 'read-only proposal returned no result', 0, None],
    ['park', 'parked', 'read-only proposal returned no result', 0, None],
    ['park', 'parked', 'read-only proposal returned no result', 0, None],
    ['park', 'parked', 'read-only proposal failed (timeout)', 0, None],
    [None, 'remote', None, 0, 600],
    ['park', 'parked', 'remote: 節點沒回應', 0, None],
    [None, 'remote', None, 0, None],
    ['park', 'parked', 'remote: 節點沒回應', 0, None],
    [None, 'remote', None, 1, 900],
    [None, 'remote', None, 0, 60],
    ['close', 'done', 'scheduler: merged (no hub-web change, no deploy) at abcdef1 ', 0, None],
    ['park', 'parked', 'remote: tests failed', 0, None],
    ['close', 'done', 'scheduler: merged (no hub-web change, no deploy) at unknown ', 0, None],
    ['close', 'done', 'scheduler: merged (no hub-web change, no deploy) at abc1234 ', 0, None],
    ['park', 'parked', 'unknown step bogus', 0, None],
    [None, 'build', None, 0, None],
    [None, 'read', None, 0, None],
]


class Reexport(unittest.TestCase):
    def test_moved_names_resolve_from_runner(self):
        import importlib
        for mod, names in MOVED.items():
            m = importlib.import_module(f'steps.{mod}')
            for n in names:
                self.assertIs(getattr(qr, n), getattr(m, n), n)
        self.assertIs(qr.STEPS['read'], qr._step_read)
        self.assertIs(qr.STEPS['remote'], qr._step_remote)
        self.assertIs(qr.STEPS['build'], qr._step_build)
        self.assertIs(qr.STEPS['scope'], qr._step_scope)
        self.assertIs(qr.STEPS['test'], qr._step_test)
        self.assertIs(qr.STEPS['merge'], qr._step_merge)
        self.assertIs(qr.STEPS['landing'], qr._step_landing)
        self.assertIs(qr.STEPS['verify'], qr._step_verify)
        self.assertIs(qr.STEPS['post'], qr._step_post)

    def test_api_never_covers_step_modules(self):   # like quest_runner, step modules may not be changed by a card opened through the API
        for mod in MOVED:
            self.assertTrue(qr._api_never(f'orchestration/steps/{mod}.py'), mod)
        self.assertTrue(qr._api_never('orchestration/steps/__init__.py'))


class Replay(tqr.Base):
    def run_case(self, i, case):
        step, extra, rc, log, reports, tk = case
        log_path = os.path.join(qr.state_dir(), f'r{i}.log')
        st = {'id': 't1', 'step': step, 'round': 1, 'grade': 'simple', 'history': [], 'stages': [], 'started': NOW - 900,
              'step_started': NOW - 300, 'pid': _util.NO_PID + 4321, 'log': log_path, 'seq': 1, **extra}
        with open(log_path, 'w') as f:
            f.write(log)
        if rc is not None:
            with open(log_path + '.rc', 'w') as f:
                f.write(f'{rc}\n')
        qr.save(st)
        reps = [{'id': 't1', 'seq': '1', 'kind': k, 'data': d} for k, d in reports]
        with mock.patch.object(qr.environments, 'read_reports', return_value=reps):
            a = qr.advance(qr.load('t1'), tqr.task(**tk), self.cfg, {}, NOW)
        after = qr.load('t1') or {}
        return [a and a['action'], st['step'] if a is None else (after.get('step') or a.get('step')),
                a and (a.get('reason') or '')[:60], len(after.get('stages') or []), self.lease(after.get('lease_until'))]

    @staticmethod
    def lease(v):           # seconds relative to NOW: the expected values do not depend on the time zone
        if isinstance(v, str):
            v = __import__('datetime').datetime.fromisoformat(v).timestamp()
        return None if v is None else int(v - NOW)

    def test_replay_matches_unsplit_runner(self):
        got = []
        for i, case in enumerate(CASES):
            for p in [os.path.join(qr.state_dir(), n) for n in os.listdir(qr.state_dir())]:
                if os.path.isfile(p):
                    os.remove(p)
            got.append(self.run_case(i, case))
        self.assertEqual(got, EXPECTED)


if __name__ == '__main__':
    unittest.main()

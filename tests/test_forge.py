"""A fake platform returns the CI state of a commit. The GitHub poll uses a fake transport and a fake vault reader: no network, no real vault."""
import _util  # noqa: F401
import json
import socket
import unittest
from types import SimpleNamespace
from unittest import mock

import forge
import forge.ci as ci
import forge.github as gh

SHA = 'a' * 40
OTHER = 'b' * 40


class Fake:
    def __init__(self, runs):
        self.runs = runs

    def ci(self, sha):
        return self.runs


def ask(run, sha=SHA):
    run.setdefault('head_sha', sha)
    return ci.commit_ci(Fake([run]), sha)


class CommitCi(unittest.TestCase):
    def test_open_and_null_conclusion(self):
        self.assertEqual(ask({'status': 'queued', 'conclusion': None})['state'], 'queued')
        self.assertEqual(ask({'status': 'waiting', 'conclusion': None})['state'], 'queued')
        self.assertEqual(ask({'status': 'in_progress', 'conclusion': None})['state'], 'running')
        self.assertEqual(ask({'status': 'completed', 'conclusion': None}),
                         {'state': 'running', 'verdict': None})
        self.assertEqual(ci.commit_ci(Fake([]), SHA), {'state': 'queued', 'verdict': None})
        self.assertEqual(ask({'status': 'in_progress', 'conclusion': 'failure'}),
                         {'state': 'running', 'verdict': None})

    def test_verdicts_and_named_failure(self):
        ok = ask({'status': 'completed', 'conclusion': 'success', 'failed_tests': ['nope']})
        self.assertEqual(ok, {'state': 'success', 'verdict': 'success'})
        bad = ask({'status': 'completed', 'conclusion': 'failure',
                   'failed_tests': ['tests.test_forge.T.test_named', '', 3]})
        self.assertEqual(bad['state'], 'failure')
        self.assertEqual(bad['verdict'], 'failure')
        self.assertEqual(bad['failed_tests'], ['tests.test_forge.T.test_named'])
        self.assertNotIn('failed_tests', ask({'status': 'completed', 'conclusion': 'failure'}))

    def test_environment_is_not_a_test_verdict(self):
        want = {
            'startup_failure': 'timed_out', 'timed_out': 'timed_out',
            'cancelled': 'cancelled', 'action_required': 'cancelled',
            'neutral': 'cancelled', 'skipped': 'cancelled', 'stale': 'cancelled',
            'mystery': 'cancelled',
        }
        for conclusion, state in want.items():
            out = ask({'status': 'completed', 'conclusion': conclusion})
            self.assertEqual((out['state'], out['verdict']), (state, None), conclusion)
            self.assertNotEqual(out['state'], 'success', conclusion)

    def test_only_this_commit_and_first_match(self):
        runs = [
            {'head_sha': OTHER, 'status': 'completed', 'conclusion': 'success'},
            {'head_sha': SHA, 'status': 'in_progress', 'conclusion': None},
            {'head_sha': SHA, 'status': 'completed', 'conclusion': 'failure',
             'failed_tests': ['tests.test_forge.T.test_named']},
        ]
        self.assertEqual(ci.commit_ci(Fake(runs), SHA), {'state': 'running', 'verdict': None})
        one = ci.commit_ci(Fake({'status': 'completed', 'conclusion': 'success'}), SHA)
        self.assertEqual(one['verdict'], 'success')

    def test_unknown_platform_still_falls_back_to_git(self):
        self.assertEqual(set(forge.ADAPTERS), {'none'})
        self.assertNotIn('commit_ci', forge.CAPABILITIES)
        adapter = forge.get('github')
        self.assertIsInstance(adapter, forge.NoneAdapter)
        self.assertIs(forge.FALLBACK['landed_state'], forge.git_landed_state)

        def git(*args):
            return 'abc\n' if args[0] == 'rev-parse' else ''

        landed = forge.call(adapter, 'landed_state', git, 'origin', 'br', 'main', 'pushed', 'before')
        self.assertEqual(landed['state'], 'landed')
        self.assertIsNone(forge.call(adapter, 'ci_status', git, 'origin', 'b', SHA))

    def test_no_network(self):
        def boom(*_a, **_k):
            raise AssertionError('network')

        with mock.patch.object(socket, 'socket', boom), mock.patch.object(socket, 'create_connection', boom):
            ask({'status': 'completed', 'conclusion': 'failure', 'failed_tests': ['m.C.test_one']})


REMOTE = 'https://github.com/acme/widgets.git'
WORKFLOW = 'ci.yml'
ITEM = 'ci-item'
VAULT_VALUE = 'from-stdout'


def _runs(*rows):
    return json.dumps({'workflow_runs': list(rows)}).encode()


class Script:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def __call__(self, url, headers):
        self.sent.append((url, dict(headers)))
        return self.replies.pop(0)


class GithubPoll(unittest.TestCase):
    def setUp(self):
        def boom(*_a, **_k):
            raise AssertionError('network')

        self.net = mock.patch.multiple(socket, socket=boom, create_connection=boom)
        self.net.start()
        self.proc = mock.patch('forge.github.subprocess.run', side_effect=AssertionError('subprocess'))
        self.proc.start()

    def tearDown(self):
        self.proc.stop()
        self.net.stop()
        if gh.poll_lock.locked():
            gh.poll_lock.release()

    def _read(self, name):
        self.assertEqual(name, ITEM)
        return VAULT_VALUE

    def test_one_sha_then_same_query_304(self):
        body = _runs(
            {'head_sha': OTHER, 'status': 'completed', 'conclusion': 'success'},
            {'head_sha': SHA, 'status': 'in_progress', 'conclusion': None},
        )
        transport = Script([
            (200, {'ETag': 'W/"rev1"'}, body),
            (304, {'ETag': 'W/"rev1"'}, b''),
        ])
        caller = SimpleNamespace()
        first = gh.poll(caller, SHA, ITEM, WORKFLOW, REMOTE, transport=transport, read_vault=self._read)
        self.assertEqual((first['state'], first['verdict'], first['finished'], first['unchanged'], first['counts_primary']),
                         ('running', None, False, False, True))
        self.assertEqual(caller.etag, 'W/"rev1"')
        url, headers = transport.sent[0]
        self.assertIn('/repos/acme/widgets/actions/workflows/ci.yml/runs?head_sha=' + SHA, url)
        self.assertNotIn(OTHER, url)
        self.assertNotIn('If-None-Match', headers)
        self.assertNotIn(VAULT_VALUE, url)

        second = gh.poll(caller, SHA, ITEM, WORKFLOW, REMOTE, transport=transport, read_vault=self._read)
        self.assertEqual((second['unchanged'], second['finished'], second['counts_primary']), (True, False, False))
        self.assertNotIn('state', second)
        again, again_headers = transport.sent[1]
        self.assertEqual(again, url)
        self.assertEqual(again_headers.get('If-None-Match'), caller.etag)

    def test_completed_null_conclusion_is_not_finished(self):
        transport = Script([(200, {'ETag': 'W/"rev2"'}, _runs(
            {'head_sha': SHA, 'status': 'completed', 'conclusion': None}))])
        out = gh.poll(SimpleNamespace(), SHA, ITEM, WORKFLOW, REMOTE, transport=transport, read_vault=self._read)
        self.assertEqual((out['finished'], out['state'], out['verdict'], out['unchanged']), (False, 'running', None, False))

    def test_in_flight_poll_sends_nothing(self):
        caller = SimpleNamespace()
        transport = Script([(200, {'ETag': 'W/"rev3"'}, _runs(
            {'head_sha': SHA, 'status': 'completed', 'conclusion': 'success'}))])

        def transport_and_overlap(url, headers):
            status = transport(url, headers)
            again = gh.poll(caller, SHA, ITEM, WORKFLOW, REMOTE, transport=transport, read_vault=self._read)
            self.assertEqual((again['in_flight'], again['finished'], again['unchanged'], len(transport.sent)),
                             (True, False, False, 1))
            return status

        out = gh.poll(caller, SHA, ITEM, WORKFLOW, REMOTE, transport=transport_and_overlap, read_vault=self._read)
        self.assertEqual((out['finished'], out['verdict'], len(transport.sent)), (True, 'success', 1))

    def test_no_vault_name_does_not_read(self):
        def read(_name):
            raise AssertionError('vault')

        transport = Script([])
        missing = (
            (None, WORKFLOW, REMOTE), ('', WORKFLOW, REMOTE),
            (ITEM, None, REMOTE), (ITEM, WORKFLOW, None), (ITEM, WORKFLOW, ''),
        )
        for vault_name, workflow, remote in missing:
            out = gh.poll(SimpleNamespace(), SHA, vault_name, workflow, remote, transport=transport, read_vault=read)
            self.assertEqual((out['finished'], out['in_flight'], out['counts_primary']), (False, False, False))
        self.assertEqual(transport.sent, [])
        with self.assertRaises(gh.PollError):
            gh.poll(SimpleNamespace(), SHA, ITEM, WORKFLOW, 'not-a-remote', transport=transport, read_vault=read)
        self.assertEqual(transport.sent, [])

    def test_vault_value_is_stdout_only(self):
        def run(argv, **_kw):
            self.assertEqual(argv[-2:], ['get', ITEM])
            self.assertNotIn(VAULT_VALUE, argv)
            self.assertNotIn('Bearer', ' '.join(argv))
            return SimpleNamespace(returncode=0, stdout=VAULT_VALUE + '\n', stderr=VAULT_VALUE)

        transport = Script([(200, {'ETag': 'W/"rev4"'}, _runs(
            {'head_sha': SHA, 'status': 'completed', 'conclusion': 'failure'})), (404, {}, b'')])      # the second: its jobs cannot be read
        with mock.patch('forge.github.subprocess.run', run):
            out = gh.poll(SimpleNamespace(), SHA, ITEM, WORKFLOW, REMOTE, transport=transport)
        self.assertEqual((out['finished'], out['verdict'], 'refused' in out), (True, 'failure', False))
        for url, headers in transport.sent:
            self.assertNotIn(VAULT_VALUE, url)
            self.assertEqual(headers['Authorization'], 'Bearer ' + VAULT_VALUE)

        def bad(_url, headers):
            raise RuntimeError('failed ' + headers['Authorization'])

        with mock.patch('forge.github.subprocess.run', run):
            with self.assertRaises(gh.PollError) as caught:
                gh.poll(SimpleNamespace(), SHA, ITEM, WORKFLOW, REMOTE, transport=bad)
        self.assertNotIn(VAULT_VALUE, str(caught.exception))

        def fail(_argv, **_kw):
            return SimpleNamespace(returncode=1, stdout=VAULT_VALUE, stderr='err ' + VAULT_VALUE)

        with mock.patch('forge.github.subprocess.run', fail):
            with self.assertRaises(gh.PollError) as caught:
                gh.vault_stdout(ITEM)
        self.assertNotIn(VAULT_VALUE, str(caught.exception))


if __name__ == '__main__':
    unittest.main()

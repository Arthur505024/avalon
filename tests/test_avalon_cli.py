"""avalon command line (orchestration/avalon_cli.py, docs/cli.md 'First slice'): fixture Backlog and run records, offline."""
import _util  # noqa: F401  replaces HOME first
import contextlib, fcntl, io, json, os, tempfile, unittest
from unittest import mock

import avalon_cli as cli

PARKED = {'id': 'abc12345feed', 'step': 'parked', 'round': 2, 'log': None, 'blockers': ['BLOCKER: done_when not met'],
          'history': [{'event': 'retry', 'step': 'test', 'round': 1, 'ts': 1,
                       'detail': 'tests timed out; last 40 lines:\nFAIL: test_slow (test_big.Big.test_slow)\nok'},
                      {'event': 'park', 'step': 'review', 'round': 2, 'ts': 2, 'detail': 'review REJECT'}]}


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state = os.path.join(self.tmp, 'state')
        os.makedirs(os.path.join(self.state, 'quest-runs', 'parked'))
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state, 'AVALON_ACTOR': 'tester'}))
        self.enterContext(mock.patch.object(cli, 'BACKLOG', self.backlog))
        card = lambda i, **k: dict({'id': i, 'title': f'card {i}', 'note': 'n', 'status': 'todo', 'priority': 'P1', 'grade': 'dev',  # noqa: E731
                                    'contract': {'done_when': 'x', 'allowed_paths': ['a.py'], 'verify': 'tests/run.sh'}}, **k)
        self.write('tasks.json', {'tasks': [card('abc12345feed', status='paused'), card('abc19999beef'), card('def00000aaaa')]})
        self.write('state/quest-runs/parked/abc12345feed.json', PARKED)

    def write(self, path, obj):
        path = os.path.join(self.tmp, path)
        with open(path, 'w') as f:
            json.dump(obj, f)
        return path

    def tasks(self):
        return {t['id']: t for t in json.load(open(self.backlog))['tasks']}

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_prefix_resolution(self):
        self.assertEqual(cli.resolve('def0'), 'def00000aaaa')
        self.assertEqual(cli.resolve('abc12345'), 'abc12345feed')
        with self.assertRaisesRegex(cli.Refused, 'ambiguous id abc1: abc12345feed, abc19999beef'):
            cli.resolve('abc1')
        rc, _, err = self.run_cli('describe', 'quest', 'abc')
        self.assertEqual((rc, 'ambiguous' in err), (1, True))

    def test_describe_timeout_and_reject(self):
        d = json.loads(self.run_cli('-o', 'json', 'describe', 'quest', 'abc12345')[1])
        self.assertEqual(d['tests'], {'failed': ['test_big.Big.test_slow'], 'suite_timeout': True})
        self.assertEqual((d['review']['verdict'], d['review']['blockers']), ('REJECT', ['BLOCKER: done_when not met']))
        self.assertEqual(d['run']['where'], 'parked')
        self.assertIn('FAIL: test_slow', self.run_cli('logs', 'abc12345', '--fail')[1])
        lines = json.loads(self.run_cli('-o', 'json', 'logs', 'abc12345', '--fail')[1])
        self.assertTrue(any('timed out' in l for l in lines) and any(l.startswith('FAIL: test_slow') for l in lines))

    def test_quota_names_the_vendor(self):
        """`dispatch who` writes the vendor under 'agent'."""
        self.write('state/roster.json', {'agents': [{'agent': 'claude', 'quota': {'checked_at': 1, 'windows': [{'name': '5h', 'used_pct': 11, 'resets_at': 2}]}}]})
        self.assertEqual([r['vendor'] for r in cli.quota()], ['claude'])

    def test_unreadable_since_is_refused(self):
        rc, out, err = self.run_cli('get', 'events', '--since', '30min')
        self.assertEqual((rc, out), (1, ''))
        self.assertIn('30m', err)

    def test_yaml_problems_are_plain_refusals(self):
        path = os.path.join(self.tmp, 'c.yaml')
        with open(path, 'w') as f:
            f.write('title: x')
        with mock.patch.dict('sys.modules', {'yaml': None}):
            rc, _, err = self.run_cli('plan', '-f', path)
        self.assertEqual((rc, 'PyYAML' in err and 'JSON' in err), (1, True), err)
        try:
            import yaml  # noqa: F401
        except ImportError:
            return      # without PyYAML the first refusal is all there is
        with open(path, 'w') as f:
            f.write('title: a: b')
        rc, _, err = self.run_cli('plan', '-f', path)
        self.assertEqual((rc, 'not valid YAML' in err, err.count('\n')), (1, True, 1), err)

    def test_get_blocked_groups(self):
        # the board's queued lane carries the tick's verdicts (quota gate included); get blocked and describe say the same
        q = lambda i, why: {'id': i, 'state': 'queued', 'reason': why}  # noqa: E731
        gate = 'quota gate: roster unreadable, not starting'
        self.write('state/quest-board.json', {'lanes': {'queued': [q('abc19999beef', 'live slots full'), q('def00000aaaa', 'live slots full'),
                                                                   q('abc12345feed', gate)]}})
        out = self.run_cli('-o', 'json', 'get', 'blocked')[1]
        self.assertEqual(json.loads(out), {'live slots full': ['abc19999beef', 'def00000aaaa'], gate: ['abc12345feed']})
        self.assertIn('live slots full (2)', self.run_cli('get', 'blocked')[1])
        self.assertEqual(json.loads(self.run_cli('-o', 'json', 'describe', 'quest', 'def0')[1])['blocked'], 'live slots full')

    def test_plan_writes_nothing(self):
        before = open(self.backlog).read()
        new = self.write('new.json', {'title': 't', 'note': 'n', 'origin': 'conversation', 'contract': {'allowed_paths': ['docs/cli.md']},
                                      'after': ['def00000aaaa']})
        out = self.run_cli('plan', '-f', new)[1]
        self.assertIn('+ new card', out)
        self.assertIn('0 problem(s)', out)
        bare = self.write('bare.json', {'title': 't', 'note': 'no paths here', 'origin': 'conversation', 'after': ['ffff']})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', bare)[1])
        self.assertEqual(sorted(e['path'] for e in p['problems']), ['after', 'contract.allowed_paths'])
        edit = self.write('edit.json', {'priority': 'P0', 'contract': {'allowed_paths': ['a.py', 'b.py']}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', edit, '--id', 'def0')[1])
        self.assertEqual([(c['field'], c['old']) for c in p['changes']], [('priority', 'P1'), ('contract.allowed_paths', ['a.py'])])
        self.assertEqual(open(self.backlog).read(), before)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'requests')))

    def test_apply_edit_and_refusals(self):
        bad = self.write('bad.json', {'title': 't', 'contract': {'allowed_paths': ['../x']}, 'colour': 'red'})
        before = open(self.backlog).read()
        rc, _, err = self.run_cli('apply', '-f', bad)
        self.assertEqual((rc, open(self.backlog).read(), 'plan has problems' in err), (1, before, True))
        edit = self.write('edit.json', {'contract': {'verify': 'tests/run.sh tests/test_a.py'}})
        self.write('state/quest-runs/def00000aaaa.json', {'id': 'def00000aaaa', 'step': 'test'})
        rc, _, err = self.run_cli('apply', '-f', edit, '--id', 'def0', '--why', 'narrow tests')
        self.assertEqual(('card is in step test' in err, open(self.backlog).read()), (True, before))
        rc, _, _ = self.run_cli('apply', '-f', edit, '--id', 'abc19', '--why', 'narrow tests')
        t = self.tasks()['abc19999beef']
        self.assertEqual(t['contract'], {'done_when': 'x', 'allowed_paths': ['a.py'], 'verify': 'tests/run.sh tests/test_a.py'})
        self.assertIn('tester via avalon cli] edited contract.verify: narrow tests', t['note'])
        self.write('state/quest-runs/def00000aaaa.json', {'id': 'def00000aaaa', 'step': 'build'})
        brief = self.write('brief.json', {'brief': {'what': 'something else'}})
        rc, _, err = self.run_cli('apply', '-f', brief, '--id', 'def0', '--why', 'reword')
        self.assertEqual((rc, 'card is in step build' in err), (1, True))

    def test_apply_new_card_with_after_records_who(self):
        new = self.write('new.json', {'title': 't', 'note': 'n', 'origin': 'conversation', 'contract': {'allowed_paths': ['docs/cli.md']},
                                      'after': ['def00000aaaa']})
        rc, out, err = self.run_cli('-o', 'json', 'apply', '-f', new, '--why', 'approve this round')
        self.assertEqual(rc, 0, err)
        t = self.tasks()[json.loads(out)['created']]
        self.assertEqual(t['after'], ['def00000aaaa'])
        self.assertIn('tester via avalon cli] created: approve this round', t['note'])
        self.assertTrue(os.path.exists(os.path.join(self.state, 'scheduler.lock')))

    def test_plan_lists_every_scope_refusal_apply_makes(self):
        # a never-list directory still gets the whole-directory check (plan runs admission itself)
        tracked = [f'orchestration/schemas/s{i}.json' for i in range(14)] + ['docs/cli.md', '']
        self.enterContext(mock.patch.object(cli.requests, '_tracked', return_value=tracked))
        new = self.write('wide.json', {'title': 't', 'note': 'n', 'origin': 'conversation',
                                       'contract': {'allowed_paths': ['orchestration/schemas/', 'docs/cli.md']}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', new)[1])
        self.assertEqual([e['message'] for e in p['problems']], ['orchestration/schemas/ is a whole directory with 14 tracked files'])
        before = open(self.backlog).read()
        rc, _, err = self.run_cli('apply', '-f', new, '--why', 'x')
        self.assertEqual((rc, 'whole directory with 14 tracked files' in err, open(self.backlog).read()), (1, True, before))
        edit = self.write('edit.json', {'contract': {'allowed_paths': ['orchestration/schemas']}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', edit, '--id', 'def0')[1])
        self.assertEqual([e['path'] for e in p['problems']], ['contract.allowed_paths'])
        why = self.write('why.json', dict(json.load(open(new)), contract={'allowed_paths': ['orchestration/schemas/'], 'wide_scope_why': 'all schemas'}))
        self.assertEqual(json.loads(self.run_cli('-o', 'json', 'plan', '-f', why)[1])['problems'], [])
        # every other refusal submit makes shows in plan too: a test limit without its reason
        slow = self.write('slow.json', dict(json.load(open(why)), contract=dict(json.load(open(why))['contract'], verify_timeout_s=900)))
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', slow)[1])
        self.assertEqual([e['path'] for e in p['problems']], ['contract.verify_timeout_why'])
        rc, _, err = self.run_cli('apply', '-f', slow, '--why', 'review')
        self.assertEqual((rc, 'verify_timeout_s needs verify_timeout_why' in err, open(self.backlog).read()), (1, True, before))
        edit = self.write('edit2.json', {'contract': {'verify_timeout_s': 900}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', edit, '--id', 'def0')[1])
        self.assertEqual([e['path'] for e in p['problems']], ['contract.verify_timeout_why'])

    def test_new_card_contract_fields_come_from_requests(self):
        extra = {'verify_timeout_s': 900, 'verify_timeout_why': 'browser tests are slow', 'wide_scope_why': 'one page'}
        new = self.write('wide.json', {'title': 't', 'note': 'n', 'origin': 'conversation',
                                       'contract': {'allowed_paths': ['docs/cli.md'], 'brand_new': 'yes', **extra}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', new)[1])
        self.assertEqual([e['path'] for e in p['problems']], ['contract.brand_new'])
        self.assertIn('verify_timeout_s', p['problems'][0]['hint'])
        bad = self.write('bad.json', {'title': 't', 'note': 'n', 'origin': 'conversation',
                                      'contract': {'allowed_paths': ['docs/cli.md'], 'verify_timeout_s': '900'}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', bad)[1])   # the type, then submit's own range and reason checks
        self.assertEqual([e['path'] for e in p['problems']], ['contract.verify_timeout_s', 'contract.verify_timeout_s', 'contract.verify_timeout_why'])
        with mock.patch.dict(cli.requests.CONTRACT_FIELDS, brand_new=('str', 'any')):
            rc, out, err = self.run_cli('-o', 'json', 'apply', '-f', new, '--why', 'new field')
        self.assertEqual(rc, 0, err)
        c = self.tasks()[json.loads(out)['created']]['contract']
        self.assertEqual({k: c.get(k) for k in [*extra, 'brand_new']}, dict(extra, brand_new='yes'))

    def test_edit_rejects_a_mistyped_contract(self):
        before = open(self.backlog).read()
        bad = self.write('bad.json', {'contract': 1})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', bad, '--id', 'def0')[1])
        self.assertEqual([(e['path'], e['message']) for e in p['problems']], [('contract', 'must be a object')])
        rc, _, err = self.run_cli('apply', '-f', bad, '--id', 'def0', '--why', 'wrong type')
        self.assertEqual((rc, 'must be a object' in err, open(self.backlog).read()), (1, True, before))
        typed = self.write('typed.json', {'contract': {'max_diff_lines': 'lots'}})
        p = json.loads(self.run_cli('-o', 'json', 'plan', '-f', typed, '--id', 'def0')[1])
        self.assertEqual([e['path'] for e in p['problems']], ['contract.max_diff_lines'])
        rc, _, err = self.run_cli('apply', '-f', typed, '--id', 'def0', '--why', 'wrong type')
        self.assertEqual((rc, 'must be a int' in err, open(self.backlog).read()), (1, True, before))

    def test_delete_records_who(self):
        rc, _, err = self.run_cli('delete', 'quest', 'def0', '--reason', 'duplicate')
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.tasks()['def00000aaaa']['closed_reason'], 'duplicate [by tester via avalon cli]')

    def test_set_priority_records_why(self):
        held, write = [], cli.requests._write

        def probe(*a, **k):             # the write happens while the tick's scheduler lock is held (no start in between)
            with open(os.path.join(self.state, 'scheduler.lock')) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    held.append(True)
            return write(*a, **k)
        with mock.patch.object(cli.requests, '_write', probe):
            rc, out, _ = self.run_cli('-o', 'json', 'set', 'priority', 'def0', 'P0', '--why', 'blocks the patrol')
        self.assertEqual(held, [True])
        self.assertEqual(json.loads(out), {'id': 'def00000aaaa', 'priority': 'P0'})
        self.assertIn('priority P1 -> P0: blocks the patrol', self.tasks()['def00000aaaa']['note'])
        self.assertEqual(self.run_cli('set', 'priority', 'def0', 'P9', '--why', 'x')[0], 1)

    def test_get_quests_json_and_table(self):
        board = {'lanes': {'queued': [{'id': 'abc19999beef', 'priority': 'P1', 'state': 'queued', 'step': None, 'title': 'card'}],
                           'parked': [{'id': 'abc12345feed', 'priority': 'P0', 'state': 'parked', 'step': 'review', 'title': 'p'}]}}
        self.write('state/quest-board.json', board)
        _, out, _ = self.run_cli('-o', 'json', 'get', 'quests', '--state', 'parked')
        self.assertEqual([c['id'] for c in json.loads(out)], ['abc12345feed'])
        _, out, _ = self.run_cli('get', 'quests', '--priority', 'P1')
        self.assertEqual(out.splitlines()[1].split()[:3], ['abc19999', 'P1', 'queued'])

    def test_uninstall_keeps_or_purges_and_respects_foreign_link(self):
        for system, purge in (('Linux', False), ('Darwin', True)):
            with self.subTest(system=system, purge=purge):
                home, fbin, log = os.path.join(self.tmp, f'h-{system}'), os.path.join(self.tmp, f'b-{system}'), os.path.join(self.tmp, f'c-{system}.log')
                os.makedirs(home), os.makedirs(fbin)
                for cmd, body in (('uname', f'echo {system}'), ('systemctl', f'echo "systemctl $*" >> "{log}"'), ('launchctl', f'echo "launchctl $*" >> "{log}"')):
                    p = os.path.join(fbin, cmd)
                    open(p, 'w').write(f'#!/bin/sh\n{body}\n'), os.chmod(p, 0o755)
                root = os.path.join(home, '.local/share/avalon')
                svc = '.config/systemd/user/avalon-site.service' if system == 'Linux' else 'Library/LaunchAgents/dev.avalon.site.plist'
                for rel in ('.config/avalon/paths.json', '.local/share/avalon/core/bin/avalon', '.local/share/avalon/venv/bin/python3', '.local/share/avalon/worktrees/wt/a',
                            '.local/share/avalon/state/local-token', '.cache/avalon-cpu-slots/s', '.cache/avalon-verify/v', svc, 'Library/Logs/avalon/site.log'):
                    fp = os.path.join(home, rel)
                    os.makedirs(os.path.dirname(fp), exist_ok=True)
                    open(fp, 'w').write(json.dumps({'ROOT': root, 'CORE': f'{root}/core', 'STATE': f'{root}/state', 'WORKTREES': f'{root}/worktrees', 'EDITION': 'public'}) if rel.endswith('paths.json') else 'x')
                os.makedirs(os.path.join(home, '.local/bin'), exist_ok=True)
                link = os.path.join(home, '.local/bin/avalon')
                open(link, 'w').write('foreign') if purge else os.symlink(f'{root}/core/bin/avalon', link)
                with mock.patch.dict(os.environ, {'HOME': home, 'PATH': fbin + os.pathsep + os.environ['PATH']}):
                    with mock.patch('builtins.input', return_value=''):
                        self.assertEqual(self.run_cli('uninstall')[:2], (0, 'nothing changed\n'))
                    rc, out, err = self.run_cli('uninstall', '--yes', *(['--purge'] if purge else []))
                self.assertEqual(rc, 0, err)
                self.assertIn('systemctl --user disable' if system == 'Linux' else 'launchctl bootout', open(log).read())
                self.assertFalse(os.path.exists(f'{root}/core') or os.path.exists(f'{home}/.cache/avalon-cpu-slots'))
                self.assertEqual((os.path.exists(link), os.path.exists(f'{home}/.config/avalon/paths.json'), os.path.exists(f'{root}/state/local-token')), (purge, not purge, not purge))
                self.assertIn('kept: none' if purge else f'{root}/state', out)


if __name__ == '__main__':
    unittest.main()

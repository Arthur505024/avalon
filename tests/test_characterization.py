"""A recording of the scheduler: with a fixed fake work list, quota and quest_runner, call scheduler.tick again and again as a fixed clock moves
on, and compare scheduler-actions.jsonl and shadow_decisions.jsonl (without times) and the final state of each card with
tests/golden/scheduler-sequence.json. A change of structure must pass without touching the golden file. Only UPDATE_GOLDEN=1 overwrites it. No
model call, no child process, no git, no network; all state is in a temporary folder."""
import _util  # noqa: F401  replaces HOME first
import contextlib, copy, io, json, os, subprocess, tempfile, unittest, warnings
from unittest import mock

import decide
import quest_runner
import scheduler

HERE = os.path.dirname(os.path.realpath(__file__))
FIX = os.path.join(HERE, 'fixtures', 'characterization')
GOLDEN = os.path.join(HERE, 'golden', 'scheduler-sequence.json')
CONTRACT = {'done_when': 'fixture card is done', 'allowed_paths': ['fixture.txt'], 'verify': 'fixture check'}
BRIEF = {'what': 'fixture card', 'see': ['fixture result']}


def _read(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


class FakeRunner:
    """Stand-in for quest_runner: a start makes a record, each tick reports a step from run.json; close and park change the temporary work list."""

    def __init__(self, scripts, backlog):
        self.scripts, self.backlog = scripts, backlog
        self.runs, self.attempts = {}, {}

    def _edit(self, qid, **fields):
        with open(self.backlog) as f:
            data = json.load(f)
        for t in data['tasks']:
            if t['id'] == qid:
                t.update(fields)
        with open(self.backlog, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=1)

    def start(self, task, cfg, now):
        qid, n = task['id'], self.attempts.get(task['id'], 0)
        self.attempts[qid] = n + 1
        plan = (self.scripts.get(qid) or [[]])
        self.runs[qid] = {'id': qid, 'step': 'build', 'todo': list(plan[min(n, len(plan) - 1)])}
        crew = quest_runner._crew(task, cfg)
        return {'id': qid, 'action': 'start', 'step': 'build', 'reason': f'fake start #{n + 1} by {crew[0]}/{crew[1]}'}

    def advance_all(self, tasks_by_id, cfg, quota_ok=None, now=None):
        acts = []
        for qid in sorted(self.runs):
            run = self.runs[qid]
            if not run['todo']:
                continue
            step = run['todo'].pop(0)
            if step == 'close':
                del self.runs[qid]
                self._edit(qid, status='done')
                acts.append({'id': qid, 'action': 'close', 'step': 'done', 'reason': 'fake runner: merged and live'})
            elif step == 'park':
                del self.runs[qid]
                self._edit(qid, status='paused', paused_reason='fake runner: tests failed twice')
                acts.append({'id': qid, 'action': 'park', 'step': 'parked', 'reason': 'fake runner: tests failed twice'})
            else:
                run['step'] = step
                acts.append({'id': qid, 'action': 'advance', 'step': step, 'reason': f'fake runner: now at {step}'})
        return acts

    def active(self):
        return sorted(self.runs)

    def load(self, qid):
        run = self.runs.get(qid)
        return {'id': qid, 'step': run['step']} if run else None


def _no_subprocess(*a, **k):
    raise AssertionError(f'characterization run tried to start a subprocess: {a[:1]}')


def replay():
    """Play the script once; returns (list of records, stderr text)."""
    run, cfg, roster = _read('run.json'), _read('scheduler.json'), _read('roster.json')
    tasks = _read('backlog.json')['tasks']
    for t in tasks:
        t.setdefault('brief', BRIEF)
        t.setdefault('contract', dict(CONTRACT, **({'crew': t.pop('contract_crew'), 'crew_by': {'by': 'fixture', 'words': 'pinned on purpose'}}
                                                    if 'contract_crew' in t else {})))
    with tempfile.TemporaryDirectory(prefix='avalon-char-') as home:
        state = os.path.join(home, _util.STATE_REL)
        os.makedirs(state)
        backlog = os.path.join(home, 'tasks.json')
        with open(backlog, 'w') as f:
            json.dump({'tasks': tasks}, f, ensure_ascii=False, indent=1)
        os.chmod(backlog, 0o640)
        fake = FakeRunner(run['scripts'], backlog)

        def write_roster(now):
            r = copy.deepcopy(roster)
            r['checked_at'] = now
            for a in r['agents']:
                a['quota']['checked_at'] = now
                for w in a['quota']['windows']:
                    w.update(checked_at=now, resets_at=run['now'] + w.pop('resets_in_s'))
            with open(os.path.join(state, 'roster.json'), 'w') as f:
                json.dump(r, f)

        records, err = [], io.StringIO()
        patches = [
            mock.patch.dict(os.environ, {'HOME': home}),
            mock.patch.object(decide, 'STATE', state), mock.patch.object(decide, 'LEDGER', os.path.join(state, 'ledger.jsonl')),
            mock.patch.object(decide, 'POLICY', _util.fixture_config('policy.json')),
            mock.patch.object(decide, 'CAPS', _util.fixture_config('capabilities.json')),
            mock.patch.object(decide, '_quest_grades', lambda path=None, real=decide._quest_grades: real(path or backlog)),
            mock.patch.object(scheduler, 'BACKLOG', backlog), mock.patch.object(quest_runner, 'BACKLOG', backlog),
            mock.patch.object(scheduler, 'load_config', return_value=cfg),
            mock.patch.object(scheduler, 'unmerged_count', return_value=run['unmerged_count']),
            mock.patch.object(scheduler, 'psi', side_effect=lambda kind: run['psi_cpu'] if kind == 'cpu' else run['psi_mem']),
            mock.patch.object(quest_runner, 'start', fake.start), mock.patch.object(quest_runner, 'advance_all', fake.advance_all),
            mock.patch.object(quest_runner, 'active', fake.active), mock.patch.object(quest_runner, 'load', fake.load),
            mock.patch.object(quest_runner, 'park_followers', return_value=[]),
            mock.patch.object(quest_runner, 'park_running_followers', return_value=[]),
            mock.patch.object(quest_runner, 'adopt', side_effect=AssertionError('no adoption in this script')),
            mock.patch.object(quest_runner, 'Popen', _no_subprocess), mock.patch.object(quest_runner, 'run', _no_subprocess),
            mock.patch.object(subprocess, 'Popen', _no_subprocess),
            mock.patch.dict(quest_runner.GATED, clear=True),
        ]
        with contextlib.ExitStack() as stack, contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter('ignore', ResourceWarning)     # as in tests/run.sh; any other output on stderr is a failure
            for p in patches:
                stack.enter_context(p)
            seen = {'scheduler-actions.jsonl': 0, 'shadow_decisions.jsonl': 0}
            for i in range(1, run['ticks'] + 1):
                now = run['now'] + (i - 1) * run['step_s']
                for ev in run['events'].get(str(i), []):
                    fake._edit(ev['id'], **ev.get('set', {}))
                    with open(backlog) as f:
                        data = json.load(f)
                    for t in data['tasks']:
                        for k in ev.get('unset', []) if t['id'] == ev['id'] else []:
                            t.pop(k, None)
                    with open(backlog, 'w') as f:
                        json.dump(data, f, ensure_ascii=False, indent=1)
                    records.append({'tick': i, 'kind': 'event', 'id': ev['id'], 'set': ev.get('set', {})})
                write_roster(now)
                scheduler.tick(now)
                for name, kind in (('scheduler-actions.jsonl', 'action'), ('shadow_decisions.jsonl', 'shadow')):
                    try:
                        with open(os.path.join(state, name)) as f:
                            lines = f.read().splitlines()
                    except FileNotFoundError:
                        lines = []
                    for line in lines[seen[name]:]:
                        row = json.loads(line)
                        if kind == 'action':
                            records.append({'tick': i, 'kind': kind, 'id': row['id'], 'action': row['action'],
                                            'step': row['step'], 'reason': row['reason']})
                        else:
                            records.append({'tick': i, 'kind': kind, 'id': row['quest_id'], 'action': row['shadow_action'],
                                            'reason': row['reason'], 'skipped': dict(sorted(row['skipped'].items()))})
                    seen[name] = len(lines)
        with open(backlog) as f:
            for t in sorted(json.load(f)['tasks'], key=lambda t: t['id']):
                records.append({'kind': 'final', 'id': t['id'], 'status': t.get('status'), 'closed_as': t.get('closed_as'),
                                'paused_reason': t.get('paused_reason')})
    return records, err.getvalue()


def dump(records):
    return '[\n' + ',\n'.join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in records) + '\n]\n'


class SchedulerCharacterization(unittest.TestCase):
    def test_sequence_matches_golden(self):
        records, err = replay()
        self.assertNotIn('real state folder', err)
        self.assertEqual(err, '', 'tick printed errors during the replay')
        got = [json.loads(json.dumps(r)) for r in records]
        if os.environ.get('UPDATE_GOLDEN') == '1':
            os.makedirs(os.path.dirname(GOLDEN), exist_ok=True)
            with open(GOLDEN, 'w') as f:
                f.write(dump(records))
        with open(GOLDEN) as f:
            want = json.load(f)
        if got == want:
            return
        i = next((n for n, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
        show = lambda rows: '\n'.join(f'  {n}: {json.dumps(r, ensure_ascii=False, sort_keys=True)}'
                                      for n, r in enumerate(rows) if i - 2 <= n <= i + 2)
        self.fail(f'scheduler sequence changed at record {i} (got {len(got)} records, golden {len(want)}).\n'
                  f'golden:\n{show(want)}\nnow:\n{show(got)}\n'
                  'If the change is intended, rerun with UPDATE_GOLDEN=1 and review the golden diff.')

    def test_scenario_covers_the_required_cases(self):
        """The script must not get thinner: every important case (start, gates, `after`, park, expiry, close) must appear in the golden file."""
        with open(GOLDEN) as f:
            text = f.read()
        for needle in ('"action": "start"', 'slots full', 'quota gate:', 'because codex below its floor', 'waiting on char-b to merge',
                       '"action": "park"', '"kind": "event"', '"action": "expire"', '"action": "close"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertGreaterEqual(text.count('"kind": "final"'), 6)


if __name__ == '__main__':
    unittest.main()

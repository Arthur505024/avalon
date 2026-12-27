"""Demo mode (docs/demo-mode.md): write a complete, neutral, reproducible state into an empty folder.
  python3 orchestration/demo.py seed <dir> [--now EPOCH|now]
Then start the site with AVALON_DEMO=<dir>: every host and state path resolves inside <dir> (orchestration/paths.py),
the site runs as the public edition, read-only, with a demo badge. Same --now (default fixed) = identical files."""
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone

NOW = 1796364000            # fixed default clock, so two seeds give identical files
TZ = timezone(timedelta(hours=8))
AGENTS = [('builder', 'Builder', ['claude']), ('researcher', 'Researcher', ['antigravity'])]
# (key, title, lane, priority, grade, extra); lanes: queue, slot, live, parked, mother, kid
QUESTS = [
    ('csv', 'Add CSV export to the reading list', 'queue', 'P1', 'dev', {}),
    ('habit', 'Show weekly totals on the habit tracker', 'queue', 'P2', 'simple', {}),
    ('notes', 'Archive notes older than a year', 'queue', 'P3', 'simple', {}),
    ('thumbs', 'Speed up photo gallery thumbnails', 'slot', 'P1', 'dev', {'step': 'build'}),
    ('tz', 'Fix the time zone in calendar sync', 'queue', 'P1', 'simple', {}),
    ('dark', 'Dark mode for the recipe viewer', 'live', 'P2', 'simple', {}),
    ('retry', 'Retry a failed backup once before alerting', 'live', 'P1', 'dev', {}),
    ('charts', 'Upgrade the chart library', 'parked', 'P2', 'dev', {'detail': 'tests failed after two rounds'}),
    ('uploads', 'Move uploads to a dated folder layout', 'parked', 'P3', 'simple', {'detail': 'scope check failed: touched a locked area'}),
    ('offline', 'Offline mode for the shopping list', 'mother', 'P1', 'heavy', {}),
    ('cache', 'Cache the shopping list in the browser', 'kid', 'P1', 'dev', {'step': 'build'}),
    ('sync', 'Sync offline edits when back online', 'kid', 'P1', 'dev', {'after': ['cache']}),
]
HOLDS = [('slots', 'csv', 'both work slots are busy'), ('after', 'sync', 'waits for an earlier card'),
         ('p3', 'notes', 'P3 waits while higher priorities are queued'), ('slots', 'habit', 'both work slots are busy')]
FEED = [('Summarise what changed on the board today', '2 cards went live, 1 was parked after failing tests.'),
        ('Why is the chart upgrade parked?', 'Its tests failed twice; it waits for you to retry or drop it.'),
        ('Plan offline mode for the shopping list', 'Split into 2 child cards: cache first, then sync.')]


def qid(key):
    return hashlib.sha256(f'demo:{key}'.encode()).hexdigest()[:16]


def _write(root, rel, data):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        if isinstance(data, str):
            f.write(data)
        elif isinstance(data, list):
            f.writelines(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n' for r in data)
        else:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)


def _stamp(t):
    return datetime.fromtimestamp(t, TZ).strftime('%Y-%m-%dT%H:%M:%S%z')


def _tasks(now):
    tasks, runs = [], {}
    kids = [qid(q[0]) for q in QUESTS if q[2] == 'kid']
    for i, (key, title, lane, prio, grade, x) in enumerate(QUESTS):
        t = {'id': qid(key), 'title': title, 'status': 'done' if lane == 'live' else 'todo', 'priority': prio,
             'grade': grade, 'source': 'demo', 'added': now - 86400 * 3 + i * 3600, 'origin': 'conversation',
             'contract': {'done_when': f'{title} works and its tests pass', 'allowed_paths': [f'app/{key}/'],
                          'verify': ['tests/run.sh'], 'max_diff_lines': 200}}
        if lane == 'parked':
            t['state'] = 'parked'
        if lane == 'mother':
            t['children'] = kids
        if lane == 'kid':
            t.update(parent=qid('offline'), chain='plan-offline', after=[qid(a) for a in x.get('after', [])])
        tasks.append(t)
        started = t['added'] + 7200
        if lane == 'slot' or (lane == 'kid' and 'step' in x):
            runs[f'{t["id"]}.json'] = {'id': t['id'], 'step': x.get('step', 'children'), 'round': 1, 'started': started,
                                       'step_started': now - 600, 'history': [{'event': 'launch', 'ts': started, 'detail': 'claude sonnet'}]}
        elif lane == 'live':
            hist = [{'event': 'launch', 'ts': started}, {'event': 'merged', 'ts': started + 1800},
                    {'event': 'done', 'step': 'deploy', 'ts': started + 2400}]
            runs[f'done/{t["id"]}.json'] = {'id': t['id'], 'step': 'done', 'round': 1, 'started': started, 'history': hist}
        elif lane == 'parked':
            hist = [{'event': 'launch', 'ts': started}, {'event': 'park', 'ts': started + 3000, 'detail': x['detail']}]
            runs[f'parked/{t["id"]}.json'] = {'id': t['id'], 'step': 'test', 'round': 2, 'started': started, 'history': hist}
    return tasks, runs


def seed(root, now=NOW):
    root = os.path.abspath(root)
    if os.path.exists(root) and os.listdir(root):
        raise SystemExit(f'{root} is not empty')
    os.environ['AVALON_DEMO'] = root          # before the imports below: every path they resolve lands in root
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import quest_board, scheduler
    state = os.path.join(root, 'state')
    tasks, runs = _tasks(now)
    _write(root, 'root/core/backlog/tasks.json', {'tasks': tasks})
    for rel, run in runs.items():
        _write(state, f'quest-runs/{rel}', run)
    _write(root, 'root/core/reference/agents.json',
           {'agents': [{'agent': a, 'label': lb, 'account': 'demo', 'providers': pv} for a, lb, pv in AGENTS]})
    _write(root, 'root/status/logins.json', {'checked_at': now - 300, 'agents': [
        {'agent': a, 'providers': [{'provider': p, 'logged_in': True} for p in pv]} for a, _, pv in AGENTS]})
    for a, _, _ in AGENTS:
        _write(root, f'root/status/{a}.md', f'updated: {_stamp(now - 900)}\ndoing: working through the demo board\n'
                                            'waiting_on: none\nopen:\n- none\nnotes: sample data\n')
    _write(state, 'usage/claude.json', {'checked_at': now - 600,
                                        'five_hour': {'used_pct': 34, 'resets_at': now + 3 * 3600},
                                        'seven_day': {'used_pct': 58, 'resets_at': now + 3 * 86400}})
    _write(state, 'usage/antigravity.json', {'checked_at': now - 900, 'windows': [
        {'group': 'gemini', 'name': '5h', 'used_pct': 12, 'resets_at': now + 2 * 3600},
        {'group': 'gemini', 'name': 'weekly', 'used_pct': 41, 'resets_at': now + 5 * 86400}]})
    _write(state, 'rule-holds.jsonl', [{'ts': _stamp(now - 3600 * (i + 1)), 'rule_id': r, 'card': qid(k), 'reason': why}
                                       for i, (r, k, why) in enumerate(HOLDS)])
    _write(state, 'talk.jsonl', [{'id': f'demo{i}', 'ts': now - 5400 + i * 1200, 'provider': 'claude', 'env': 'demo',
                                  'prompt': p, 'reply': r, 'status': 'done'} for i, (p, r) in enumerate(FEED)])
    cfg = dict(scheduler.load_config(), cpu_slots=2)     # fixed: the default counts this machine's cores
    snap = {'now': now, 'running': [], 'data_at': now, 'taipei_hm': datetime.fromtimestamp(now, TZ).strftime('%H:%M'),
            'quota_ok': {'claude': True, 'antigravity': True}, 'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1,
            'quests': scheduler._quests(tasks)}
    quest_board.publish(state, {t['id']: t for t in tasks}, snap, cfg, [], scheduler._board_queue)
    for side in ('private', 'state/quest-runs/cpu-slots'):     # made by the engine on import (git repo, lock files); the site rebuilds them
        shutil.rmtree(os.path.join(root, side), ignore_errors=True)
    return root


def main(argv):
    if len(argv) not in (2, 4) or argv[0] != 'seed' or (len(argv) == 4 and argv[2] != '--now'):
        raise SystemExit('usage: demo.py seed <dir> [--now EPOCH|now]')
    now = NOW if len(argv) == 2 else int(time.time()) if argv[3] == 'now' else int(argv[3])
    print(seed(argv[1], now))


if __name__ == '__main__':
    main(sys.argv[1:])

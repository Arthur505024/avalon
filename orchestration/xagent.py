"""Read cross-agent waiting and inbox health signals from local status files."""
import json
import os
import re
import time
from statistics import median

import paths

STATUS_DIR = paths.STATUS
ROSTER = f'{paths.CORE}/reference/agents.json'
INBOX_HEALTH = f'{STATUS_DIR}/inbox-health.json'
INBOX_LEDGER = f'{STATUS_DIR}/inbox-ledger.jsonl'
HUB_NAMES = ('hub', 'avalon', '中樞')
HUB_RE = re.compile(r'(?<![a-z0-9])(?:hub|avalon)(?![a-z0-9])|中樞')    # whole words: not the "hub" in GitHub
WAIT_WARN_S = 6 * 3600
WAIT_BAD_S = 24 * 3600
INBOX_BAD_S = 48 * 3600
GUARD_STALE_S = 30 * 60
PARKED_DIR = os.path.join(paths.STATE, 'quest-runs', 'parked')
BACKLOG = f'{paths.CORE}/backlog/tasks.json'
PARK_BAD_S = 24 * 3600


def waiting_on_hub(now=None):
    now = time.time() if now is None else now
    try:
        with open(ROSTER, encoding='utf-8') as f:
            roster = json.load(f)
    except (OSError, ValueError):
        return []
    agents = roster.get('agents') if isinstance(roster, dict) else None
    if not isinstance(agents, list):
        return []

    rows = []
    for row in agents:
        agent = row.get('agent') if isinstance(row, dict) else None
        if not isinstance(agent, str) or not agent or agent.lower() in HUB_NAMES or '/' in agent:
            continue
        try:
            with open(os.path.join(STATUS_DIR, f'{agent}.md'), encoding='utf-8') as f:
                lines = f.read().splitlines()
                since = int(os.fstat(f.fileno()).st_mtime)
        except (OSError, ValueError):
            continue
        waiting = ''
        for line in lines:
            match = re.match(r'^waiting_on:\s*(.*)$', line)
            if match:
                waiting = match[1].strip()
        lower = waiting.lower()
        if not lower.startswith('none') and HUB_RE.search(lower):
            rows.append({'agent': agent, 'text': waiting[:160], 'since': since, 'age_s': now - since})
    return rows


def inbox_findings(now=None):
    now = time.time() if now is None else now
    try:
        with open(INBOX_HEALTH, encoding='utf-8') as f:
            health = json.load(f)
    except FileNotFoundError:
        return [{'kind': 'guard-missing', 'agent': None, 'level': 'warn',
                 'text': 'Inbox guard has not reported yet (root install in skills/inbox/README.md)'}]
    except (OSError, ValueError):
        return []
    if not isinstance(health, dict):
        return []

    rows = []
    ts = health.get('ts')
    if isinstance(ts, (int, float)) and now - ts > GUARD_STALE_S:
        rows.append({'kind': 'guard-stale', 'agent': None, 'level': 'bad',
                     'text': f'Inbox guard last reported {(now - ts) / 60:.0f} minutes ago'})
    agents = health.get('agents')
    if not isinstance(agents, dict):
        return rows
    for agent, status in agents.items():
        if not isinstance(status, dict):
            continue
        hook = status.get('hook')
        if isinstance(hook, str) and (hook == 'missing' or hook.startswith('error:')):
            rows.append({'kind': 'hook', 'agent': agent, 'level': 'bad',
                         'text': f'{agent} inbox hook is {hook}'})
        pending, oldest = status.get('pending'), status.get('oldest_s')
        if (isinstance(pending, int) and pending > 0
                and isinstance(oldest, (int, float)) and oldest > WAIT_WARN_S):
            if agent == 'hub':
                text = f'avalon has {pending} request(s) from other agents waiting {oldest / 3600:.1f}h'
            else:
                text = (f'{agent} has {pending} request(s) waiting {oldest / 3600:.1f}h'
                        ' — it sees them the next time its conversation opens')
            rows.append({'kind': 'inbox-old', 'agent': agent,
                         'level': 'bad' if oldest > INBOX_BAD_S else 'warn', 'text': text})
    return rows


def ledger_stats(now=None, days=7):
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    waits, by_agent = [], {}
    gone = 0
    try:
        with open(INBOX_LEDGER, encoding='utf-8', errors='replace') as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                ts = row.get('ts')
                if not isinstance(ts, (int, float)) or not cutoff <= ts <= now:
                    continue
                if row.get('outcome') == 'gone':
                    gone += 1
                elif row.get('outcome') == 'done':
                    agent, waited = row.get('to'), row.get('waited_s')
                    if isinstance(agent, str) and isinstance(waited, (int, float)) and 0 <= waited < float('inf'):
                        waits.append(waited)
                        by_agent.setdefault(agent, []).append(waited)
    except OSError:
        return {'handled': 0, 'gone': 0, 'median_wait_s': None, 'by_agent': {}}
    return {'handled': len(waits), 'gone': gone, 'median_wait_s': median(waits) if waits else None,
            'by_agent': {agent: {'handled': len(values), 'median_wait_s': median(values)}
                         for agent, values in by_agent.items()}}


def parked_findings(now=None):
    now = time.time() if now is None else now
    try:
        with open(BACKLOG) as f:
            cards = {t.get('id'): t for t in json.load(f).get('tasks', [])}
        names = sorted(n for n in os.listdir(PARKED_DIR) if n.endswith('.json'))
    except (OSError, ValueError, AttributeError):
        return []
    rows = []
    for name in names:
        try:
            with open(os.path.join(PARKED_DIR, name)) as f:
                st = json.load(f)
            card = cards.get(st.get('id', name[:-5]))
            if not card or card.get('status') != 'paused':
                continue
            hist = [h for h in st['history'] if h.get('event') == 'park']
            age = now - hist[-1]['ts']
            why = str(card.get('paused_reason') or hist[-1].get('detail') or '')[:160]
            bad = age >= PARK_BAD_S
            tail = 'Resume or drop it on the Backlog page.' if bad else 'The system will retry or split it.'
            rows.append({'kind': 'quest-parked', 'level': 'bad' if bad else 'info',
                         'text': f"Quest parked: {card.get('title', '')}: {why}. {tail}"})
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
    return rows


def findings(now=None):
    now = time.time() if now is None else now
    rows = [{'kind': 'waiting-on-hub', 'agent': row['agent'],
             'level': 'bad' if row['age_s'] >= WAIT_BAD_S else 'warn',
             'text': f"{row['agent']} is waiting on avalon: {row['text']}"}
            for row in waiting_on_hub(now)]
    return rows + inbox_findings(now) + parked_findings(now)

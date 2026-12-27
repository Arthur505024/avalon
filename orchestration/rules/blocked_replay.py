"""What if? Replays the last 14 days of scheduler-actions.jsonl and counts the parks that would be blocks under the codes of rules/blocked.py,
and the hours those cards would not have been parked. Writes docs/reports/blocked-dualrun-<date>.md. See docs/blocked-queue.md.

    python3 orchestration/rules/blocked_replay.py [--state DIR] [--days 14] [--out docs/reports]
"""
import argparse, datetime, json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import paths  # noqa: E402

DAYS = 14
LEAVE = ('start', 'resume', 'rescue', 'retry', 'merge', 'done', 'close', 'unpause')   # a park ends: the card moved on or was closed
CHAIN_PREDECESSOR_PARKED = re.compile(r'chain predecessor \S+ parked')
# text in the reason of a park -> code of a block; the first match counts, no match stays a park
RULES = (
    ('goal_budget', ('switched off (budget)', 'goal budget')),
    ('goal_off', ('goal ', 'switched off')),
    ('chain_parked', ('now parked', 'previous card parked', 'chain parked', 'after parked')),
    ('quiet_window', ('trading window', 'quiet window', 'quiet hours')),
    ('deploy_lock', ('deploy lock', 'deploy gate')),
    ('main_red', ('already failing on main', 'red on main', 'pre-existing')),
    ('quota', ('waiting for quota', 'waited 26 h for quota', 'no quota to dispatch', 'quota exhausted', 'out of quota', '額度')),
)


def code_of(row):
    """The code a park would get, or None when it stays a park.
    Old rows may lack a cause, so the fixed texts of review rejections and chain parks are checked first.
    With another cause (crash, test_fail, ...) quota words at the end of the reason come from the log and do not mean quota."""
    cause = row.get('cause')
    reason = str(row.get('reason') or '').strip().lower()
    summary = str(row.get('summary') or '').strip().lower()
    headline = (reason or summary).partition('\n')[0]
    if cause == 'review_reject' or headline.startswith(('review still failing', 'second review still reject')):
        return None
    if CHAIN_PREDECESSOR_PARKED.fullmatch(headline):
        return 'chain_parked'
    text = f'{reason} {summary}'
    for code, pats in RULES:
        if code == 'quota' and cause not in (None, 'quota'):
            continue
        if code == 'goal_off':
            if all(p in text for p in pats):
                return code
        elif any(p in text for p in pats):
            return code
    return 'quota' if cause == 'quota' else None


def _ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return datetime.datetime.strptime(str(v), '%Y-%m-%dT%H:%M:%S%z').timestamp()
    except ValueError:
        return None


def replay(rows, now, days=DAYS):
    """{parks, relogged, blocked: {code: count}, hours: {code: hours}}. A park lasts until the next LEAVE action of the card, or until now. A
    second park row without a LEAVE in between is the same park logged again: it counts only in relogged."""
    since, out = now - days * 86400, {'parks': 0, 'relogged': 0, 'blocked': {}, 'hours': {}}
    rows = sorted((r for r in rows if _ts(r.get('ts')) is not None), key=lambda r: _ts(r['ts']))
    open_until = {}     # card -> end of its present park (the next LEAVE, or now)
    for i, r in enumerate(rows):
        t = _ts(r['ts'])
        if r.get('action') != 'park' or t > now:
            continue
        qid = r.get('id')
        if qid in open_until and t < open_until[qid]:
            out['relogged'] += since <= t
            continue
        end = next((_ts(x['ts']) for x in rows[i + 1:] if x.get('id') == qid and x.get('action') in LEAVE), now)
        open_until[qid] = min(end, now)
        if t < since:       # parks that began earlier only help to find repeated rows
            continue
        out['parks'] += 1
        code = code_of(r)
        if code:
            out['blocked'][code] = out['blocked'].get(code, 0) + 1
            out['hours'][code] = round(out['hours'].get(code, 0) + (open_until[qid] - t) / 3600, 1)
    return out


def read(path):
    rows = []
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return None
    return rows


def report(res, now, days=DAYS, source='scheduler-actions.jsonl'):
    day = datetime.datetime.fromtimestamp(now).strftime('%Y-%m-%d')
    head = f'# 被擋住狀態雙跑:最近 {days} 天的擱置({day})\n\n來源:`{source}`,由 `orchestration/rules/blocked_replay.py` 產生。\n\n'
    moved = sum(res['blocked'].values())
    lines = [f"- 擱置 {res['parks']} 次,其中 {moved} 次會改成被擋(不擱置),"
             f"移出擱置 {round(sum(res['hours'].values()), 1)} 小時。",
             f"- 同卡還擱著又重記的 park {res.get('relogged', 0)} 筆,不另計。", '', '| 代碼 | 次數 | 移出擱置時數 |', '|---|---|---|']
    lines += [f'| `{c}` | {n} | {res["hours"][c]} |' for c, n in sorted(res['blocked'].items(), key=lambda x: -x[1])]
    return head + '\n'.join(lines) + '\n'


def main(argv=None, now=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--state', default=None, help='預設 paths.STATE')
    ap.add_argument('--days', type=int, default=DAYS)
    ap.add_argument('--out', default=os.path.join(os.path.dirname(__file__), '..', '..', 'docs', 'reports'))
    a = ap.parse_args(argv)
    now = now if now is not None else datetime.datetime.now().timestamp()
    src = os.path.join(a.state or paths.STATE, 'scheduler-actions.jsonl')
    rows = read(src)
    if rows is None:        # nothing read: keep the old report and its numbers
        print(f'cannot read {src}; no report written', file=sys.stderr)
        return None
    res = replay(rows, now, a.days)
    path = os.path.join(a.out, f"blocked-dualrun-{datetime.datetime.fromtimestamp(now).strftime('%Y-%m-%d')}.md")
    os.makedirs(a.out, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(report(res, now, a.days))
    print(path)
    return path


if __name__ == '__main__':
    sys.exit(0 if main() else 1)

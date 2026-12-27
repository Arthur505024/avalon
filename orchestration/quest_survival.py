#!/usr/bin/env python3
"""Did a merge survive its first 7 days? Runs once a day, looks at git only, uses no model.

Every card in quest-runs/done/ with a merge_sha that is older than 7 days gets a block "survival":
- reverted: a commit on main says "This reverts commit <full sha>", the standard text of git revert.
- rewritten_ratio: share of the lines this merge added that no longer came from it in main 7 days later (changed or deleted).
  Found with git blame; binary files are skipped; None when it added no line.
- survived_7d: not reverted, and rewritten_ratio at most "survival".max_rewritten in scheduler.json (0.5). Without a ratio only the first counts.
An unknown sha is named in skipped, and nothing is written. Each block is also a line in quest-events.jsonl (field='survival').

Command line: quest_survival.py run [--dry]
"""
import json, os, re, subprocess, sys, tempfile, time
from datetime import datetime, timedelta, timezone

import paths

HERE = os.path.dirname(os.path.realpath(__file__))
MAIN = paths.CORE
DAYS = 7
MAX_REWRITTEN = 0.5
TZ = timezone(timedelta(hours=8))
SHA_RE = re.compile(r'^[0-9a-f]{7,40}$')
BLAME_RE = re.compile(r'^([0-9a-f]{40}) \d+ \d+')


def _state_dir(state_dir=None):
    return state_dir or paths.STATE


def _cfg(raw=None):
    if raw is None:
        try:
            with open(f'{HERE}/scheduler.json', encoding='utf-8') as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = {}
    g = raw.get('survival') if isinstance(raw, dict) and isinstance(raw.get('survival'), dict) else {}
    m = g.get('max_rewritten')
    ok = isinstance(m, (int, float)) and not isinstance(m, bool) and 0 <= m <= 1
    return {'max_rewritten': float(m) if ok else MAX_REWRITTEN}


def _git_default(repo):
    def git(*args):
        r = subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True, timeout=120)
        return r.stdout if r.returncode == 0 else None
    return git


def analyze(sha, now, git, max_rewritten=MAX_REWRITTEN):
    """('ok', survival block), ('young', None) before 7 days, or ('unknown', reason). git(*args) returns stdout or None."""
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        return 'unknown', 'bad merge_sha'
    full = (git('rev-parse', '--verify', '--quiet', f'{sha}^{{commit}}') or '').strip()
    ct = (git('show', '-s', '--format=%ct', full) or '').strip() if full else ''
    if not ct.isdigit():
        return 'unknown', 'merge commit not found in git'
    merged = int(ct)
    cutoff = merged + DAYS * 86400
    if now < cutoff:
        return 'young', None
    # main 7 days after the merge: the last first-parent commit before that time
    boundary = None
    for line in (git('log', '--first-parent', '--format=%H %ct', 'HEAD') or '').splitlines():
        h, _, t = line.partition(' ')
        if t.isdigit() and int(t) <= cutoff:
            boundary = h
            break
    if boundary is None:
        return 'unknown', 'no main commit at the 7-day mark'
    rev = git('log', '--format=%H %ct', '-F', f'--grep=This reverts commit {full}', 'HEAD')
    if rev is None:
        return 'unknown', 'git log failed'
    reverted = any(t.isdigit() and int(t) <= cutoff for _, _, t in (ln.partition(' ') for ln in rev.splitlines()))   # a later revert does not count
    parent = (git('rev-parse', '--verify', '--quiet', f'{full}^1') or '').strip()
    added, kept = 0, 0
    if parent:
        mine = set((git('rev-list', f'{parent}..{full}') or '').split())
        for line in (git('diff', '--numstat', parent, full) or '').splitlines():
            a, _, rest = line.partition('\t')
            path = rest.partition('\t')[2]
            if not a.isdigit() or int(a) == 0 or not path or '=>' in path:
                continue                                        # binary or renamed: skip
            added += int(a)
            blame = git('blame', '--line-porcelain', boundary, '--', path)
            if blame:
                kept += min(int(a), sum(1 for ln in blame.splitlines()
                                        if (m := BLAME_RE.match(ln)) and m.group(1) in mine))
    ratio = round(1 - kept / added, 3) if added else None
    survived = (not reverted) and (ratio is None or ratio <= max_rewritten)
    return 'ok', {'reverted': reverted, 'rewritten_ratio': ratio, 'survived_7d': survived, 'lines_added': added,
                  'lines_kept': kept, 'merged_ts': merged, 'measured_at': boundary[:12]}


def _write_json(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.survival-')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def backfill(now=None, state_dir=None, git=None, dry=False, cfg=None):
    """Fill in the block for closed cards that have none: {'filled': [ids], 'skipped': {id: reason}, 'young': count}."""
    now = now or time.time()
    git = git or _git_default(MAIN)
    maxr = (cfg or _cfg())['max_rewritten']
    sd = _state_dir(state_dir)
    ddir = os.path.join(sd, 'quest-runs', 'done')
    out = {'filled': [], 'skipped': {}, 'young': 0}
    try:
        names = sorted(n for n in os.listdir(ddir) if n.endswith('.json'))
    except OSError:
        return out
    for n in names:
        path = os.path.join(ddir, n)
        try:
            with open(path, encoding='utf-8') as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict) or st.get('survival') or not st.get('merge_sha'):
            continue
        qid = st.get('id') or n[:-5]
        kind, res = analyze(st['merge_sha'], now, git, maxr)
        if kind == 'young':
            out['young'] += 1
        elif kind == 'unknown':
            out['skipped'][qid] = res
        else:
            res['checked_at'] = datetime.fromtimestamp(now, TZ).isoformat(timespec='seconds')
            if not dry:
                st['survival'] = res
                _write_json(path, st)
                with open(os.path.join(sd, 'quest-events.jsonl'), 'a', encoding='utf-8') as f:
                    f.write(json.dumps({'ts': res['checked_at'], 'id': qid, 'field': 'survival', 'by': 'scheduler',
                                        'survival': res}, ensure_ascii=False) + '\n')
            out['filled'].append(qid)
    return out


STAMP = 'quest-survival-last'


def run_daily(now=None, state_dir=None):
    """backfill at most once a day; called from the quest-events timer, so it needs no unit. An error gives None."""
    now = now or time.time()
    try:
        path = os.path.join(_state_dir(state_dir), STAMP)
        try:
            if now - os.path.getmtime(path) < 20 * 3600:
                return None
        except OSError:
            pass
        res = backfill(now, state_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(str(int(now)))
        os.utime(path, (now, now))
        return res
    except Exception:
        return None


def main(argv):
    if argv[:1] == ['run']:
        print(json.dumps(backfill(dry='--dry' in argv), ensure_ascii=False))
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

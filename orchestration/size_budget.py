#!/usr/bin/env python3
"""Limit for the length of source files, set by size_budget {max_lines, ceilings_file} of a project; without it there is no limit.
No tracked source file (py/html/js/css/sh, except build_outputs) may have more than max_lines. Longer ones are listed in the ceilings file with
the lines they had, and a ceiling only goes down. To raise one, edit it by hand and give a one-line reason.
  size_budget.py check   [--project core]   list each file over its limit; exit code not 0
  size_budget.py ratchet [--project core]   lower the ceilings of files that got shorter"""
import json, os, re, sys, tempfile

import wt_git

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EXTS = ('.py', '.html', '.js', '.css', '.sh')
HINT = 'put new code in a module'
INFLIGHT = re.compile(r'^in-flight cards (.+)$')
OPEN = {'todo', 'queued', 'running', 'doing', 'in_progress', 'review'}   # paused and done cards need no room


def budget(cfg):
    """The limit in the project settings; None = off."""
    b = (cfg or {}).get('size_budget')
    return b if isinstance(b, dict) and b.get('max_lines') else None


def tracked(root, cfg):
    out = wt_git.run(root, 'ls-files', '-z', check=True).stdout
    skip = set((cfg or {}).get('build_outputs') or [])
    return sorted(f for f in out.split('\0') if f.endswith(EXTS) and f not in skip and os.path.isfile(os.path.join(root, f)))


def lines(path):
    with open(path, 'rb') as f:
        return sum(1 for _ in f)


def _cpath(root, b):
    return os.path.join(root, b.get('ceilings_file') or 'size-budget-ceilings.json')


def load_ceilings(root, b):
    p = _cpath(root, b)
    if not os.path.exists(p):
        return {}
    with open(p) as f:
        data = json.load(f)
    return {k: v for k, v in data.items() if not k.startswith('_')}


def _save(root, b, ceilings):
    p = _cpath(root, b)
    data = {}
    if os.path.exists(p):
        with open(p) as f:
            data = {k: v for k, v in json.load(f).items() if k.startswith('_')}
    data.update(dict(sorted(ceilings.items())))
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix='.size-budget.')   # temporary file, then rename: nobody reads half a file
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write('\n')
        os.replace(tmp, p)
    except BaseException:
        os.unlink(tmp)
        raise


def check(root, cfg):
    """Files over their limit [(file, lines, limit, note)]; [] when it is off."""
    b = budget(cfg)
    if not b:
        return []
    ceilings, bad = load_ceilings(root, b), []
    for path, c in ceilings.items():
        reason = str(c.get('reason') or '').strip()
        if not reason or '\n' in reason:
            bad.append((path, c.get('lines'), c.get('lines'), 'ceiling needs a one-line reason'))
    for f in tracked(root, cfg):
        n = lines(os.path.join(root, f))
        limit = ceilings[f]['lines'] if f in ceilings else b['max_lines']
        if n > limit:
            bad.append((f, n, limit, HINT))
    return bad


def near(root, cfg, scope, margin=150):
    """Files in scope (files, folders, patterns) within margin lines of their limit: [(file, lines left)]; [] when it is off."""
    b = budget(cfg)
    if not b:
        return []
    import fnmatch
    ceilings, out = load_ceilings(root, b), []
    for f in tracked(root, cfg):
        if any(fnmatch.fnmatch(f, g) or f.startswith(g.rstrip('/') + '/') for g in scope):
            left = (ceilings[f]['lines'] if f in ceilings else b['max_lines']) - lines(os.path.join(root, f))
            if left < margin:
                out.append((f, max(left, 0)))
    return out


def over(root, cfg, changed):
    """Only those of check() that this card changed: a long file elsewhere is not its fault (the branch may be behind main)."""
    return [v for v in check(root, cfg) if v[0] in set(changed)]


def _open_cards(root, ids):
    """Which of these cards still run or wait (not paused or done). Work list not readable: none."""
    try:
        with open(os.path.join(root, 'backlog', 'tasks.json')) as f:
            tasks = json.load(f).get('tasks') or []
    except (OSError, ValueError):
        return []
    status = {t.get('id'): t.get('status') for t in tasks}
    return [i for i in ids if status.get(i) in OPEN]


def ratchet(root, cfg):
    """Lower the ceilings to the present lengths (running cards keep their extra room), drop those below max_lines: [(file, old, new)]."""
    b = budget(cfg)
    if not b:
        return []
    ceilings, changed = load_ceilings(root, b), []
    for path, c in list(ceilings.items()):
        full = os.path.join(root, path)
        n = lines(full) if os.path.isfile(full) else 0
        m = INFLIGHT.match(str(c.get('reason') or ''))
        if m and _open_cards(root, re.findall(r'[0-9a-f]{8,}', m.group(1))):
            continue
        if n <= b['max_lines']:
            changed.append((path, c['lines'], None))
            del ceilings[path]
        elif n < c['lines'] or m:
            n = min(n, c['lines'])                   # never up
            changed.append((path, c['lines'], n))
            ceilings[path] = {'lines': n, 'reason': 'ratchet: lowered to the current size'}
    if changed:
        _save(root, b, ceilings)
    return changed


def _project(name):
    sys.path.insert(0, HERE)
    import projects
    with open(os.path.join(HERE, 'projects.json')) as f:
        engine = json.load(f).get(name) or {}
    try:
        cfg = projects.get(name)
    except (ValueError, OSError):
        cfg = dict(engine)
    if not budget(cfg) and budget(engine):      # a new limit in the engine's defaults counts, even if the copy lacks it
        cfg = dict(cfg, size_budget=budget(engine))
    root = ROOT if not engine.get('repo') and name == 'core' else cfg.get('repo') or ROOT
    return root, cfg


def main(argv):
    if not argv or argv[0] not in ('check', 'ratchet'):
        print(__doc__)
        return 2
    name = argv[argv.index('--project') + 1] if '--project' in argv else 'core'
    root, cfg = _project(name)
    if not budget(cfg):
        print(f'size budget is off for project {name!r}')
        return 0
    if argv[0] == 'ratchet':
        for path, old, new in ratchet(root, cfg):
            print(f'{path}: ceiling {old} -> {new if new is not None else "removed (under max_lines)"}')
        return 0
    bad = check(root, cfg)
    for path, n, limit, why in bad:
        print(f'{path}: {n} lines, limit {limit} — {why}')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

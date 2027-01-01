#!/usr/bin/env python3
"""Import graph: which test files reach each module (standard library ast only; nothing is imported or run).

  test_select.py map <file>    test files that <file> reaches, one per line ('unknown' / 'none')
  test_select.py map --json    the whole map {module: [test files]}
  test_select.py select [--base <ref>] [--stdin]
                               JSON {selected: [test files] | "ALL", total, reason} for the branch's changed files
                               (git diff against the merge base; --stdin reads paths or name-status lines)
  test_select.py replay [--days 30]
                               failures on main after recent merges: would the card's branch have selected them?
                               writes design/proposals/scheduler-slots/test-selection-replay.md; exit 1 on misses
  test_select.py run <run.sh> [args...]
                               tests/run.sh calls this: a builder's work copy runs the capped inner loop without the
                               slot (test_loops.py); elsewhere queue for the CPU test slot, then exec it
  test_select.py selected      selected files here (ALL -> changed test files plus the quick test)
  test_select.py status        JSON {limit, used, runs: {work copy: running test processes}}

quest_runner uses branch() for core branch test runs; see docs/test-selection.md for the rules.
"""
import ast
import contextlib
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

import wt_git       # noqa: E402  git in a work copy: checked first
import test_loops   # noqa: E402  inner/outer test loops and the slot queue (it imports this module back)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN = ('orchestration/', 'hub-web/', 'skills/', 'tests/')
TEST_DIRS = ('tests', 'orchestration/tests')
DEFAULT_ROOTS = ('orchestration', 'hub-web', 'tests', 'orchestration/tests')
# the runner itself: changing it runs everything
RUN_ALL = ('tests/run.sh',)
# tests that read every public program file (no import shows it): they come along with any changed program or page table
WHOLE_TREE = ('tests/test_english_install.py',)
WHOLE_TREE_FOR = ('.py', '/strings.json', '/strings.en.json')
# data and page files tests read without importing: select the files that mention them (and what reaches those)
BY_REFERENCE = ('orchestration/*.json', 'orchestration/*.jsonschema', 'orchestration/schemas/*', 'hub-web/*.html',
                'hub-web/*.js', 'hub-web/quality/*')
REF_EXT = ('.py', '.html', '.js', '.json', '.jsonschema', '.sh')
TOP_DIRS = ('', 'orchestration', 'hub-web', 'tests', 'orchestration/tests')
# docs, design and other files no test reads: ignored (not "unknown")
NON_CODE_DIRS = ('docs/', 'design/')
NON_CODE_EXT = ('.md', '.txt', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.pdf')


def tracked_files(root):
    """git-tracked .py files under the scanned folders; walks the folder when git is unavailable."""
    try:
        out = wt_git.run(root, 'ls-files', '--', *SCAN, timeout=30, check=True).stdout.split('\n')
    except (OSError, subprocess.SubprocessError):
        out = []
        for top in SCAN:
            for d, _, names in os.walk(os.path.join(root, top)):
                out += [os.path.relpath(os.path.join(d, n), root) for n in names]
    return sorted(f for f in out if f.endswith('.py') and f.startswith(SCAN))


def is_test(rel):
    d, name = os.path.split(rel)
    return d in TEST_DIRS and name.startswith('test_')


def _strings(node):
    """String constants inside an expression, in order (f-string literal parts included)."""
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _path_tails(expr):
    """The literal path text of each item of a sys.path expression, e.g. f'{CORE}/skills/dispatch' or join(here, '..', 'x')."""
    items = expr.elts if isinstance(expr, (ast.List, ast.Tuple)) else [expr]
    return ['/'.join(s.strip('/') for s in _strings(item) if s.strip('/')) for item in items]


def _path_dirs(tails, rel, root):
    """Repo folders those paths point at."""
    found = []
    for tail in tails:
        if not tail:
            continue
        here = os.path.dirname(rel)
        for cand in (os.path.normpath(tail), os.path.normpath(os.path.join(here, tail))):
            if not cand.startswith('..') and os.path.isdir(os.path.join(root, cand)):
                found.append(cand)
                break
        else:   # absolute paths: keep the longest repo-relative suffix that exists
            parts = tail.split('/')
            for i in range(len(parts)):
                cand = '/'.join(parts[i:])
                if cand and os.path.isdir(os.path.join(root, cand)):
                    found.append(cand)
                    break
    return found


_SCANS = {}     # sha1 of a source -> what scan() found; the import map and the string search read the same files


def scan(source):
    """(imports, sys.path items as text, string constants) of one Python source, parsed once per process and content."""
    key = hashlib.sha1(source.encode('utf-8', 'surrogatepass')).digest()
    if key not in _SCANS:
        imports, tails, strings = [], [], []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Constant):
                if isinstance(node.value, str):
                    strings.append(node.value)
            elif isinstance(node, ast.Import):
                imports += [(0, a.name, ()) for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                imports.append((node.level, node.module or '', tuple(a.name for a in node.names)))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                f, args = node.func, node.args
                target = ast.unparse(f.value)
                if target == 'sys.path' and f.attr in ('insert', 'append') and args:
                    tails += _path_tails(args[-1])
                elif ast.unparse(f) == 'importlib.import_module' and args and isinstance(args[0], ast.Constant):
                    imports.append((0, str(args[0].value), ()))
            elif isinstance(node, ast.Assign) and any(ast.unparse(t).startswith('sys.path[') for t in node.targets):
                tails += _path_tails(node.value)
        _SCANS[key] = imports, tails, strings
    return _SCANS[key]


def parse(rel, root):
    """(imports, sys.path folders) for one file; raises SyntaxError/ValueError/OSError if unreadable."""
    with open(os.path.join(root, rel), encoding='utf-8') as fh:
        imports, tails, _ = scan(fh.read())
    return imports, _path_dirs(tails, rel, root)


def _find(base, dotted, known):
    path = os.path.normpath(os.path.join(base, *dotted.split('.'))) if dotted else os.path.normpath(base)
    for cand in (path + '.py', os.path.join(path, '__init__.py')):
        if cand in known:
            return cand
    return None


def _resolve(base, mod, names, known):
    """Files that `from <mod> import <names>` (or `import <mod>`) runs when looked up in base.

    Importing a.b.c also runs a/__init__.py and a/b/__init__.py, so those parent packages count too.
    Empty list when base does not hold the module.
    """
    hit = _find(base, mod, known)
    subs = [_find(base, f'{mod}.{n}' if mod else n, known) for n in names]
    if not hit and not any(subs):
        return []
    parts = mod.split('.') if mod else []
    inits = [_find(base, '.'.join(parts[:i]), known) for i in range(1, len(parts))]
    return [x for x in [*inits, hit, *subs] if x]


def _edges(root, files):
    """(parsed files, {file: files it imports directly}, files that could not be parsed)."""
    known, parsed, broken = set(files), {}, set()
    for rel in files:
        try:
            parsed[rel] = parse(rel, root)
        except (SyntaxError, ValueError, OSError, UnicodeDecodeError):
            broken.add(rel)
    shared = list(DEFAULT_ROOTS) + sorted({os.path.dirname(f) for f in files if f.startswith('skills/')})
    for _, dirs in parsed.values():
        shared += [d for d in dirs if d not in shared]
    edges = {}
    for rel, (imports, dirs) in parsed.items():
        here, out = os.path.dirname(rel), set()
        for level, mod, names in imports:
            if level:
                bases = [os.path.join(here, *['..'] * (level - 1))]
            else:
                bases = [here] + dirs + shared
            for base in bases:
                hits = _resolve(base, mod, names, known)
                if hits:
                    out.update(hits)
                    break
        out.discard(rel)
        edges[rel] = out
    return parsed, edges, broken


def build(root=REPO, files=None):
    """Returns (map {module: sorted test files}, set of files that could not be parsed)."""
    parsed, edges, broken = _edges(root, tracked_files(root) if files is None else sorted(files))
    reach = {}
    for test in (f for f in parsed if is_test(f)):
        seen, todo = {test}, [test]
        while todo:
            for nxt in edges.get(todo.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        for mod in seen:
            reach.setdefault(mod, set()).add(test)
    graph = {rel: sorted(reach.get(rel, ())) for rel in parsed}
    return graph, broken


_IMPORTERS = {}


def importers(paths, root=REPO):
    """Test files that directly import a module in paths (files or directories), minus tests already in paths.
    Card admission stores them on the contract as related_tests (docs/contract-admission.md)."""
    try:
        head = wt_git.run(root, 'rev-parse', 'HEAD', timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head = ''
    if (root, head) not in _IMPORTERS or not head:
        _IMPORTERS[(root, head)] = _edges(root, tracked_files(root))[1]
    edges = _IMPORTERS[(root, head)]
    hit = lambda f: any(f == p.rstrip('/') or f.startswith(p.rstrip('/') + '/') for p in paths)  # noqa: E731
    return sorted(t for t, deps in edges.items() if is_test(t) and not hit(t) and any(hit(d) for d in deps))


def _nonpy(paths):
    out = []
    for p in paths or []:
        if isinstance(p, str) and (base := os.path.basename(p.rstrip('/'))) and '.' in base and not base.endswith('.py'):
            out.append(p.rstrip('/'))
    return out


def _names_file(text, path):
    base = os.path.basename(path)
    return path in text or re.search(r'(?<![\w.-])' + re.escape(base) + r'(?![\w.-])', text) is not None


_NAMED = {}


def tests_naming(paths, root=REPO):
    """Test files whose text names a non-Python file listed in paths (the path, or the file name as a whole word)."""
    targets = _nonpy(paths)
    if not targets:
        return []
    try:
        head = wt_git.run(root, 'rev-parse', 'HEAD', timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head = ''
    key = (root, head)
    if key not in _NAMED or not head:
        texts = {}
        for rel in tracked_files(root):
            if not is_test(rel):
                continue
            try:
                with open(os.path.join(root, rel), encoding='utf-8') as fh:
                    texts[rel] = fh.read()
            except (OSError, UnicodeDecodeError):
                continue
        if head:
            _NAMED[key] = texts
    else:
        texts = _NAMED[key]
    hit = lambda f: any(f == p.rstrip('/') or f.startswith(p.rstrip('/') + '/') for p in paths)  # noqa: E731
    return sorted(rel for rel, text in texts.items() if not hit(rel) and any(_names_file(text, p) for p in targets))


def _import_paths(paths):
    out = []
    for p in paths or []:
        if not isinstance(p, str) or not p:
            continue
        base = os.path.basename(p.rstrip('/'))
        if base.endswith('.py') or '.' not in base:
            out.append(p)
    return out


def related(paths, root=REPO):
    """Tests that import a module in paths, plus tests that name a non-Python file listed there."""
    code = _import_paths(paths)
    found = set(importers(code, root)) if code else set()
    found.update(tests_naming(paths, root))
    return sorted(found)


def lookup(graph, path, root=REPO):
    """Test files a file reaches, or None when the file is unknown (not scanned, or failed to parse)."""
    rel = os.path.relpath(os.path.abspath(path), root) if os.path.isabs(path) else os.path.normpath(path)
    return graph.get(rel)


def _all(total, reason):
    return {'selected': 'ALL', 'total': total, 'share': 1.0, 'reason': reason}


_TEXTS = {}


def _texts(root):
    """{file: strings to search} for tracked text files under SCAN: string constants (f-string parts included) for
    .py, the whole text for the rest; None for .py files that do not parse."""
    if root not in _TEXTS:
        out = _git(root, 'ls-files', '--', *SCAN)
        files = out.split('\n') if out is not None else [os.path.relpath(os.path.join(d, n), root) for top in SCAN
                                                          for d, _, ns in os.walk(os.path.join(root, top)) for n in ns]
        texts = {}
        for rel in (f for f in files if f.endswith(REF_EXT) and f.startswith(SCAN)):
            try:
                with open(os.path.join(root, rel), encoding='utf-8') as fh:
                    text = fh.read()
                texts[rel] = scan(text)[2] if rel.endswith('.py') else [text]
            except (SyntaxError, ValueError, OSError, UnicodeDecodeError):
                texts[rel] = None
        _TEXTS[root] = texts
    return _TEXTS[root]


def _mentions(path, strings):
    """Does any string name <path>: its file name, its stem alone ('scheduler'), a name prefix ending in '.' or '-'
    (f'model-matrix.{layer}.json'), or, below a top folder, its folder as a path part ('schemas')."""
    base = os.path.basename(path)
    stem, folder = base.split('.')[0], os.path.dirname(path)
    sub = os.path.basename(folder) if folder not in TOP_DIRS else None
    for s in strings:
        if base in s or s == stem or (len(s) >= 4 and s[-1] in '.-' and base.startswith(s)) \
                or (sub and sub in s.split('/')):
            return True
    return False


def referrers(path, graph, root=REPO):
    """Test files for a data/page file: tests reaching every .py file that mentions it, following html/js/json files
    that mention it in turn (json files that name it are skipped). None (unknown) when nothing mentions it or a mentioning .py file is not in the map."""
    texts, todo, seen, tests = _texts(root), [path], {path}, set()
    while todo:
        cur = todo.pop()
        frozen = f'tests/fixtures/{os.path.basename(cur)}' in texts or \
            os.path.isfile(os.path.join(root, 'tests', 'fixtures', os.path.basename(cur)))
        for rel, strings in texts.items():
            if rel in seen or not (strings is None or _mentions(cur, strings)):
                continue
            if frozen and rel.startswith(tuple(d + '/' for d in TEST_DIRS)) and not is_test(rel):
                continue   # a test helper naming it means the frozen copy in tests/fixtures/, not this file
            seen.add(rel)
            if rel.endswith('.py'):
                if graph.get(rel) is None:
                    return None
                tests.update(graph[rel])
            elif rel.endswith(('.json', '.jsonschema')):
                continue   # a data file naming another one (file lists, owners) does not read it
            elif any(fnmatch.fnmatch(rel, pat) for pat in BY_REFERENCE):
                todo.append(rel)   # a page or script that loads it: follow who mentions that one
            elif rel not in RUN_ALL:
                return None   # a shell script or other file that is not mapped
    return tests if len(seen) > 1 else None


def loaders(path, graph, root=REPO):
    """Test files reaching a .py file that names <path>'s file name in a string: modules loaded by path
    (importlib spec_from_file_location, runpy) or run as a script (subprocess), which imports do not show."""
    base, tests = os.path.basename(path), set()
    for rel, strings in _texts(root).items():
        if rel != path and rel.endswith('.py') and strings and any(base in s for s in strings):
            tests.update(graph.get(rel) or ())
    return tests


def select(changes, graph, root=REPO):
    """changes: [(status letter, path)]. Returns {selected: sorted test files | 'ALL', total, share, reason}."""
    total = sum(1 for f in graph if is_test(f))
    picked, by_ref = set(), False
    for status, path in changes:
        path = os.path.normpath(path)
        if status in ('D', 'R'):
            return _all(total, f'deleted or renamed: {path}')
        if path.startswith(NON_CODE_DIRS) or path.endswith(NON_CODE_EXT):
            continue
        if path in RUN_ALL:
            return _all(total, f'shared file: {path}')
        if path.startswith(tuple(d + '/' for d in TEST_DIRS)) and not is_test(path) and graph.get(path) is None:
            return _all(total, f'shared test helper: {path}')
        tests = graph.get(path)
        if tests is not None and path.endswith('.py'):
            tests = set(tests) | loaders(path, graph, root)
        if tests is None and not path.endswith('.py') and any(fnmatch.fnmatch(path, pat) for pat in BY_REFERENCE):
            tests = referrers(path, graph, root)
            if tests is None:
                return _all(total, f'shared file: {path} (nothing mapped mentions it)')
            by_ref = True
        if tests is None:
            return _all(total, f'unknown to the map: {path}')
        picked.update(tests)
        if is_test(path):
            picked.add(path)   # a changed test always runs
        if path.endswith(WHOLE_TREE_FOR) and not path.startswith('tests/'):      # orchestration/tests is public too
            picked.update(t for t in WHOLE_TREE if t in graph)
    reason = ('map + references' if by_ref else 'map') if picked else \
        'no code changed (docs, design or other non-code files only)'
    return {'selected': sorted(picked), 'total': total, 'share': round(len(picked) / total, 3) if total else 0.0,
            'reason': reason if changes else 'no changed files'}


def parse_changes(lines):
    """'path' or git name-status lines ('M\tpath', 'R100\told\tnew') -> [(status letter, path)]."""
    out = []
    for line in lines:
        parts = line.rstrip('\n').split('\t')
        if not parts[0].strip():
            continue
        if len(parts) == 1:
            out.append(('M', parts[0].strip()))
        else:
            out += [(parts[0][:1], p) for p in parts[1:]]
    return out


def branch_changes(base, root=REPO):
    """Changed files since the merge base with <base>, or None when git fails."""
    try:
        out = wt_git.run(root, 'diff', '--name-status', '-M', f'{base}...HEAD', timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_changes(out.splitlines())


def branch(base, root=REPO):
    """select for the branch checked out at <root>, against the merge base with <base> (used by quest_runner)."""
    graph, _ = build(root)
    changes = branch_changes(base, root) if base else None
    if changes is None:
        return _all(sum(1 for f in graph if is_test(f)), f'cannot diff against {base!r}')
    return select(changes, graph, root)


REVERT_RE = re.compile(r'This reverts commit ([0-9a-f]{40})')
TID_SEP = re.compile(r'[\s,;:]+')


def _git(root, *args):
    try:
        return wt_git.run(root, *args, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _failed(text):
    """unittest FAIL/ERROR lines -> test ids (both 'name (mod.Class)' and 'name (mod.Class.name)' forms)."""
    return [w if w.endswith('.' + n) else f'{w}.{n}' for n, w in re.findall(r'(?:^|\s)(?:FAIL|ERROR): (\S+) \(([^)\s]*)\)', text, re.M)]


def _main_failures(st, logs=()):
    """(tests blamed on this merge, tests that failed on main but were not blamed, reverted?) from a card record; when a
    reverted card's park note has no test names, the failing tests come from its main-branch verify logs (<logs> texts)."""
    blamed, other, reverted = [], [], False
    for h in st.get('history') or []:
        ev, det = h.get('event') or '', h.get('detail') or ''
        if ev in ('verify-rerun', 'verify-baseline', 'verify-not-blamed'):
            other += [t for t in TID_SEP.split(det.split(': ', 1)[-1] if ev == 'verify-not-blamed' else det) if '.' in t]
        if ev == 'park' and 'reverted ' in det:
            reverted = True
            if 'pass without this merge: ' in det:
                blamed += [t for t in TID_SEP.split(det.split('pass without this merge: ', 1)[1].split(';')[0]) if '.' in t]
            blamed += _failed(det)
    if reverted and not blamed:
        blamed = [t for text in logs for t in _failed(text)]
    blamed = list(dict.fromkeys(blamed))
    return blamed, [t for t in dict.fromkeys(other) if t not in blamed], reverted


def _verify_logs(state_dir, card):
    """Texts of quest-runs/logs/<card>.verify.*.log (the tests run on main after the merge); unreadable ones skipped."""
    out = []
    for p in sorted(glob.glob(os.path.join(state_dir, 'quest-runs', 'logs', f'{glob.escape(card)}.verify.*.log'))):
        try:
            with open(p, encoding='utf-8', errors='replace') as f:
                out.append(f.read())
        except OSError:
            pass
    return out


def _cards(days, state_dir, root, now):
    """[(card, merge sha, record or None)] merged in the last <days>: quest-runs/{done,parked} records; when that folder
    cannot be read, main's first-parent merge commits (no test names then)."""
    since, runs, out = now - days * 86400, os.path.join(state_dir, 'quest-runs'), []
    if any(os.path.isdir(os.path.join(runs, d)) for d in ('done', 'parked')):
        for sub in ('done', 'parked'):
            for p in sorted(glob.glob(os.path.join(runs, sub, '*.json'))):
                try:
                    with open(p, encoding='utf-8') as f:
                        st = json.load(f)
                except (OSError, ValueError):
                    continue
                ts = [h.get('ts', 0) for h in st.get('history') or [] if h.get('event') == 'merged']
                if isinstance(st, dict) and st.get('merge_sha') and ts and ts[0] >= since:
                    out.append((st.get('id') or os.path.basename(p)[:-5], st['merge_sha'], st))
        return out, 'quest-runs records + verify logs'
    log = _git(root, 'log', 'main', '--first-parent', '--merges', f'--since={int(since)}', '--format=%H %s') or ''
    for line in log.splitlines():
        sha, subj = line.split(' ', 1)
        m = re.search(r'avalon/wt-([0-9a-f]+)', subj)
        out.append((m.group(1) if m else sha[:7], sha, None))
    return out, 'git history only (quest-runs records not readable here: every card is counted as not checked)'


def replay(days=30, state_dir=None, root=REPO, now=None):
    """Would each failure on main after a merge have been selected on that card's branch? Returns a summary dict."""
    import time
    import paths
    state_dir = state_dir or paths.STATE
    cards, source = _cards(days, state_dir, root, now or time.time())
    graph, _ = build(root)
    by_mod = {os.path.basename(f)[:-3]: f for f in graph if is_test(f)}
    reverted = set(REVERT_RE.findall(_git(root, 'log', 'main', '--format=%B', '--grep=This reverts commit') or ''))
    shares, misses, unchecked, not_blamed, why_all = [], [], [], 0, {}
    for card, sha, st in cards:
        diff = _git(root, 'diff', '--name-status', '-M', f'{sha}^1', sha)
        if diff is None:
            unchecked.append((card, 'merge commit not in this repository'))
            continue
        sel = select(parse_changes(diff.splitlines()), graph)
        picked = sel['selected']
        shares.append(1.0 if picked == 'ALL' else len(picked) / max(sel['total'], 1))
        if picked == 'ALL':
            k = sel['reason'].split(':')[0]
            why_all[k] = why_all.get(k, 0) + 1
        logs = _verify_logs(state_dir, card) if st else []
        blamed, other, was_reverted = _main_failures(st, logs) if st else ([], [], False)
        not_blamed += len(other)
        if st is None:
            unchecked.append((card, 'card record not readable, so failures on main after the merge are unknown'))
        elif (was_reverted or sha in reverted) and not blamed:
            unchecked.append((card, 'reverted after merge; no failing test in the park note or verify logs'
                              + ('' if logs else ' (verify logs missing)')))
        for tid in blamed:
            f = by_mod.get(tid.split('.')[0])
            if picked != 'ALL' and f not in picked:
                misses.append((card, tid, f'{f or "test file not in the map"} not selected ({sel["reason"]})'))
    shares.sort()
    pct = lambda q: shares[min(len(shares) - 1, int(q * len(shares)))] if shares else 0.0
    return {'source': source, 'days': days, 'cards': len(cards), 'checked': len(shares), 'median': pct(0.5),
            'p90': pct(0.9), 'all': sum(1 for s in shares if s == 1.0), 'misses': misses, 'unchecked': unchecked,
            'not_blamed': not_blamed, 'why_all': why_all}


VERIFIED = '## Verified with card records'


def report(r, old=''):
    """Markdown report. Without card records (sandbox), a '## Verified with card records' section kept from <old>
    (a run with the records, added by whoever could read them) is carried over instead of lost."""
    lines = [f'# Test selection replay (last {r["days"]} days)', '',
             f'Generated by `python3 orchestration/test_select.py replay --days {r["days"]}`. Source: {r["source"]}. '
             'Branch changes = diff between the merge commit\'s parents, checked against today\'s import map '
             '(files removed since then count as unknown, i.e. run all).', '',
             f'- cards merged: {r["cards"]}; diffed against the map: {r["checked"]}',
             f'- selected share: median {r["median"]:.0%}, p90 {r["p90"]:.0%}; fell back to all: {r["all"]} ('
             + ', '.join(f'{k} {n}' for k, n in sorted(r['why_all'].items(), key=lambda x: -x[1])) + ')',
             f'- tests failed on main but not blamed on the merge (flaky / pre-existing, not counted): {r["not_blamed"]}',
             f'- **misses: {len(r["misses"])}**', f'- **could not be checked (not counted as passing): {len(r["unchecked"])}**', '']
    lines += ['## Misses', ''] + ([f'- {c}: `{t}` — {why}' for c, t, why in r['misses']] or ['- none'])
    groups = {}
    for c, why in r['unchecked']:
        groups.setdefault(why, []).append(c)
    lines += ['', '## Not checked', ''] + ([f'- {why}: {len(cs)} — ' + ', '.join(cs[:12]) + (' …' if len(cs) > 12 else '')
                                           for why, cs in groups.items()] or ['- none'])
    if VERIFIED in old and r['source'].startswith('git history only'):
        lines += ['', VERIFIED + old.split(VERIFIED, 1)[1].split('\n## ', 1)[0].rstrip()]
    return '\n'.join(lines) + '\n'


# ---- CPU test slot shared by the whole host (docs/test-slot.md): the scheduler's test steps, tests/run.sh started by
# anyone (a builder inside its build step, a person, the hourly checks) and the browser tests inside the suite all hold
# the same flock slot files, so at most cpu_slots full suites run at once.
ENV = 'AVALON_TEST_SLOT'        # held = the parent already holds a slot (scheduler, checks); selected = narrowed run
PID_ENV = 'AVALON_TEST_SLOT_PID'  # run.sh skips the wrapper when this equals its own pid (exec keeps the pid)
WAIT_S = int(os.environ.get('AVALON_TEST_SLOT_WAIT') or 300)
POLL_S = 5
QUICK = 'tests/test_test_select.py'   # same quick test the scheduler runs when nothing testable changed
BROWSER_RE = re.compile(r'chrom|headless|RENDER_JS|playwright|puppeteer', re.I)   # starts a browser: only with the slot
LAUNCH_RE = re.compile(r'\.launch\(|PLAYWRIGHT_BROWSERS_PATH|--headless|RENDER_JS')   # in a script a test runs
REF_RE = re.compile(r'[\w.-]+(?:/[\w.-]+)+')     # paths a script names (hub-web/quality/record_demo.js)
RUN_RE = re.compile(r'\.?.+-[0-9]+-[0-9]+\.json', re.S)     # runs/<work copy>-<pid>-<ns>.json, with a dot in front until it is locked


def slot_dir():
    d = os.path.expanduser('~/.cache/avalon-cpu-slots')     # not under STATE: bound writable into the builder sandbox
    with contextlib.suppress(OSError), test_loops.opened(os.path.join(d, 'runs')):
        pass                    # read-only: existing slot files can still be locked read-only
    return d


def prepare(n):
    """Make the slot folder and its n lock files on the host, so the builder sandbox (bound writable only when the
    folder exists) can lock and record from its first run."""
    for i in range(n):
        fd = _open(i)
        fd is None or os.close(fd)


def limit(cfg=None, cores=None):
    """Slot count: scheduler.json cpu_slots; "auto" (default) = max(1, cores - 1)."""
    if cfg is None:
        try:
            cfg = json.load(open(os.path.join(REPO, 'orchestration', 'scheduler.json')))
        except (OSError, ValueError):
            cfg = {}
    v = (cfg or {}).get('cpu_slots', 'auto')
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else max(1, (cores or os.cpu_count() or 1) - 1)


def _open(i):
    p = _lock_path(i)
    for again in (True, False):
        for flags in (os.O_RDWR | os.O_CREAT, os.O_RDONLY):
            with contextlib.suppress(OSError):
                return test_loops.open_file(p, flags)
        if again:
            with contextlib.suppress(OSError), test_loops.opened(os.path.dirname(p)) as at:
                test_loops._clear(at, os.path.basename(p))
    return None


def _lock_path(i):
    return os.path.join(slot_dir(), f'slot-{i}.lock')


def take(n, ticket=None, who=None):
    return test_loops.take(n, ticket, who)       # nobody queued ahead (scheduler test/verify steps first) and one is free


def _lock_free(n):
    """(index, fd) of a free slot, flock held while this fd (or any process that inherited it) is open; busy -> None."""
    for i in range(n):
        fd = _open(i)
        if fd is None:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return i, fd
        except OSError:
            os.close(fd)
    return None


PURPOSE = None      # what this process takes the slot for (set by the run.sh wrapper); None -> its program name


def take_free(n, purpose=None):
    """A free slot's fd; all busy -> None. The taker's pid, its start time and purpose go to the slot's marker
    (slot-<i>.holder): a run.sh started below it counts as held (held_by_ancestor), waiters name it (slot_holders)."""
    got = _lock_free(n)
    _note_take(got is not None)
    if got is None:
        return None
    i, fd = got
    pid = os.getpid()
    row = {'pid': pid, 'start': _start(pid), 'purpose': purpose or PURPOSE or
           f'{os.path.basename(sys.argv[0] or "python")} pid {pid}', 'since': int(time.time())}
    with contextlib.suppress(OSError):          # read-only folder (sandbox): the slot works, only unnamed
        test_loops.write_file(_marker(i), json.dumps(row))
    return fd


def _marker(i):
    return os.path.join(slot_dir(), f'slot-{i}.holder')


def _start(pid):
    """Start time of pid in clock ticks since boot (/proc/<pid>/stat field 22), so a reused pid never matches."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _ppid(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return int(f.read().rsplit(')', 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def _ancestors(pid=None):
    """{(pid, start)} of every parent of this process up to init (not itself: a holder asking again still queues)."""
    out, pid = set(), _ppid(pid or os.getpid())
    while pid > 1 and len(out) < 200:
        out.add((pid, _start(pid)))
        pid = _ppid(pid)
    return out


def _locked_inodes(path='/proc/locks'):
    """Inode numbers with a granted flock right now, read from /proc/locks (never takes a lock); unreadable -> None.
    A pid namespace (the builder sandbox) only lists locks of its own processes."""
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return None
    out = set()
    for line in text.splitlines():
        parts = line.split()             # 1: FLOCK  ADVISORY  WRITE 87 00:40:18 0 EOF ('1: -> FLOCK …' = a waiter)
        if len(parts) > 5 and parts[1] == 'FLOCK' and parts[5].count(':') == 2:
            with contextlib.suppress(ValueError):
                out.add(int(parts[5].rsplit(':', 1)[1]))
    return out


def _busy(n):
    """Indices of the slots in use right now, read from /proc/locks, not by test-locking each slot: a probe holding an
    empty slot for a moment made a real taker miss its turn (run.sh start, every waiting card, the board's count each
    tick). /proc/locks unreadable -> None (unknown: never guessed as free, never probed by locking)."""
    locked, out = _locked_inodes(), []
    if locked is None:
        return None
    for i in range(n):
        if (st := test_loops.look(_lock_path(i))) and st.st_ino in locked:
            out.append(i)
    return out


LAST_TAKE_S = 120       # a take attempt older than this says nothing about the slots now


def _last_take_path():
    return os.path.join(slot_dir(), 'last-take.json')


def _note_take(ok):
    """Outcome of the latest real take attempt (got a slot / every slot refused with EAGAIN): what the board falls
    back to when /proc/locks cannot be read."""
    with contextlib.suppress(OSError):
        test_loops.write_file(_last_take_path(), json.dumps({'ok': bool(ok), 'at': time.time()}))


def _alive(m):
    return bool(m.get('pid') and m.get('start')) and _start(m['pid']) == m['start']


def _held_slots(n):
    """Markers of the slots in use right now (index -> marker; a busy slot without a readable marker -> {}).
    /proc/locks unreadable -> the markers whose taker is still alive (same pid and start time)."""
    busy, out = _busy(n), {}
    for i in range(n) if busy is None else busy:
        out[i] = m = test_loops.read_json(_marker(i)) or {}
        if type(m.get('pid')) is not int or not isinstance(m.get('start'), (str, type(None))) or \
                type(m.get('since')) is not int or not 0 <= m['since'] < 1e11:
            out[i] = {}                 # not written by take_free
        if busy is None and not _alive(out[i]):
            del out[i]
    return out


def held_by_ancestor(n=None):
    """The marker of a busy slot taken by this process or one of its ancestors, else None. Without this check, a job that holds
    the slot and starts run.sh would make run.sh wait for its own parent."""
    mine = _ancestors()
    for m in _held_slots(n or limit()).values():
        if m.get('pid') and m.get('start') and (m['pid'], m['start']) in mine:
            return m
    return None


def slot_holders(n=None, skip=()):
    """Who holds the busy slots, from their markers: 'clock_shift.py pid 12 (since 03:33)'; '' when none is named.
    skip = purpose prefixes left out (the scheduler's own cards: their run.sh already shows as 'held by wt-…')."""
    return ', '.join(f'{m["purpose"]} (since {time.strftime("%H:%M", time.localtime(m.get("since") or 0))})'
                     for _, m in sorted(_held_slots(n or limit()).items())
                     if m.get('purpose') and not str(m['purpose']).startswith(tuple(skip)))


def held_by_note(n):
    """'; slot taken by …' for a card's wait message when a non-card job holds a slot; '' otherwise."""
    who = slot_holders(n, ('card ',))
    return f'; slot taken by {who}' if who else ''


def used(n, now=None):
    """Slots in use right now (the scheduler's board, status): read, never locked, so a concurrent taker is not refused.
    /proc/locks unreadable -> never 0: 'busy' when the latest take attempt (within LAST_TAKE_S) was refused with
    EAGAIN, else 'unknown'."""
    busy = _busy(n)
    if busy is not None:
        return len(busy)
    last = test_loops.read_json(_last_take_path()) or {}
    at = last.get('at')
    recent = isinstance(at, (int, float)) and abs((time.time() if now is None else now) - at) <= LAST_TAKE_S
    return 'busy' if recent and last.get('ok') is False else 'unknown'


def record(mode, root, args):
    """One file per running test process (runs/<work copy>-<pid>-<ns>.json), flocked by the run itself: the lock
    lives as long as the run and its children (works across the builder sandbox's pid namespace). Written and locked
    under a hidden name first, then renamed: a reader never sees an unlocked record of a live run. Returns the fd."""
    row = {'wt': os.path.basename(os.path.realpath(root)), 'mode': mode, 'args': list(args)[:20], 'started': int(time.time())}
    try:
        return test_loops.write_locked(os.path.join(slot_dir(), 'runs', f'{row["wt"]}-{os.getpid()}-{time.time_ns()}.json'), json.dumps(row))
    except OSError:
        return None


def runs():
    """Records of runs still alive (their lock is held); finished ones are removed."""
    d, out = os.path.join(slot_dir(), 'runs'), []
    with contextlib.suppress(OSError), test_loops.opened(d) as at:
        for name in test_loops.listing(d, RUN_RE, at):
            try:
                fd = test_loops.open_file(name, at=at)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                r = None if name.startswith('.') else test_loops.read_json(fd)
                r and isinstance(r.get('wt'), str) and isinstance(r.get('mode'), str) and out.append(r)
            else:
                if not name.startswith('.') or time.time() - os.fstat(fd).st_mtime > 60:
                    test_loops.remove(name, RUN_RE, at)
            finally:
                os.close(fd)
    return out


def status(n=None):
    n = n or limit()
    count = {}
    for r in runs():
        count[r['wt']] = count.get(r['wt'], 0) + 1
    return {'limit': n, 'used': used(n), 'runs': count}


def selected(root):
    """Test files test_select picks for the work copy at root against main, uncommitted and new files included
    (empty -> the quick test). Selection ALL (or git failing) -> the changed test files plus the quick test: a run
    without the slot never starts the full suite (the scheduler's test step runs it). Returns (files, note)."""
    changed, sel, why = [], 'ALL', 'selection failed'
    try:
        git = lambda *a: wt_git.run(root, *a, timeout=30, check=True).stdout
        new = [f for f in git('ls-files', '--others', '--exclude-standard').splitlines() if f]
        changes = parse_changes(git('diff', '--name-status', '-M', git('merge-base', 'main', 'HEAD').strip()).splitlines()
                                + ['A\t' + f for f in new])
        changed = [p for st, p in changes if is_test(p) and os.path.isfile(os.path.join(root, p))]
        graph = build(root, tracked_files(root) + [f for f in new if f.endswith('.py')])[0]
        r = select(changes, graph)
        sel, why = r.get('selected'), r.get('reason')
    except Exception:
        pass
    if isinstance(sel, list):
        return (list(sel) or [QUICK]), None
    whole = [t for t in WHOLE_TREE if os.path.isfile(os.path.join(root, t))]     # also for files the map does not know
    return sorted(set(changed + [QUICK] + whole)), f'selection needs the full suite ({why})'


def _refs(text):
    """Repo paths a file names: slash paths in the text, plus os.path.join('skills', 'browser', 'x') style runs of
    string literals (record-demo is named that way in tests/test_record_demo.py)."""
    out = set(REF_RE.findall(text))
    for call in re.findall(r'join\(([^)]*)\)', text):
        parts = re.findall(r'[\'"]([\w.-]+)[\'"]', call)
        out.update('/'.join(parts[i:j]) for i in range(len(parts)) for j in range(i + 2, len(parts) + 1))
    return out


def is_browser(path, root=REPO, depth=2):
    """The file starts a browser itself, or names a repo script that does (two levels: a test -> a wrapper script
    -> the .js that launches Chromium). A script only counts when it launches one, not when it merely names one."""
    try:
        with open(os.path.join(root, path), encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    if (BROWSER_RE if path.startswith('tests/') else LAUNCH_RE).search(text):
        return True
    return depth > 0 and any(is_browser(r, root, depth - 1) for r in sorted(_refs(text)) if r != path and _program(root, r))


def _program(root, r):
    """A script a test runs as a program (.js / .sh, or an executable without an extension), not a module it reads."""
    p = os.path.join(root, r)
    return os.path.isfile(p) and (r.endswith(('.js', '.sh')) or ('.' not in os.path.basename(r) and os.access(p, os.X_OK)))


def can_narrow(root):
    """Only a builder's work copy (a linked git worktree) may fall back to the selected tests. The main checkout
    (deploy.sh, the hourly checks, a person) waits for the slot instead: its tests/run.sh means the full suite."""
    try:
        git = lambda a: os.path.realpath(os.path.join(root, wt_git.run(root, 'rev-parse', a, timeout=10, check=True).stdout.strip()))
        return git('--git-dir') != git('--git-common-dir')
    except wt_git.Refused:               # only a work copy is ever refused, never the main checkout
        return True
    except (OSError, subprocess.SubprocessError):
        return False


_BROWSER_CALL_RE = re.compile(r'browser_popen|browser_output|start_browser|prestart|Popen', re.I)


def _split_browser(path, root=REPO):
    """Safe-to-import browser test file -> (non-browser TestCase names, browser TestCase names); else ([], [])."""
    try:
        text = open(os.path.join(root, path), encoding='utf-8', errors='replace').read()
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return [], []
    seg = lambda n: ast.get_source_segment(text, n) or ''
    names = lambda n: {x.id for x in ast.walk(n) if isinstance(x, ast.Name)}
    def imp_b(node):
        mods = ([a.name.split('.')[0] for n in ast.walk(node) if isinstance(n, ast.Import) for a in n.names]
                + [n.module.split('.')[0] for n in ast.walk(node) if isinstance(n, ast.ImportFrom) and n.module])
        return any(is_test(f'{d}/{m}.py') and os.path.isfile(os.path.join(root, f'{d}/{m}.py')) and is_browser(f'{d}/{m}.py', root)
                   for m in mods for d in TEST_DIRS)
    bseg = lambda s: bool(BROWSER_RE.search(s) or LAUNCH_RE.search(s) or _BROWSER_CALL_RE.search(s)
                          or any(is_browser(r, root, 1) for r in _refs(s) if _program(root, r)))
    defs, bnames = {}, set()
    for n in tree.body:
        if isinstance(n, (ast.Import, ast.ImportFrom)) and imp_b(n):
            return [], []
        tgts = ([n.name] if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else
                [t.id for t in n.targets if isinstance(t, ast.Name)] if isinstance(n, ast.Assign) else
                [n.target.id] if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) else [])
        for k in tgts:
            defs[k] = n
            if bseg(seg(n)) or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and imp_b(n)):
                bnames.add(k)
    while add := {k for k, n in defs.items() if k not in bnames and (names(n) & bnames)}:
        bnames |= add
    if 'setUpModule' in bnames or any(
            not isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Import, ast.ImportFrom))
            and not (isinstance(n, ast.If) and '__main__' in seg(n.test))
            and any(isinstance(x, ast.Call) for x in ast.walk(n)) and (bseg(seg(n)) or (names(n) & bnames))
            for n in tree.body):
        return [], []
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    tc = {k for k, c in classes.items() if any(ast.unparse(b).endswith('TestCase') for b in c.bases)}
    while add := {k for k, c in classes.items() if k not in tc and any(isinstance(b, ast.Name) and b.id in tc for b in c.bases)}:
        tc |= add
    is_b = lambda k, s=(): k not in s and k in classes and (
        'browser' in k.lower() or bseg(seg(classes[k])) or bool(names(classes[k]) & bnames) or imp_b(classes[k])
        or any(isinstance(b, ast.Name) and is_b(b.id, (*s, k)) for b in classes[k].bases))
    has_t = lambda k, s=(): k not in s and k in classes and (
        any(isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith('test_') for m in classes[k].body)
        or any(isinstance(b, ast.Name) and has_t(b.id, (*s, k)) for b in classes[k].bases))
    tcs = [n.name for n in tree.body if isinstance(n, ast.ClassDef) and n.name in tc and has_t(n.name)]
    safe, browser = [k for k in tcs if not is_b(k)], [k for k in tcs if is_b(k)]
    return (safe, browser) if safe and browser else ([], [])


def narrow(args, root, say):
    """Args for a run without the slot: the given test files (or the selected ones), flags (-v, -k) kept; never the
    full suite and never browser tests."""
    is_f = lambda a: a.endswith('.py') or '.py::' in a
    given, flags = [a for a in args if is_f(a)], [a for a in args if not is_f(a)]
    files, note = test_loops.inner(root, given)           # the quick test always comes along
    keep, skip = [], []
    for f in files:
        path, sep, wanted = f.partition('::')
        if not is_browser(path, root):
            keep.append(f)
            continue
        safe, browser = _split_browser(path, root)
        if sep:
            req = [c for c in wanted.split(',') if c]
            ok, bad = [c for c in req if c in safe], [c for c in req if c not in safe]
            ok and keep.append(f'{path}::{",".join(ok)}')
            (bad or not ok) and skip.append(f'{path}::{",".join(bad)}' if bad else f)
        elif safe:
            keep.append(f'{path}::{",".join(safe)}'); skip.append(f'{path}::{",".join(browser)}')
        else:
            skip.append(path)
    if skip:
        say('browser tests need the test slot, skipped here: ' + ' '.join(skip))
    files, cut = test_loops.cap(keep or [QUICK], root)
    if note or cut:
        remainder = ("the full suite will run in the scheduler's test step" if note or not given
                     else "the scheduler's test step runs its own selection")
        say('; '.join(filter(None, [note, cut and f'capped, {cut} file(s) left out', remainder])))
    say(f'running only {len(files)} test file(s) without the slot, not the full suite: ' + ' '.join(files))
    return flags + files


def acquire(args, root, wait_s=WAIT_S, now=time.time, sleep=time.sleep, say=None):
    """Decide how a run.sh call runs -> (mode, args, fd). mode: held (caller already has a slot), slot (got one),
    selected (slot busy past wait_s or unreachable: only test files, see narrow)."""
    say = say or (lambda m: print(m, file=sys.stderr, flush=True))
    if os.environ.get(ENV) == 'held':
        return 'held', list(args), None
    global PURPOSE
    n, t0, told, wt = limit(), now(), False, can_narrow(root)
    PURPOSE = f'tests/run.sh in {os.path.basename(os.path.realpath(root))} pid {os.getpid()}'
    if wt and os.environ.get('AVALON_TEST_LOOP') != 'outer':   # a builder's work copy: the inner loop, never queued
        return 'selected', narrow(args, root, say), None      # decided before the ancestor check (a card's slot is not its builder's)
    if (m := held_by_ancestor(n)) is not None:            # a parent took the slot but did not pass the env flag
        say(f'test slot already held by a parent ({m.get("purpose") or "pid " + str(m.get("pid"))}): running without waiting')
        return 'held', list(args), None
    if os.environ.get(ENV) == 'selected':                  # nested inside a run without the slot: stays narrow
        return 'selected', narrow(args, root, say), None
    key, place = f'run.sh-{os.path.basename(os.path.realpath(root))}-{os.getpid()}', None
    try:
        while True:
            fd, place = _claim_take(n, key, root, now())
            if fd is not None:
                return 'slot', list(args), fd
            reachable = _open(0)
            reachable is None or os.close(reachable)
            if reachable is None and not wt:        # no lock files to share (not a sandbox): nothing to wait for
                test_loops.drop()
                return 'noslot', list(args), None
            if reachable is not None and (now() - t0 < wait_s or not wt):
                if not told:
                    first = test_loops.ahead(test_loops._own)
                    say(f'test slot busy ({n}/{n} in use: {slot_holders(n) or test_loops.holders() or "scheduler"}); queue position '
                        f'{place or len(first) + 1}' + (f' behind {", ".join(first[:3])}' if first else '') + '; ' + (
                        f'waiting up to {wait_s:.0f} s, then running only the tests selected for this change' if wt else
                        'main checkout: waiting until it is free, then running the full suite'))
                    told = True
                sleep(POLL_S)
                continue
            test_loops.drop()
            return 'selected', narrow(args, root, say), None
    finally:
        with contextlib.suppress(Exception):
            import cpu_queue
            cpu_queue.drop(key)


def _claim_take(n, key, root, at):
    """take() behind the ranked claim line: a builder-rank claim (this pid) refreshed on every poll; a free slot only
    when cpu_queue.may_take allows. -> (fd, place in line or None). Any error in the claim code: plain take()."""
    place = None
    try:
        import cpu_queue
        cpu_queue.claim(None, key, 'build', None, os.getpid(), at)
        if not cpu_queue.may_take(key, None, at):
            place = cpu_queue.position(key, None, at)
            return None, place
        # first in the ranked line: take a free slot directly. Steps waiting there also leave a test_loops marker;
        # take() would wait behind that marker while the steps yield to this claim (starved main checkout = deadlock)
        fd = take_free(n)
        if fd is not None:
            test_loops.drop()
        return fd, place
    except Exception:
        pass
    return take(n, who=os.path.basename(os.path.realpath(root))), place


def _run(argv):
    sh = argv[1]
    root = os.path.dirname(os.path.dirname(os.path.abspath(sh)))
    mode, args, fd = acquire(argv[2:], root)
    env = dict(os.environ, **{ENV: 'held' if mode == 'slot' else mode, PID_ENV: str(os.getpid())})
    for x in (fd, record(mode, root, args)):     # both stay open (and locked) through exec, in run.sh and its children
        x is None or os.set_inheritable(x, True)
    os.execvpe('bash', ['bash', sh, *args], env)



def main(argv):
    if argv[:1] == ['status']:
        print(json.dumps(status(), ensure_ascii=False))
        return 0
    if argv[:1] == ['selected']:        # for builders: tests/run.sh $(test_select.py selected); never empty
        files, note = selected(os.getcwd())
        note and print(note, file=sys.stderr)
        print(' '.join(files))
        return 0
    if argv[:1] == ['run'] and len(argv) >= 2:
        return _run(argv)
    if argv[:1] == ['replay']:
        days = int(argv[argv.index('--days') + 1]) if '--days' in argv else 30
        r = replay(days)
        out = os.path.join(REPO, 'design/proposals/scheduler-slots/test-selection-replay.md')
        try:
            with open(out, encoding='utf-8') as f:
                old = f.read()
        except OSError:
            old = ''
        with open(out, 'w', encoding='utf-8') as f:
            f.write(report(r, old))
        print(f'{r["cards"]} cards, {r["checked"]} checked, misses: {len(r["misses"])}, '
              f'not checked: {len(r["unchecked"])}, median share {r["median"]:.0%}, all {r["all"]}')
        return 1 if r['misses'] else 0
    if argv[:1] == ['select']:
        args, base = argv[1:], 'main'
        if '--base' in args:
            base = args[args.index('--base') + 1] if args.index('--base') + 1 < len(args) else ''
        if '--stdin' in args:
            result = select(parse_changes(sys.stdin), build()[0])
        else:
            result = branch(base)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    if len(argv) != 2 or argv[0] != 'map':
        print(__doc__.strip(), file=sys.stderr)
        return 2
    graph, _ = build()
    if argv[1] == '--json':
        print(json.dumps(graph, ensure_ascii=False, indent=1, sort_keys=True))
        return 0
    tests = lookup(graph, argv[1])
    print('unknown' if tests is None else '\n'.join(tests) or 'none')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

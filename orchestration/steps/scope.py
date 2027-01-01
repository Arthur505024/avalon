"""Scope step, and widening the scope of a card. Runner names (also _BUILD_NUMS) are written R.<name>, because tests patch them there."""
import contextlib, fcntl, importlib, os, re, sys
import quest_runner as R

SCOPE_WIDEN_MAX = 3      # how many program files one run of a card may add by itself; max_diff stays the same
SCOPE_WIDEN_TESTS_MAX = 20   # tests/, docs/ and hub-web/avalon/test_*.py count separately; this only stops endless builds


def _pinned(p):
    name = p.rsplit('/', 1)[-1]
    return p.startswith(('tests/', 'docs/')) or (p.startswith('hub-web/avalon/') and name.startswith('test_') and name.endswith('.py'))

def _branch_unchanged(st):
    """No new commit since the build started. If git cannot be read, assume there is one: do not block."""
    since = st.get('launch_head')
    if not since:                               # first build: the diff the log needs anyway; if there is one, ask no more
        nums = R._BUILD_NUMS[(st['id'], st['wt'])] = R._rgit(st, 'diff', '--numstat', f'{(since := R._base(st))}...avalon/{st["wt"]}')
        if nums is None or nums.strip():
            return False
    return (R._rgit(st, 'rev-list', '--count', f'{since}..avalon/{st["wt"]}') or '').strip() == '0'

def _widen_card(qid, add, line, task=None):
    """Add the widened paths to allowed_paths of the card in the work list, and a line to its note. Same lock as _finish_task."""
    import nightly
    path = R.BACKLOG or nightly.BACKLOG
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = R.backlog_with(path, task)
        if t := next((t for t in d.get('tasks', []) if t.get('id') == qid), None):
            t['contract'] = {**(t.get('contract') or {}), 'allowed_paths': list(dict.fromkeys(R._scope_paths({}, t) + add))}
            t['note'] = ((t.get('note') or '') + '\n' + line).strip()
            nightly.wjson(path, d)

def token_refuses(st, task, paths):
    """Paths a card opened by an API token may not grow into: everything outside that token's allowlist for the project, read live.
    A token that is unknown, revoked, expired or unreadable has no paths. Cards that no token opened are not limited here."""
    api = task.get('api') or {}
    if not api.get('token') and (task.get('source') != 'api' or api.get('trust') == 'owner'):
        return []
    try:
        web = os.path.join(os.path.dirname(R.HERE), 'hub-web')
        web in sys.path or sys.path.append(web)
        from avalon import api_tokens
        t = R.rjson(os.path.join(R.paths.STATE, 'api-tokens.json'))['tokens'][api['token']]
        roots = [] if t['revoked'] or t['expires'] <= R.time.time() else t['projects'][st.get('project') or task.get('project') or R.projects.DEFAULT]
        return [p for p in paths if not any(api_tokens._under(p, x) for x in roots)]
    except Exception:
        return list(paths)

def _hook_folders(st):
    """The folder below the registered folder from which git starts hooks (core.hooksPath), in lower case: as written and with links followed.
    Empty: not set, or outside the repository. None: git cannot say. A merge runs there, with these hooks and outside the sandbox."""
    root = R._repo(st)
    path = R._rgit(st, 'config', '-z', '--type=path', '--default', '', '--get', 'core.hooksPath')
    if not (path := path and path.rstrip('\0')):
        return path if path is None else set()
    full, real = os.path.join(root, path), os.path.realpath(root)
    rels = {os.path.relpath(f.casefold(), r.casefold()) for r, f in ((root, full), (real, full), (real, os.path.realpath(full)))}
    # husky sets .husky/_, whose programs start those of the folder above
    return {r.removesuffix('/_') for r in rels if r.split('/')[0] != '..'}

def hook_files(st, files):
    """[(file, why)] for those of the files that git starts as hooks at a merge, or that say which programs it starts. A file or link in the
    place of a folder above the hooks counts too. Does not ask whether the contract names them. git cannot say: every file."""
    static, why = importlib.import_module('heal').HOOK_FILES
    if (folders := _hook_folders(st)) is None:
        return [(f, 'core.hooksPath of the registered folder could not be read') for f in files]
    inside = lambda f: any(d == '.' or f == d or f.startswith(d + '/') or d.startswith(f + '/') for d in folders)  # noqa: E731
    return [(f, why) for f in files if static.search(f.casefold()) or inside(f.casefold())]

def unnamed_hooks(st, task, files):
    """hook_files of those that the contract of the card does not name exactly: a pattern, or a folder that holds them, is not enough. From the
    API not even the name is."""
    named = R._scope_paths({}, task) if task.get('source') != 'api' else []
    rest = [f for f in files if f not in named]
    return hook_files(st, rest) if rest else []

def locked_files(st, task, files):
    """[(file, why)]: the locked files among these, for this card: a hook that its contract names is open, one that only git's settings name is not."""
    hook = importlib.import_module('heal').HOOK_FILES[1]
    return [(f, r) for f, r in R._locked(files) if r != hook] + unnamed_hooks(st, task, files)

def scope_answer(st, task, p):
    """'widen' when the rules may add this path to the card, else why they refuse it."""
    return ('other_region' if '..' in p.split('/')
            else 'protected' if not p or p.endswith('/') or any(ch in p for ch in '*?[')   # a folder or pattern could cover locked files
            else 'protected' if hook_files(st, [os.path.normpath(p)])      # once in the contract it would count as named there
            else 'api never allows' if task.get('source') == 'api' and R._api_never(p)     # the scope check would refuse it anyway
            else 'outside the API token\'s paths' if token_refuses(st, task, [p])
            else R.review_findings.scope_decision(p, R._scope_paths(st, task), importlib.import_module('heal').forbidden_path))

def _widen_scope(st, task, asks, why, now):
    """If every path may be added: update contract, note and log, and return the text for the next build. Otherwise return a park."""
    for a in asks:
        a['path'] = a['path'].removeprefix('./')
        d = scope_answer(st, task, a['path'])
        if d != 'widen' or task.get('source') == 'heal':
            return R.park(st, f'needs scope: {a["path"]}' + (f' ({d})' if d != 'widen' else ' (fix card)'), now, cause='guard')
    done = st.get('scope_widened') or []
    for kind, cap in ((False, SCOPE_WIDEN_MAX), (True, SCOPE_WIDEN_TESTS_MAX)):
        mine = [a['path'] for a in asks if _pinned(a['path']) == kind]
        if mine and len(mine) > (room := max(0, cap - sum(_pinned(p) == kind for p in done))):
            more = [a['path'] for a in asks if a['path'] != mine[room]]   # name all files that are asked for, not one per round
            return R.park(st, f'needs scope: {mine[room]} (widen cap {cap} reached)' + (f'; asked with it: {", ".join(more)}' if more else ''), now, cause='guard')
    add = [a['path'] for a in asks]
    lines = [f'[{R._taipei(now)}] scope widened: {a["path"]} — {a["why"]}' for a in asks]
    try:
        _widen_card(st['id'], add, '\n'.join(lines), task)
    except ValueError as e:                     # unreadable Backlog: the card has not got the paths, so ask again at the next tick
        return R._act(st, 'wait', f'scope not widened yet: {e}')
    except Exception:
        pass
    st['allowed_extra'] = list(dict.fromkeys(R._scope_paths(st, task, True) + add))
    st.setdefault('scope_widened', []).extend(add)
    st['widen_check'] = True                    # before the next build: does a running card hold these paths?
    task.setdefault('contract', {})['allowed_paths'] = list(dict.fromkeys(list((task.get('contract') or {}).get('allowed_paths') or []) + add))
    R._note(st, 'scope-widen', detail := '; '.join(lines), now)
    R._record(st, 'reject' if st['step'] == 'review' else 'ok', f'{why}; {detail}', now)
    st.setdefault('stages', []).append({'step': 'scope-widen', 'round': st.get('round'), 'actor': 'scheduler', 'started': int(now), 'ended': int(now), 'seconds': 0, 'outcome': 'ok', 'summary': detail[:600], 'log': None})
    return f'範圍已放寬,加入:{", ".join(add)}。請接著把修正做完。'

def _running_others(st):
    """What the scheduler counts as running: state files (not merged ones or motherships), cards marked running, and cards dispatch works on
    (these two: None). Returns ({id: state or None}, {id: card})."""
    import nightly, scheduler
    tasks = {t.get('id'): t for t in (R.rjson(R.BACKLOG or nightly.BACKLOG) or {}).get('tasks', []) if isinstance(t, dict)}
    runs, out = R.active(), {}
    for rid in runs:
        if rid != st['id'] and (o := R.load(rid)) and o.get('step') not in ('done', 'deploy', 'children', *scheduler.FINAL_STEPS):
            out[rid] = o
    held = [t['id'] for t in tasks.values() if t.get('status') == 'running'] + [r['id'] for r in scheduler.dispatch_running(tasks)]
    out.update({rid: None for rid in held if rid in tasks and rid != st['id'] and rid not in runs})
    return out, tasks

def _held_paths(o, task):
    """Paths a running card holds: its scope with additions, the files its branch changed, and the files its scope check saw."""
    held = R._scope_paths(o or {}, task or {})
    if o is None:
        return held
    wt = o.get('wt') or next((m.group(1) for m in R.WT_RE.finditer(R._tail(o.get('log'), R.ALL_LINES))), None)
    with contextlib.suppress(Exception):
        held += (R._changed_names(dict(o, wt=wt)) or []) if wt else []
    return held + [f for f in o.get('files') or [] if isinstance(f, str)]

def _waits_on_me(rid, me, limit=8):
    """Does rid, through a series of widen_hold, wait for me? Then the ids of that ring, else None."""
    ring, cur = [rid], rid
    for _ in range(limit):
        nxt = ((R.load(cur) or {}).get('widen_hold') or {}).get('by')
        if nxt == me:
            return ring
        if not nxt or nxt in ring:
            return None
        ring.append(cur := nxt)
    return None

def _widen_held(st, task, cfg, now=None):
    """Before the build after a widening: does another running card hold one of the new paths (rules of scheduler.overlap)?
    Yes: write "scope widened onto <path> held by <id>" once, and wait in build without blocking the tick.
    No: close that log entry and return None: build.
    Cards that wait for each other in a ring: the one with the smallest id goes first, so they never wait for ever."""
    if not st.get('widen_check'):
        return None
    import scheduler
    now, cfg = int(now or R.time.time()), cfg or {}
    proj, hit = st.get('project') or task.get('project') or R.projects.DEFAULT, None
    others, tasks = _running_others(st)
    for rid in sorted(others):
        o, t = others[rid], tasks.get(rid) or {}
        if ((o or {}).get('project') or t.get('project') or R.projects.DEFAULT) != proj:
            continue
        hits = scheduler.overlap(st.get('scope_widened') or [], _held_paths(o, t), (), cfg.get('overlap_ignore') or ())
        if hits := [h for h in hits if not scheduler.overlap([h], cfg.get('soft_overlap', scheduler.SOFT_OVERLAP))]:
            if (ring := _waits_on_me(rid, st['id'])) and st['id'] < min(ring):
                continue                         # a ring: the smallest id builds first
            hit = (hits[0], rid)
            break
    old = st.get('widen_hold') or {}
    if not hit:
        if old and (row := next((s for s in reversed(st.get('stages') or []) if s.get('step') == 'widen-wait'), None)):
            row.update(ended=now, seconds=max(0, now - int(row.get('started') or now)), outcome='ok')
            R._note(st, 'widen-free', f'{old.get("by")} left the running set; building', now)
        st.pop('widen_check', None); st.pop('widen_hold', None)
        return None
    line = f'scope widened onto {hit[0]} held by {hit[1]}'
    if old.get('line') != line:
        st['widen_hold'] = {'by': hit[1], 'path': hit[0], 'line': line, 'since': now}
        R._note(st, 'widen-hold', line, now)
        with contextlib.suppress(Exception): _widen_card(st['id'], [], f'[{R._taipei(now)}] {line}')
        st.setdefault('stages', []).append({'step': 'widen-wait', 'round': st.get('round'), 'actor': 'scheduler', 'started': now, 'ended': now,
                                            'seconds': 0, 'outcome': 'wait', 'summary': line, 'log': None})
    from rules import blocked                    # waits without a slot, as in _block; _resume_or_wait_quota brings it back
    st['resume_step'] = 'build'
    blocked.mark(st, 'scope_held', {'holder': hit[1], 'path': hit[0]}, now)
    st.update(pid=None, log=None)
    R.save(st)
    return R._act(st, 'wait', f'{line}; waiting for {hit[1]} to leave the running set before the next build')

_REVIEW_CITATION = re.compile(r'\[[^\]\n]*\]\(([^)\n]+)\)|`([^`\n]+)`|(?<![\w./@~+-])'
                              r'(/?(?:[\w.@~+-]+/)*[\w.@~+-]*[\w@~+-])(?![\w/@~+-])')

# What follows a file name to say where in it: :12, :12:3, :12-15, :12\u201315\u300120, :L12, #L12-L15, #heading. Cut to the end, whatever the range looks like.
_PLACE = re.compile(r'\s*(?:#|[:\uff1a]\s*L?\d).*$')

def _run_file(path):
    """'state/...' or 'status/...' for a file of the live state or status folder, which need not lie in the repository; else None."""
    full = os.path.expanduser(path)
    for name, folder in (('state', R.paths.STATE), ('status', R.paths.STATUS)):
        folder = os.path.abspath(folder) + '/'
        rel = full[len(folder):] if full.startswith(folder) else path[len(name) + 1:] if path.startswith(name + '/') else None
        if rel and '..' not in rel.split('/') and os.path.isfile(folder + rel):
            return f'{name}/{rel}'
    return None

def _cited_files(st, text):
    """Files named in a review. Of a Markdown link only the target counts; absolute paths into the repository or the work copy become relative,
    and files of the live state and status folders are named state/... and status/..."""
    root = os.path.abspath(R._repo(st))
    prefixes = (os.path.abspath(R._wt_path(st)) + '/', root + '/') if st.get('wt') else (root + '/',)
    files = []
    for link, code, bare in _REVIEW_CITATION.findall(text):
        path = _PLACE.sub('', (link or code or bare).strip().strip('<>'))
        path = next((path[len(p):] for p in prefixes if path.startswith(p)), path).removeprefix('./')
        if (link or code or '/' in bare or '.' in bare) and '..' not in path.split('/'):
            if not path.startswith('/') and os.path.isfile(os.path.join(root, path)):
                files.append(path)
            elif run := _run_file(path):
                files.append(run)
    return list(dict.fromkeys(files))

def _needs_scope(st, task, cfg, quota_ok, text, now):
    if not (asks := [a for a in R.review_findings.parse_needs_scope(text) if not R._allowed(a['path'].removeprefix('./'), R._scope_paths(st, task))]):
        return None
    if isinstance(note := _widen_scope(st, task, asks, 'build asked for scope', now), dict):
        return note
    st['fail'] = '\n\n'.join(filter(None, [(st.get('fail') or '').rstrip(), note]))[-4000:]
    return R._launch_build(st, task, cfg, now) or R._act(st, 'advance', f'scope widened ({", ".join(a["path"] for a in asks)}); rebuilding round {st["round"]}')

def guard_with_host(guard):
    """The guard rules of scheduler.json, plus host_patterns of the private settings: paths of one machine do not belong into a public file."""
    guard = dict(guard or {})
    try:
        import config_store
        extra = (config_store.read('public-export.json', os.devnull, {}) or {}).get('host_patterns') or []
    except Exception:
        extra = []
    pats = list(guard.get('patterns') or [])
    guard['patterns'] = pats + [p for p in extra if isinstance(p, str) and p and p not in pats]
    return guard


def size_check(st, files):
    """size_budget.check in the work copy, for the files this card changed only. No budget or no work copy: nothing to report."""
    import size_budget
    root = R._wt_path(st) if st.get('wt') else None
    if not root or not os.path.isdir(root):
        return None
    bad = size_budget.over(root, R._proj(st), files)
    return 'file over its size limit: ' + '; '.join(f'{R.shown(f)}: {n} lines, limit {lim} — {w}' for f, n, lim, w in bad) if bad else None


def secret_check(st):
    """Added lines of the branch against secretscan → 'file (kind)' list, never the value; an unreadable diff also stops. The allow list is the
    engine's own copy, so a branch cannot excuse itself. --text: neither binary data nor .gitattributes hides a file."""
    import secretscan
    diff = R._rgit(st, '-c', 'core.quotePath=off', 'diff', '--text', '--no-ext-diff', '--no-textconv', '--no-color', '-M', '-U0', '--src-prefix=a/', '--dst-prefix=b/',
                   f'{R._base(st)}...avalon/{st["wt"]}')
    if diff is None:
        return 'the change could not be read for the secret scan'
    hits = list(dict.fromkeys(f'{R.one_line(p)} ({kind})' for p, kind in secretscan.scan_change(diff)))
    return 'the change adds what looks like a secret: ' + ', '.join(hits) if hits else None


def editable_tests(task, st):
    """Tests that may be edited, not deleted or skipped. The stored list is used while it fits the scope; new allowed_paths: worked out again.
    API cards have no such list. Old cards without related_for are not scanned."""
    if (task or {}).get('source') == 'api':
        return []
    c = (task or {}).get('contract') or {}
    if 'related_for' not in c:
        return []
    scope = R._scope_paths(st or {}, task)
    stored = [f for f in c.get('related_tests') or [] if isinstance(f, str)]
    if list(c.get('related_for') or []) == list(c.get('allowed_paths') or []):
        found = stored
    else:
        try:
            import test_select
            found = test_select.related(scope, R._repo(st or {}))
        except Exception:
            found = stored
    have = set(scope)
    return [f for f in found if f not in have]


def _step_scope(st, task, cfg, quota_ok, now):
    if err := R._redo_reverted(st, now):           # resumed at scope: no build put the undone change back, so do it here
        return R.park(st, f'redo after revert: {err}', now)
    if R.redo_pending(st):                         # an open reapply conflict goes back to the builder
        return R._launch_build(st, task, cfg, now) or R._act(st, 'advance', f'reapply after revert conflicts ({", ".join(st["redo_conflict"])[:200]}); back to build')
    if task.get('source') == 'heal':
        import heal
        st['card_source'] = 'heal'
        st['max_diff'] = min(st['max_diff'], int((task.get('contract') or {}).get('max_diff_lines') or heal.LIMIT_LINES), heal.LIMIT_LINES)
        st.pop('allowed', None); st.pop('allowed_extra', None)  # Previously escalated runs must also use the original contract.
    elif isinstance(n := (task.get('contract') or {}).get('max_diff_lines'), int) and not isinstance(n, bool):
        st['max_diff'] = max(st['max_diff'], n)      # a line limit raised after the start counts from the next check on, like the paths
    allowed = R._scope_paths(st, task)
    adopted = st.get('source') == 'adopted'
    why = R._restore_protected(st) if adopted else None
    files, related = [], editable_tests(task, st)   # other paths: worked out again for the new scope; API cards have no such list
    if not why:
        why, files = R.scope_check(st, None if adopted and not allowed else allowed + related, lines=st.get('full_contract', True))
        if files and (bad := secret_check(st)):    # before any retry, climb or test; the value never reaches a note or a prompt
            return R.park(st, f'scope check failed: {bad}', now, cause='guard')
        if not why:
            why, used = R.related_test_check(st, files, allowed, related)
            if why:
                return R.park(st, f'scope check failed: {why}', now) if task.get('source') == 'heal' else R._retry(st, task, cfg, why, now, quota_ok, cause='guard')
            if used:
                R._note(st, 'related-tests-used', ', '.join(map(R.shown, used)), now)
    hits = [f for f in files if R._api_never(f.replace('\n', ' ')) or R._locked([f])] if not why and task.get('source') == 'api' else []
    if hits:                                     # cards from the API never touch locked files, guards, rules, settings, secrets or CI
        return R.park(st, 'scope check failed: the API never allows ' + ', '.join(map(R.shown, hits)), now)
    if hits := unnamed_hooks(st, task, files):
        return R.park(st, 'scope check failed: files in a locked area: ' + ', '.join(f'{R.shown(f)} ({r})' for f, r in hits), now)
    if not why and adopted:                      # locked files stay locked for adopted cards; a stronger model is no help
        hits = locked_files(st, task, files)
        if hits:
            return R.park(st, 'scope check failed: files in a locked area: ' + ', '.join(f'{R.shown(f)} ({r})' for f, r in hits), now)
    if why:
        if task.get('source') == 'heal':
            return R.park(st, f'scope check failed: {why}', now)
        out = [f for f in files if not R._is_build_output(f, st) and not R._allowed(f, allowed + related)]
        if not out and 'diff is 程式' not in why:
            return R.park(st, f'scope check failed: {why}', now)       # no change, or git failed: a stronger model is no help
        hits = R._locked(out)                      # before climbing, which would add these locked files to the contract
        if hits:
            return R.park(st, 'scope check failed: files in a locked area: ' + ', '.join(f'{R.shown(f)} ({r})' for f, r in hits), now)
        if bad := token_refuses(st, task, out):    # climbing would add these files to the scope
            return R.park(st, "scope check failed: files outside the API token's paths: " + ', '.join(map(R.shown, bad)), now, cause='guard')
        if bad := [f for f in out if re.search(r'[\udc80-\udcff]', f)]:      # the contract is JSON and cannot name such a file
            return R.park(st, 'scope check failed: files outside allowed_paths with a name that is not UTF-8: ' + ', '.join(map(R.shown, bad)), now, cause='guard')
        return R.climb(st, task, cfg, f'scope check failed: {why}', now, quota_ok, 'scope', files=out)
    own = (st.get('project') or task.get('project') or R.projects.DEFAULT) == R.projects.DEFAULT     # both checks know only Avalon's own code
    if own and (task.get('contract') or {}).get('hardcode_guard', True) is not False:
        why = R.hardcode_check(st, files, guard_with_host(cfg.get('hardcode_guard')))
        if why:                                  # a fix round, as for out-of-scope files
            return R.park(st, f'scope check failed: {why}', now) if task.get('source') == 'heal' else R._retry(st, task, cfg, why, now, quota_ok, cause='guard')
    if own and (task.get('contract') or {}).get('hardcode_guard', True) is not False:
        why = R.engine_privacy_check(st, files)
        if why:
            return R.park(st, f'scope check failed: {why}', now) if task.get('source') == 'heal' else R._retry(st, task, cfg, why, now, quota_ok, cause='guard')
    lost = R.removed_tests(st, task)               # no test may be removed unless removes_tests in the contract names it
    if lost:
        why = 'tests removed without contract permission (removes_tests): ' + ', '.join(map(R.shown, lost[:20]))
        return R.park(st, f'scope check failed: {why}', now) if task.get('source') == 'heal' else R._retry(st, task, cfg, why, now, quota_ok, cause='guard')
    why = R.page_delete_check(st, task)            # a page is deleted in two cards: first a redirect goes live, then the file goes
    if why:
        return R.park(st, f'scope check failed: {why}', now) if task.get('source') == 'heal' else R._retry(st, task, cfg, why, now, quota_ok, cause='guard')
    why = R.unit_install_check(files, task.get('contract'))
    if why:
        return R.park(st, f'scope check failed: {why}', now)
    bad = R._relaxed_added(st, files)              # for all cards: only the path is relaxed; new lines still have to pass heal's rules
    if bad:
        return R.park(st, 'scope check failed: relaxed-zone change adds forbidden content: ' + '; '.join(map(R.one_line, bad)), now)
    if why := size_check(st, files):               # file over the size limit: a fix round, before any test runs
        return R.park(st, f'scope check failed: {why}', now) if task.get('source') == 'heal' else R._retry(st, task, cfg, why, now, quota_ok, cause='guard')
    st.update(files=[R.storable(f) for f in files], step=R.next_step(st, 'ok'), pid=None, log=None)
    R._note(st, 'scope-ok', ', '.join(map(R.shown, files)), now)

    def go(slot, at):                            # at: after the push, not the start of the tick
        need_build = R._launch_tests(st, files, at, slot)
        R.save(st)
        return R._act(st, 'advance', f'{len(files)} file(s) in scope; tests launched{R.limit_text(st, ", ")}' + (' (with hub-web build)' if need_build else ''))
    from steps import test                       # not at the top: both are loaded by the runner
    return test.after_scope(st, files, now, cfg, go)

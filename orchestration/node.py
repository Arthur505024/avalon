"""A node: runs cards for the main install under another account (`python3 node.py run`). Reads its settings (NODE_CONFIG in paths, or
AVALON_NODE_CONFIG), creates its inbox <QUEUE>/<env>/in and rejected, and takes <STATE>/node.lock without waiting (taken: prints busy, exit
code 0). No card: prints idle. With a card: bind quest_runner to this environment (BINDS, STUBS), write the state, build in a work copy, and
advance until the card ends. Settings: env (name), repo, test (command), optional deploy, queue (default QUEUE of paths) and interval_s
(seconds between steps, at least MIN_INTERVAL_S). If the process that started it dies (for example a test at its time limit), it stops as after
SIGTERM and leaves no orphan. The parent is noted at import, or init, which takes over an orphan, would look like the parent."""
import os
PARENT = os.getppid()                                 # as early as possible: another getppid later = the parent has died
import contextlib, datetime, fcntl, grp, json, re, signal, stat, subprocess, sys, time, types

import paths
from steps.procs import _session_tree, _sweep, run_pid

REQUIRED = ('env', 'repo', 'test')
NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
CARD_RE = re.compile(r'([^.]+)\.(\d+)\.json')
MAX_BYTES = 64 * 1024
_progress_n = 0
MARK = 'node-current.json'                           # in <STATE>: the card that runs; removed only after a normal end
INTERRUPTED = '節點中斷'
MIN_INTERVAL_S = 0.2                                  # least seconds between two steps


class Terminated(BaseException):
    pass


def orphaned():
    """The process that started node.py run is dead (init has taken over)."""
    return os.getppid() != PARENT


def _mark(state, **kw):
    p = os.path.join(state, MARK)
    with open(p + '.tmp', 'w') as f:
        json.dump(kw, f)
    os.replace(p + '.tmp', p)


def _unmark(state):
    with contextlib.suppress(OSError):
        os.remove(os.path.join(state, MARK))


def interrupt(queue, inbox, state, mk):
    """A card was interrupted: stop its process, report parked (with tail, files), move its state and order away, remove work copy and marker."""
    runs = os.path.join(state, 'quest-runs')
    sp, st = os.path.join(runs, f'{mk["id"]}.json'), {}
    try:
        with open(sp) as f:
            st = json.load(f)
    except (OSError, ValueError):
        pass
    if (pid := run_pid(st)):                               # has its own session; tests may open more groups in it
        descendants = _session_tree(pid)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        _sweep(pid, descendants)
    try:
        with open(st.get('log'), errors='replace') as f:
            text = f.read()
    except (OSError, TypeError):
        text = ''
    tail = text.splitlines()[-40:]
    m = re.search(r'worktree[::]\s*(wt-[0-9a-f]{8})', text)       # before the end of the build only the output names the work copy
    write_report(queue, 'parked', mk['id'], mk['seq'], reason=INTERRUPTED, files=st.get('files') or [], tail=tail)
    if os.path.isfile(sp):
        st.update(step='parked', paused=INTERRUPTED)
        os.makedirs(os.path.join(runs, 'parked'), exist_ok=True)
        with open(sp, 'w') as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(sp, os.path.join(runs, 'parked', f'{mk["id"]}.json'))
    base = os.path.dirname(inbox)
    if mk.get('name') and os.path.isfile(os.path.join(inbox, mk['name'])):
        os.makedirs(os.path.join(base, 'done'), exist_ok=True)
        os.rename(os.path.join(inbox, mk['name']), os.path.join(base, 'done', mk['name']))
    wt, disp, repo = st.get('wt') or (m.group(1) if m else None), mk.get('dispatch'), mk.get('repo')
    if wt and re.fullmatch(r'wt-[0-9a-f]{8}', wt) and disp and repo and os.access(disp, os.X_OK):
        subprocess.run([disp, 'wt', 'discard', wt, '--dir', repo], capture_output=True, timeout=120)
    _unmark(state)
    print(f'parked: {INTERRUPTED}')


def load_config():
    """(settings, error); settings = None on an error. Reads only this file."""
    p = paths.get('NODE_CONFIG')
    try:
        with open(p) as f:
            cfg = json.load(f)
    except OSError as e:
        return None, f'node config unreadable: {paths.short(p)}: {e.strerror}'
    except ValueError as e:
        return None, f'node config is not valid JSON: {paths.short(p)}: {e}'
    if not isinstance(cfg, dict):
        return None, f'node config must be a JSON object: {paths.short(p)}'
    missing = [k for k in REQUIRED if not isinstance(cfg.get(k), str) or not cfg[k].strip()]
    if missing:
        return None, f'node config missing field: {", ".join(missing)} ({paths.short(p)})'
    if not NAME_RE.fullmatch(cfg['env']):
        return None, 'node config field env is not a plain name'
    return cfg, ''


def ensure_inbox(queue, env):
    """Create <queue>/<env>/in (mode 3730, group agents; 1730 without that group) and rejected. Returns the path of in."""
    try:
        gid, mode = grp.getgrnam('agents').gr_gid, 0o3730
    except KeyError:
        gid, mode = None, 0o1730
    inbox = os.path.join(queue, env, 'in')
    os.makedirs(os.path.join(queue, env, 'rejected'), exist_ok=True)
    existed = os.path.isdir(inbox)
    os.makedirs(inbox, exist_ok=True)
    if not existed:                                   # the mode is set once; later changes by others stay
        if gid is not None:
            try:
                os.chown(inbox, -1, gid)
            except OSError:
                mode = 0o1730
        os.chmod(inbox, mode)
    return inbox


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def write_report(queue, kind, card_id, seq, **summary):
    """Write a report to <queue>/hub/in/<id>.<seq>.<kind>.json in one step (640); progress: <id>.<seq>.<ms, counter>.progress.json. None if too
    large."""
    global _progress_n
    body = {'kind': kind, 'id': card_id, 'seq': seq, 'at': _now()}
    body.update({k: str(v)[:500] for k, v in summary.items() if k in ('summary', 'reason', 'detail', 'merge_sha', 'lease_until')})
    if isinstance(summary.get('files'), list):
        body['files'] = [str(f)[:300] for f in summary['files'][:200]]
    if isinstance(summary.get('lines'), dict):
        body['lines'] = {k: int(v) for k, v in summary['lines'].items() if k in ('added', 'deleted') and isinstance(v, int)}
    if isinstance(summary.get('tail'), list):
        body['tail'] = [str(x)[:500] for x in summary['tail'][-40:]]
    if isinstance(summary.get('usage'), dict) and summary['usage']:
        body['usage'] = {str(k)[:40]: v for k, v in list(summary['usage'].items())[:20] if isinstance(v, (int, float, str))}
    if isinstance(summary.get('stages'), list):
        body['stages'] = [_stage(s) for s in summary['stages'] if isinstance(s, dict)][-100:]
    data = json.dumps(body, ensure_ascii=False).encode()
    while len(data) > MAX_BYTES and body.get('stages'):     # too large: drop the oldest stages first
        body['stages'].pop(0)
        data = json.dumps(body, ensure_ascii=False).encode()
    if len(data) > MAX_BYTES:
        return None
    d = os.path.join(queue, 'hub', 'in')
    os.makedirs(d, exist_ok=True)
    mid = kind
    if kind == 'progress':
        _progress_n += 1
        mid = f'{int(time.time() * 1000)}{_progress_n:04d}.progress'   # begins with digits: read in order of time, before done and parked
    dst = os.path.join(d, f'{card_id}.{seq}.{mid}.json')
    tmp = os.path.join(d, f'.tmp-{os.getpid()}-{time.time_ns()}')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    os.chmod(tmp, 0o640)
    os.rename(tmp, dst)
    return dst


def _iso(t):
    try:
        return datetime.datetime.fromtimestamp(float(t)).astimezone().isoformat(timespec='seconds')
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _stage(s):
    """One stage for a report: step, actor, outcome, summary, started, ended, cut to length. No path or text of a log."""
    return {'step': str(s.get('step') or '')[:40], 'actor': str(s.get('actor') or '')[:80], 'outcome': str(s.get('outcome') or '')[:20],
            'summary': str(s.get('summary') or '')[:300], 'started': _iso(s.get('started')), 'ended': _iso(s.get('ended'))}


def _epoch(v):
    try:
        return datetime.datetime.fromisoformat(v).timestamp()
    except (ValueError, TypeError):
        return None


def oldest_card(inbox):
    """Name of the oldest card (mtime, then name) or None. Not .tmp-*, no special files, nothing over 64 KB."""
    rows = []
    for n in os.listdir(inbox):
        if n.startswith('.tmp-'):
            continue
        try:
            st = os.lstat(os.path.join(inbox, n))
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_BYTES:
            rows.append((st.st_mtime, n))
    return min(rows)[1] if rows else None


def _check(name, d):
    """Name of the wrong field, or None."""
    m = CARD_RE.fullmatch(name)
    if not m:
        return 'filename'
    if not isinstance(d, dict):
        return 'card'
    if not isinstance(d.get('id'), str) or d['id'] != m.group(1):
        return 'id'
    if isinstance(d.get('seq'), bool) or not isinstance(d.get('seq'), int) or d['seq'] != int(m.group(2)):
        return 'seq'
    if not isinstance(d.get('title'), str) or not d['title'].strip():
        return 'title'
    c = d.get('contract')
    if not isinstance(c, dict):
        return 'contract'
    if not isinstance(c.get('done_when'), str) or not c['done_when'].strip():
        return 'contract.done_when'
    ap = c.get('allowed_paths')
    if not isinstance(ap, list) or not all(isinstance(x, str) for x in ap):
        return 'contract.allowed_paths'
    for k in ('agent', 'lease_until', 'engine'):
        if not isinstance(d.get(k), str) or not d[k].strip():
            return k
    if _epoch(d['lease_until']) is None:
        return 'lease_until'
    return None


def _reject(inbox, name):
    dst_dir = os.path.join(os.path.dirname(inbox), 'rejected')
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, name)
    if os.path.lexists(dst):
        dst += f'.{int(time.time() * 1000)}'
    os.rename(os.path.join(inbox, name), dst)


def claim(queue, inbox):
    """Take the oldest card: 'idle', 'accepted', or 'parked' (moved away and reported)."""
    name = oldest_card(inbox)
    if name is None:
        print('idle')
        return 'idle', None, None
    d = None
    try:
        with open(os.path.join(inbox, name), 'rb') as f:
            d = json.loads(f.read(MAX_BYTES + 1))
    except (OSError, ValueError):
        d = None
    bad = _check(name, d)
    reason = f'領卡單格式錯誤:{bad}' if bad else None
    if not bad:
        if _epoch(d['lease_until']) <= time.time():
            reason = '租約已過期'
        elif not NAME_RE.fullmatch(d['engine']) or not os.path.isdir(os.path.join(paths.get('ENGINE'), d['engine'])):
            reason = '引擎版本不存在'
    if reason is None:
        print('accepted')
        return 'accepted', name, d
    m = CARD_RE.fullmatch(name)
    _reject(inbox, name)
    cid, seq = (d['id'], d['seq']) if not bad else ((m.group(1), int(m.group(2))) if m else (None, None))
    if cid is None:
        print(f'rejected {name[:100]}: {reason}', file=sys.stderr)
    else:
        write_report(queue, 'parked', cid, seq, reason=reason)
        print(f'parked: {reason}')
    return 'parked', name, None


# ---------- Run a card here: bind quest_runner to this environment ----------
BINDS = ('MAIN', 'DISPATCH', '_proj', '_finish_task', '_engine_refresh', 'model_quota')   # names replaced in quest_runner
STUBS = {'quest_ledger': 'record_close', 'quest_k': 'calibrate', 'recheck': 'enqueue'}    # modules of the main install, replaced by nothing


def bind(qr, cfg, dispatch, agent, model):
    """Bind quest_runner (qr) to this environment: repository, dispatch, commands. No work list, ledger, calibration, late review or engine
    export; the model comes from the work order. An unknown name raises RuntimeError: never run the main install's version by accident."""
    gone = [n for n in BINDS if not hasattr(qr, n)]
    for mod, fn in STUBS.items():
        real = __import__(mod)
        if not hasattr(real, fn):
            gone.append(f'{mod}.{fn}')
    if gone:
        raise RuntimeError('quest_runner binding points missing: ' + ', '.join(gone))
    repo = cfg['repo']
    proj = {'repo': repo, 'test': cfg['test'], 'deploy': cfg.get('deploy') or None, 'build': None, 'build_outputs': []}
    qr.MAIN, qr.DISPATCH = repo, dispatch
    qr._proj = lambda st=None: dict(proj)
    qr._finish_task = lambda *a, **k: None
    qr._engine_refresh = lambda *a, **k: None
    qr.model_quota = lambda task, c, crew, now=None, roster=None, st=None: ((agent, model), None)
    noop = lambda *a, **k: None
    for mod, fn in STUBS.items():
        sys.modules[mod] = types.SimpleNamespace(**{fn: noop})


def grade_for(qr, sched, n):
    """max_diff_lines -> the lowest grade that allows it (ladder.max_diff); simple without a number."""
    if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
        return 'simple'
    lad = qr._ladder(sched)['max_diff']
    return next((g for g in qr.GRADES if (lad.get(g) or 0) >= n), qr.GRADES[-1])


def _finish(queue, inbox, name, card, kind, **rep):
    dst = os.path.join(os.path.dirname(inbox), 'done')
    os.makedirs(dst, exist_ok=True)
    os.rename(os.path.join(inbox, name), os.path.join(dst, name))
    write_report(queue, kind, card['id'], card['seq'], **rep)
    print(f'{kind} {rep.get("merge_sha") or rep.get("reason") or ""}'.strip())
    return kind


def run_card(cfg, queue, inbox, name, card):
    """Work order -> state (step=build) -> work copy and build -> advance until done or parked -> order to done/, report."""
    engine = os.path.join(paths.get('ENGINE'), card['engine'])
    dispatch = os.path.join(engine, 'skills', 'dispatch', 'dispatch')
    repo = cfg['repo']
    os.environ['AVALON_CORE'] = engine                # the engine is the code root here: heal and others must not use the live folder
    if not os.access(dispatch, os.X_OK):
        return _finish(queue, inbox, name, card, 'parked', reason='引擎版本沒有 dispatch')
    if not os.path.isdir(os.path.join(repo, '.git')) and not os.path.isfile(os.path.join(repo, '.git')):
        return _finish(queue, inbox, name, card, 'parked', reason='設定的 repo 不是 git repo')
    import quest_runner as qr
    agent, model = card['agent'], card.get('model') or None
    bind(qr, cfg, dispatch, agent, model)
    try:
        with open(os.path.join(qr.HERE, 'scheduler.json')) as f:
            sched = json.load(f)
    except (OSError, ValueError):
        sched = {}
    c = card['contract']
    grade = grade_for(qr, sched, c.get('max_diff_lines'))
    task = {'id': card['id'], 'title': card['title'], 'note': card.get('brief') or '', 'contract': c, 'grade': grade, 'env_node': cfg['env']}
    now = time.time()
    st = {'id': card['id'], 'step': 'build', 'round': 1, 'wt': None, 'pid': None, 'log': None, 'started': int(now),
          'step_started': None, 'history': [], 'grade': grade, 'max_rounds': int(sched.get('max_rounds', 2)), 'climbed': [],
          'card_source': 'node', 'max_diff': int(c.get('max_diff_lines') or qr._ladder(sched)['max_diff'].get(grade) or 200),
          'project': 'node', 'repo': repo, 'test': cfg['test'], 'crew': [agent, model], 'seq': card['seq']}
    _mark(paths.get('STATE'), id=card['id'], seq=card['seq'], name=name, dispatch=dispatch, repo=repo)
    os.chdir(repo)                                    # commands such as dispatch wt merge run in this repository too
    qr._launch_build(st, task, sched, now, (agent, model))
    interval = max(MIN_INTERVAL_S, float(cfg.get('interval_s', 10)))   # 0 would keep a processor busy just waiting
    span = max(600.0, (_epoch(card['lease_until']) or 0) - now)   # each step extends the lease to now + its full length
    sent = 0

    def progress(stages):
        nonlocal sent
        for s in stages[sent:]:
            write_report(queue, 'progress', card['id'], card['seq'], stages=[s], lease_until=_iso(time.time() + span))
        sent = max(sent, len(stages))
    while qr.load(card['id']) is not None:
        if orphaned():                                # the parent has died: stop, do not run on as an orphan
            raise Terminated()
        st = qr.load(card['id'])
        try:
            qr.advance(st, task, sched, {}, time.time())
        except Exception as e:                        # one broken card must not stop the node
            qr.park(st, f'runner error at {st.get("step")}: {type(e).__name__}: {e}')
        if (cur := qr.load(card['id'])) is not None:
            progress(cur.get('stages') or [])
            time.sleep(interval)
    final = None
    for sub in ('done', 'parked'):
        try:
            with open(qr._path(card['id'], (sub,))) as f:
                final = json.load(f)
            break
        except (OSError, ValueError):
            continue
    final = final or {'step': 'parked'}
    stages = final.get('stages') or []
    progress(stages)
    if final.get('step') == 'done' and final.get('merge_sha'):
        sha = final['merge_sha']
        out = subprocess.run(['git', '-C', repo, 'diff', '--numstat', f'{sha}^1', sha], capture_output=True, text=True).stdout
        rows = [ln.split('\t') for ln in out.splitlines() if ln.count('\t') >= 2]
        lines = {'added': sum(int(r[0]) for r in rows if r[0].isdigit()), 'deleted': sum(int(r[1]) for r in rows if r[1].isdigit())}
        return _finish(queue, inbox, name, card, 'done', merge_sha=sha, files=final.get('files') or [r[2] for r in rows],
                       lines=lines, usage=final.get('usage'), stages=stages)
    why = next((h.get('detail') for h in reversed(final.get('history') or []) if h.get('event') in ('park', 'done')), '') or 'no reason recorded'
    log = final.get('log') or next((s['log'] for s in reversed(stages) if s.get('log')), None)
    return _finish(queue, inbox, name, card, 'parked', reason=why, files=final.get('files') or [],
                   tail=qr._tail(log, 40).splitlines() if log else [], stages=stages)


def run():
    cfg, err = load_config()
    if err:
        print(err, file=sys.stderr)
        return 2
    queue = os.path.expanduser(cfg.get('queue') or paths.get('QUEUE'))
    state = paths.get('STATE')
    os.makedirs(state, mode=0o700, exist_ok=True)
    with open(os.path.join(state, 'node.lock'), 'a') as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print('busy')
            return 0
        inbox = ensure_inbox(queue, cfg['env'])
        try:
            with open(os.path.join(state, MARK)) as f:
                mk = json.load(f)
            interrupt(queue, inbox, state, mk)           # the last process died with a card: report that first
        except (OSError, ValueError, KeyError):
            pass
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(Terminated()))
        if orphaned():                                   # the parent died during the start: take no card
            print('orphaned: parent gone; not claiming', file=sys.stderr)
            return 143
        kind, name, card = claim(queue, inbox)
        if kind == 'accepted':
            try:
                run_card(cfg, queue, inbox, name, card)
            except Terminated:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                try:
                    with open(os.path.join(state, MARK)) as f:
                        interrupt(queue, inbox, state, json.load(f))
                except (OSError, ValueError, KeyError):
                    pass
                return 143
            _unmark(state)
        return 0


def main(argv):
    if argv != ['run']:
        print('usage: node.py run', file=sys.stderr)
        return 2
    return run()


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

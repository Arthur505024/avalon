"""The list of environments: load(path=None) -> {name: settings}, get(name), enabled(name). A ValueError names environment and field."""
import datetime, grp, json, os, pwd, re, stat, tempfile, time

import config_store
import paths

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'environments.json')
FIELDS = {'enabled', 'account', 'project', 'grades'}
PROJECT_FIELDS = {'repo', 'test'}
GRADES = {'simple', 'dev', 'heavy'}


def _check(name, cfg):
    def bad(field, msg):
        raise ValueError(f'environment {name!r} field {field!r}: {msg}')
    if not isinstance(cfg, dict):
        bad('(root)', 'must be an object')
    for k in cfg:
        if k not in FIELDS:
            bad(k, 'unknown field')
    proj = cfg.get('project', {})
    if not isinstance(proj, dict):
        bad('project', 'must be an object')
    for k in proj:
        if k not in PROJECT_FIELDS:
            bad(f'project.{k}', 'unknown field')
    acct = cfg.get('account')
    if acct is not None:
        try:
            pwd.getpwnam(str(acct))
        except KeyError:
            bad('account', 'no such system account')
    grades = cfg.get('grades')
    if grades is not None:
        if not isinstance(grades, list) or not set(grades) <= GRADES:
            bad('grades', 'must be a subset of simple/dev/heavy')
    if cfg.get('enabled') is True:
        for f, v in (('account', acct), ('project.repo', proj.get('repo')),
                     ('project.test', proj.get('test')), ('grades', grades)):
            if not v:
                bad(f, 'required when enabled')


def load(path=None):
    """path = read only that file; else environments.json of the settings repository, else the default of the engine."""
    if path:
        with open(path) as f:
            data = json.load(f)
    else:
        data = config_store.read_engine('environments.json', DEFAULT_PATH)
        if data is None:
            raise ValueError('environments.json: unreadable')
    envs = data.get('environments', {}) if isinstance(data, dict) else {}
    if not isinstance(envs, dict):
        raise ValueError("field 'environments': must be an object")
    for name, cfg in envs.items():
        _check(name, cfg)
    return envs


def get(name, path=None):
    return load(path)[name]


def enabled(name, path=None):
    try:
        return get(name, path).get('enabled') is True
    except KeyError:
        return False


HEX_RE = re.compile(r'[0-9a-fA-F]{7,40}')


def ensure_hub_inbox():
    """Create <QUEUE>/hub/in and done: mode 3730, group agents, so that environments can only write; else 1730. Returns a note, '' = fine."""
    note = ''
    try:
        gid = grp.getgrnam('agents').gr_gid
        mode = 0o3730
    except KeyError:
        gid, mode, note = None, 0o1730, 'group agents not found: used mode 1730 without group'
    for d in ('in', 'done'):
        p = os.path.join(paths.get('QUEUE'), 'hub', d)
        os.makedirs(p, exist_ok=True)
        if gid is not None:
            try:
                os.chown(p, -1, gid)
            except OSError as e:
                mode, note = 0o1730, f'cannot set group agents on {p}: {e}; used mode 1730'
        os.chmod(p, mode)
    return note


def engine_version():
    """Name of the newest folder in <ENGINE> that is 7 to 40 hex digits, or None."""
    root = paths.get('ENGINE')
    try:
        names = [n for n in os.listdir(root) if HEX_RE.fullmatch(n) and os.path.isdir(os.path.join(root, n))]
    except OSError:
        return None
    if not names:
        return None
    return max(names, key=lambda n: (os.stat(os.path.join(root, n)).st_mtime, n))


def build_ticket(task, crew, model, seq, lease_s, engine, now):
    """A work order. task = dict with id, title, brief and contract (or the contract's fields in it); now = epoch or datetime."""
    c = task.get('contract') if isinstance(task.get('contract'), dict) else task
    t = now if isinstance(now, datetime.datetime) else datetime.datetime.fromtimestamp(now).astimezone()
    return {
        'id': task['id'], 'seq': seq, 'title': task.get('title', ''), 'brief': task.get('brief', ''),
        'contract': {'done_when': c.get('done_when', ''), 'allowed_paths': list(c.get('allowed_paths') or []),
                     'verify': c.get('verify', ''), 'not_doing': c.get('not_doing', ''),
                     'max_diff_lines': c.get('max_diff_lines')},
        'agent': crew, 'model': model,
        'lease_until': (t + datetime.timedelta(seconds=lease_s)).isoformat(timespec='seconds'),
        'engine': engine,
    }


def write_ticket(env, ticket):
    """Write <QUEUE>/<env>/in/<id>.<seq>.json in one step (mode 640). OSError when that folder is missing or not writable; it is not created here."""
    d = os.path.join(paths.get('QUEUE'), env, 'in')
    if not os.path.isdir(d):
        raise OSError(f'environment inbox {d} does not exist (not created here)')
    final = os.path.join(d, f"{ticket['id']}.{ticket['seq']}.json")
    try:
        fd, tmp = tempfile.mkstemp(prefix='.tmp-', dir=d)
    except OSError as e:
        raise OSError(f'cannot write to environment inbox {d}: {e}') from e
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(ticket, f, ensure_ascii=False)
        os.chmod(tmp, 0o640)
        os.rename(tmp, final)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise OSError(f'cannot write ticket {final}: {e}') from e
    return final


MAX_REPORT_BYTES = 64 * 1024
REPORT_KINDS = {'progress', 'done', 'parked'}
REPORT_NAME_RE = re.compile(r'([^.]+)\.(\d+)(?:\..+)?\.json')


def _move(src, dst_dir, name):
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, name)
    if os.path.lexists(dst):
        dst = os.path.join(dst_dir, f'{name}.{int(time.time() * 1000)}')
    os.rename(src, dst)


def _load_report(path):
    """(dict, None) or (None, 'size' / 'json'). Regular files only; symbolic links are not followed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None, 'json'
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            return None, 'json'
        if st.st_size > MAX_REPORT_BYTES:
            return None, 'size'
        raw = f.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        return None, 'size'
    try:
        return json.loads(raw.decode('utf-8')), None
    except (ValueError, RecursionError):
        return None, 'json'


def read_reports(waiting, keep=None):
    """Take the reports in <QUEUE>/hub/in/*.json that fit waiting ({id: seq}). Those that fit keep belong to other cards and stay where they are.
    The rest is noted in <STATE>/remote-ignored.jsonl and moved to done/ignored.
    Returns [{id, seq, kind, data}] sorted by file name, moved to done/. The content is data, never instructions."""
    base = os.path.join(paths.get('QUEUE'), 'hub')
    inbox, done = os.path.join(base, 'in'), os.path.join(base, 'done')
    try:
        names = sorted(n for n in os.listdir(inbox) if n.endswith('.json') and not n.startswith('.tmp-'))
    except OSError:
        return []
    want = {str(k): str(v) for k, v in (waiting or {}).items()}
    hold = {str(k): str(v) for k, v in (keep or {}).items()}
    out, ignored = [], []
    for n in names:
        p = os.path.join(inbox, n)
        m = REPORT_NAME_RE.fullmatch(n)
        if m and m.group(1) not in want and hold.get(m.group(1)) == m.group(2):
            continue
        data, why = None, None
        try:
            if not m or want.get(m.group(1)) != m.group(2):
                why = 'name'
            elif not stat.S_ISREG(os.lstat(p).st_mode):
                why = 'json'
            else:
                data, why = _load_report(p)
                if why is None and not (isinstance(data, dict) and isinstance(data.get('kind'), str) and data['kind'] in REPORT_KINDS):
                    why = 'kind'
            if why:
                ignored.append({'at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'), 'file': n[:200], 'reason': why})
                _move(p, os.path.join(done, 'ignored'), n)
            else:
                _move(p, done, n)
                out.append({'id': m.group(1), 'seq': int(m.group(2)), 'kind': data['kind'], 'data': data})
        except OSError:
            continue
    if ignored:
        try:
            os.makedirs(paths.get('STATE'), exist_ok=True)
            with open(os.path.join(paths.get('STATE'), 'remote-ignored.jsonl'), 'a') as f:
                f.write(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in ignored))
        except OSError:
            pass
    return out

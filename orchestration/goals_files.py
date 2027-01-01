"""Files of a goal in three layers: a list (files.json), summaries (loaded on demand, written by the cheapest model), originals (only by
read_original). Uploads are in GOAL_DATA, outside git; linked folders are read-only. vendors and drive_copy limit who sees data.
docs/settings/goals.md#files-json"""
import datetime, fnmatch, hashlib, json, os, stat, subprocess, sys
from contextlib import ExitStack

import config_store as cs
import goals
import paths
from jsonio import rjson

READ_MAX, SRC_CHARS = 2**20, 12000
DISPATCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'skills/dispatch/dispatch')


def _err(gid, path, message, hint=''):
    return cs.SettingsError(f'{gid}/files.json', goals._err(path, message, hint))


def manifest(gid):
    goals.read(gid)                                     # KeyError when there is no such goal
    m = rjson(os.path.join(goals._dir(gid), 'files.json'), None)
    return m if isinstance(m, dict) else {'files': [], 'links': []}


def _save(gid, m, who, why):
    return goals._write_all(gid, {'files.json': m}, who, why)


def _blob(sha):
    """Place of an uploaded file. Refused when GOAL_DATA lies inside the settings or code repository."""
    d = os.path.realpath(paths.get('GOAL_DATA'))
    repos = {paths.get('PRIVATE'), paths.get('CORE'), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
    if any(d == r or d.startswith(r.rstrip('/') + '/') for r in map(os.path.realpath, repos)):
        raise ValueError(f'{paths.short(d)} is inside a git repo; set GOAL_DATA outside any repo')
    return os.path.join(d, sha[:2], sha)


def protected():
    """Protected: settings repository, state folder, vault, keys and sign-ins, homes of other accounts, system folders."""
    home = os.path.realpath(os.path.expanduser('~'))
    out = {paths.get('PRIVATE'), paths.get('STATE'), os.path.join(paths.get('CORE'), 'skills/vault'), '/etc', '/root', '/proc', '/sys'}
    out |= {os.path.join(home, x) for x in ('.ssh', '.gnupg', '.aws', '.config/avalon', '.claude', '.gemini', '.netrc', '.docker')}
    out |= {os.path.join('/home', u) for u in (os.listdir('/home') if os.path.isdir('/home') else [])} - {home}
    return {os.path.realpath(os.path.expanduser(p)) for p in out}


def refused(path):
    """The reason when a path is, lies in, or contains a protected area, or has vault / credential in its name; else None."""
    raw, home = os.path.expanduser(path), os.path.expanduser('~')
    p = os.path.realpath(raw).casefold()
    for candidate, base in ((os.path.abspath(raw).casefold(), home), (p, os.path.realpath(home))):
        if candidate.startswith(base.casefold().rstrip('/') + '/.'):
            return 'hidden files and folders in the home directory are protected'
    if 'vault' in p or 'credential' in p:
        return f'{p} looks like a vault or credentials folder'
    hit = next((x for x in sorted(x.casefold() for x in protected()) if p == x or p.startswith(x.rstrip('/') + '/') or x.startswith(p.rstrip('/') + '/')), None)
    return hit and f'{p} is or contains the protected area {paths.short(hit)}'


def _linked_file(path):
    # Indexed paths are absolute and canonical. Never follow a replacement link, even in a parent.
    parts = path.split('/')
    if parts[0] or any(x in ('', '.', '..') for x in parts[1:]):
        raise OSError('invalid linked path')
    with ExitStack() as stack:
        fd = None
        for part in ['/', *parts[1:-1]]:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        f = os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb')
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            f.close()
            raise OSError('not a regular file')
        return f


def _sha(path):
    with _linked_file(path) as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def _entry(name, sha, size, source, description='', old=None):
    o = old or {}
    return {'id': sha[:12] if source == 'upload' else hashlib.sha1(source.encode()).hexdigest()[:12], 'name': name, 'sha256': sha, 'size': size,
            'source': source, 'description': description or o.get('description', ''), 'summary': o.get('summary'),
            'summary_hash': o.get('summary_hash'), 'added': o.get('added') or datetime.date.today().isoformat()}


@goals._serial
def add(gid, name, data, who, description=''):
    """Upload: store the file by its sha256 and add a line to the list (one line per content). Returns the line."""
    if not (isinstance(name, str) and name.strip() and '/' not in name):
        raise _err(gid, 'name', 'is required: a file name without /', 'Send the original file name.')
    m, sha = manifest(gid), hashlib.sha256(data).hexdigest()
    if fresh := not os.path.isfile(p := _blob(sha)):
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        with open(os.open(f'{p}.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb') as f:
            f.write(data)
        os.replace(f'{p}.tmp', p)
    old = next((e for e in m['files'] if e['sha256'] == sha and e['source'] == 'upload'), None)
    m['files'] = [x for x in m['files'] if x is not old] + [e := _entry(name.strip(), sha, len(data), 'upload', description, old)]
    try:
        _save(gid, m, who, f'add file {e["name"]}')
    except BaseException:                               # refused, for example a secret in the description: keep no copy that nobody can remove
        if fresh:
            os.remove(p)
        raise
    return e


def _in(e, ln):
    """Does this line of the list come from this link? Its name is its path in the linked folder, so nested links stay apart."""
    return e['source'] == f'{ln["path"]}/{e["name"]}'


def link(gid, path, who, include=('*',), exclude=(), max_file_bytes=20 * 2**20, max_files=500):
    """Link a folder, read-only; protected areas are refused. Returns {link, files}. The files are hashed before the lock of the goals is
    taken: up to 500 of them, and the budget check and the switches would wait meanwhile."""
    if why := refused(path) if isinstance(path, str) and path.startswith(('/', '~')) else 'needs an absolute path':
        raise _err(gid, 'path', f'cannot link: {why}', 'Link a folder of documents, not system, account or secret folders.')
    p = os.path.realpath(os.path.expanduser(path))
    ln = {'id': hashlib.sha1(p.encode()).hexdigest()[:12], 'path': p, 'include': [*include], 'exclude': [*exclude],
          'max_file_bytes': int(max_file_bytes), 'max_files': int(max_files), 'available': True}
    linked = lambda m: dict(m, links=[x for x in m['links'] if x['id'] != ln['id']] + [ln])  # noqa: E731
    _index(linked(manifest(gid)), known := {})

    def put():                                          # into the list as it is now; only files changed since are hashed again
        m = _index(linked(manifest(gid)), known)
        _save(gid, m, who, f'link folder {paths.short(p)}')
        return {'link': ln, 'files': [e for e in m['files'] if _in(e, ln)]}
    return goals._serial(put)()


def _index(m, known=None):
    """Index the linked folders again (no symbolic links; same size and mtime keep the hash). A missing folder is unavailable, its lines stay.
    known = hashes made just before, filled here. Its keys tell apart two versions of one second and one size, which the list cannot."""
    known = {} if known is None else known
    old = {e['source']: e for e in m['files'] if e['source'] != 'upload'}
    files = [e for e in m['files'] if e['source'] == 'upload']
    for ln in m['links']:
        ln['available'] = os.path.isdir(ln['path']) and os.path.realpath(ln['path']) == ln['path'] and not refused(ln['path'])
        if not ln['available']:
            files += [dict(e, available=False) for e in m['files'] if _in(e, ln)]
            continue
        n = 0
        for root, dirs, names in os.walk(ln['path']):
            dirs[:] = sorted(d for d in dirs if not refused(os.path.join(root, d)))
            for fp in (os.path.join(root, x) for x in sorted(names)):
                rel = os.path.relpath(fp, ln['path'])
                ok = lambda pats: any(fnmatch.fnmatchcase(rel, x) for x in pats)  # noqa: E731
                if os.path.islink(fp) or not ok(ln['include']) or ok(ln['exclude']) or n >= ln['max_files'] \
                        or not stat.S_ISREG((st := os.lstat(fp)).st_mode) or st.st_size > ln['max_file_bytes']:
                    continue
                o = old.get(fp, {})
                key = (fp, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                same = (o.get('size'), o.get('mtime')) == (st.st_size, int(st.st_mtime))
                sha = o['sha256'] if same else known.get(key) or known.setdefault(key, _sha(fp))
                files.append(dict(_entry(rel, sha, st.st_size, fp, '', o), mtime=int(st.st_mtime)))
                n += 1
    return dict(m, files=files)


@goals._serial
def reindex(gid, who):
    _save(gid, _index(manifest(gid)), who, 'reindex linked folders')
    return manifest(gid)


def _find(gid, fid, m=None):
    if (e := next((x for x in (m or manifest(gid))['files'] if x['id'] == fid), None)) is None:
        raise KeyError(f'{gid}/{fid}')
    return e


def file_list(gid):
    """The list for talks and planning: one line per file, cut at limits.file_list with a note how many more there are."""
    cap, out, files = goals.read(gid)['goal']['limits']['file_list'], [], manifest(gid)['files']
    for i, e in enumerate(files):
        line = f'{e["id"]} · {e["name"]} · {e["size"]} B · {(e["description"] or (e["summary"] or "").split(chr(10))[0])[:120]}' \
               + (' · unavailable' if e.get('available') is False else '')
        if goals.tokens('\n'.join(out + [line, f'… and {len(files)} more files'])) > cap:
            return '\n'.join(out + [f'… and {len(files) - i} more files'])
        out.append(line)
    return '\n'.join(out)


def summary(gid, fid, loaded=0):
    """One summary. loaded = tokens this talk has loaded already; refused when both together exceed limits.per_talk."""
    cap, e = goals.read(gid)['goal']['limits']['per_talk'], _find(gid, fid)
    n = goals.tokens(text := e.get('summary') or '')
    if loaded + n > cap:
        raise _err(gid, 'loaded', f'loading {n} more tokens would pass limits.per_talk = {cap}', 'Start a new talk or raise limits.per_talk.')
    return {'id': fid, 'summary': text, 'stale': e.get('summary_hash') != e['sha256'], 'tokens': n, 'loaded': loaded + n}


def read_original(gid, fid, max_bytes=READ_MAX):
    """The only way to an original (a linked one is checked again for protected areas). PDFs become text with pdftotext (poppler)."""
    m = manifest(gid)
    e = _find(gid, fid, m)
    p = e['source']
    try:
        if p == 'upload':
            f = open(_blob(e['sha256']), 'rb')
        elif refused(p) or not any(p == ln['path'] + '/' + e['name'] for ln in m['links']):
            raise OSError('outside the linked folder')
        else:
            f = _linked_file(p)
    except OSError:
        raise _err(gid, 'id', f'{e["name"]} is unavailable', 'Check the linked folder and remove symbolic links.')
    with f:
        pdf = e['name'].lower().endswith('.pdf')
        raw = (subprocess.run(['pdftotext', '-layout', '-', '-'], stdin=f, capture_output=True, timeout=120).stdout if pdf else f.read(max_bytes))[:max_bytes]
    return {'id': fid, 'name': e['name'], 'text': raw.decode('utf-8', 'replace')}


@goals._serial
def remove(gid, fid, who):
    """Remove a line, or with the id of a link the whole folder. An uploaded original is deleted when no goal uses it any more."""
    m = manifest(gid)
    ln = next((x for x in m['links'] if x['id'] == fid), None)
    gone = [e for e in m['files'] if e['id'] == fid or ln and _in(e, ln)]
    if not (gone or ln):
        raise KeyError(f'{gid}/{fid}')
    _save(gid, m := dict(m, files=[e for e in m['files'] if e not in gone], links=[x for x in m['links'] if x is not ln]), who, f'remove file {fid}')
    used = {x['sha256'] for g in goals.list_goals() for x in manifest(g['id'])['files'] if x['source'] == 'upload'}
    for e in gone:
        if e['source'] == 'upload' and e['sha256'] not in used and os.path.isfile(_blob(e['sha256'])):
            os.remove(_blob(e['sha256']))
    return m


def quest_files(gid, card):
    """Files a card gets: those its draft or contract lists by id, at most limits.files_per_quest; none listed = none."""
    have = {e['id']: e for e in manifest(gid)['files']}
    want = card.get('files') or (card.get('contract') or {}).get('files') or []
    return [have[f] for f in want if f in have][:goals.read(gid)['goal']['limits']['files_per_quest']]


vendor_allowed, blocked_vendors = goals.vendor_allowed, goals.blocked_vendors   # defined in goals.py, the only one the core imports
def drive_text():
    """Part of the Drive background files about goals: only goals with drive_copy (name, purpose, file list), not a word of the others."""
    out = [f'## {g.get("name") or g["id"]}\n{g.get("purpose") or ""}\n{file_list(g["id"])}\n' for g in goals._all_goals() if g.get('drive_copy') is True]
    return '# Goals\n\n' + '\n'.join(out) if out else ''


def _ask(gid):
    """The cheapest model: pick a vendor the goal allows, take the last of its models (strongest first), and ask through dispatch, read-only."""
    import decide
    agent = decide.pick('chore', log=False, goal=gid).get('agent')
    model = (decide.model_tiers(decide.rjson(decide.POLICY)).get(agent) or [None])[-1]
    cmd = [sys.executable, DISPATCH, 'ask', agent, '--from', 'hub', '--mode', 'read', '--kind', 'chore', '--json', '--timeout', '180',
           *(['--model', model] if model else []), '--', '-']
    run = lambda p: subprocess.run(cmd, input=p, capture_output=True, text=True, timeout=240)  # noqa: E731
    return lambda p: (json.loads(r.stdout).get('reply') or '').strip() if agent and (r := run(p)).returncode == 0 else ''


def summarize(gid, who='ai: file summaries', ask=None):
    """Let a model summarise the files whose content has changed, cut to limits.summary. Returns how many were updated."""
    lim, done = goals.read(gid)['goal']['limits']['summary'], {}
    for e in manifest(gid)['files']:
        if e.get('summary_hash') == e['sha256'] or e.get('available') is False:
            continue
        ask = ask or _ask(gid)
        text = ask(f'Summarize this file in at most {lim // 2} words: what it is and what it says. Plain text only.\n\nFile: {e["name"]}\n\n'
                   + read_original(gid, e['id'], SRC_CHARS * 4)['text'][:SRC_CHARS])
        while text and goals.tokens(text) > lim:
            text = text[:int(len(text) * 0.8)]
        if text:
            done[e['id'], e['sha256']] = text

    def put():                                          # the models took a while: into the list as it is now
        m, n = manifest(gid), 0
        for e in m['files']:
            if text := done.get((e['id'], e['sha256'])):
                e.update(summary=text, summary_hash=e['sha256'])
                n += 1
        if n:
            _save(gid, m, who, f'summarize {n} files')
        return n
    return goals._serial(put)()

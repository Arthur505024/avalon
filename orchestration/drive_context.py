#!/usr/bin/env python3
"""Builds avalon/context on Google Drive: five background files, the code in parts (git HEAD only) and code-index, from what drive.json allows.
A hit of the fixed veto list stops the run; only a document that a wildcard finds is left out alone, and the pack names it. A file with a hit
of secretscan, or without a change, is not sent. Commands: build --dry-run | push"""
import datetime, fcntl, fnmatch, glob, hashlib, json, os, re, shutil, subprocess, sys, tempfile, time

import drive, secretscan
import paths

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = paths.STATE
BOARD, INCIDENTS = f'{STATE}/quest-board.json', f'{STATE}/incidents.json'   # the only two state files allowed from outside core
DRIVE_DIR = f'{STATE}/drive'
OUT_DIR, STATE_FILE = f'{DRIVE_DIR}/context', f'{DRIVE_DIR}/context-state.json'
OFF_FILE, STALE_H = f'{STATE}/drive.off', 26        # the same switch as in drive_jobs; hours without a complete upload before health() fails
NAMES, STAMP = ('system', 'decisions', 'memory', 'live', 'specs'), '產生時間:'
VETO_PARTS = ('skills/vault/', 'credentials', 'token', '.env') + tuple(n.lower() for n in [paths.get('TRADING_BOT')] if n)
VETO_DIRS, VETO_EXT = ('log', 'logs'), ('.py', '.sh', '.js', '.mjs')
CLOSED = ('resolved', 'fixed', 'ignored', 'verified_fixed')     # as heal.CLOSED
TZ = datetime.timezone(datetime.timedelta(hours=8))


class Vetoed(Exception): pass  # noqa: E701


def _deny(rel, code=False):     # .py and .sh only for the code parts
    parts = rel.lower().split('/')
    if (rel.startswith('/') or '..' in parts or any(p in rel.lower() for p in VETO_PARTS)
            or any(d in VETO_DIRS for d in parts) or (os.path.splitext(rel.lower())[1] in VETO_EXT and not code)):
        raise Vetoed(f'denied: {rel}')


def _read(path):
    real, core = os.path.realpath(path), os.path.realpath(CORE)
    if real not in (os.path.realpath(BOARD), os.path.realpath(INCIDENTS)):
        _deny(os.path.relpath(real, core))      # outside core this begins with ../
    with open(real, encoding='utf-8') as f:
        return f.read()


def _json(path, default):
    try:
        return json.loads(_read(path))
    except (OSError, ValueError):
        return default


def _expand(pats, exclude, left_out):
    """Files for the patterns. A denied path that is named in the settings stops the run. One that only a wildcard finds goes to left_out:
    a new document with an unlucky name must not stop the whole pack."""
    out = []
    for pat in pats:
        _deny(pat)          # listed in the settings = stop, even if there is no such file
        for r in (os.path.relpath(p, CORE) for p in sorted(glob.glob(os.path.join(CORE, pat))) if os.path.isfile(p)):
            if r in out or r in left_out or any(fnmatch.fnmatchcase(r, e) for e in exclude):
                continue
            try:
                _deny(r)
                _deny(os.path.relpath(os.path.realpath(os.path.join(CORE, r)), os.path.realpath(CORE)))     # a link: where it leads counts too
            except Vetoed:
                if not glob.has_magic(pat):
                    raise
                left_out.append(r)
            else:
                out.append(r)
    return out


def _files(rels, fn=str.strip):
    return '\n\n'.join(f'## {r}\n\n{fn(_read(os.path.join(CORE, r)))}' for r in rels)


def _summary(text, limit=300):      # first heading and first paragraph
    m = re.search(r'^(#.*)\n+((?:[^#\n].*\n?)+)', text, re.M)
    return (m.group(1) + '\n' + ' '.join(m.group(2).split()) if m else text.strip())[:limit]


def _line(v):
    return ' '.join(str(v.get('text') if isinstance(v, dict) else v or '').split())


def _ts(t):
    return datetime.datetime.fromtimestamp(t, TZ).isoformat(timespec='minutes')


LIVE_SRC = (paths.short(BOARD), 'backlog/tasks.json', 'decide.outlook()', paths.short(INCIDENTS))   # labels, ~/... by default
# Exclusions are also compared with the label in the default state folder and with <STATE>/..., so that they still work after the folder has moved
LIVE_ALIAS = {s: {s} | ({f'{paths.DEFAULTS["STATE"]}/{os.path.basename(s)}', f'<STATE>/{os.path.basename(s)}'} if s.endswith('.json')
                        and s != 'backlog/tasks.json' else set()) for s in LIVE_SRC}


def _live(now, exclude=()):
    """(text, sources really used). A source in live_exclude is neither read nor written."""
    use = [s for s in LIVE_SRC if not any(fnmatch.fnmatchcase(a, e) for a in LIVE_ALIAS[s] for e in exclude)]
    board = _json(BOARD, {}) if LIVE_SRC[0] in use else {}
    lanes = board.get('lanes') or {}
    tasks = {t.get('id'): t for t in (_json(os.path.join(CORE, 'backlog/tasks.json'), {}).get('tasks') or [])} if LIVE_SRC[1] in use else {}
    out = [f'任務板更新於:{_ts(board["updated_at"]) if board.get("updated_at") else "讀不到"}'] if board else []
    for lane in ('queued', 'running', 'review', 'deploy', 'parked') if board else ():
        out.append(f'\n## {lane}({len(lanes.get(lane) or [])})')
        for c in lanes.get(lane) or []:
            b = (t := tasks.get(c.get('id')) or {}).get('brief') or {}
            out.append(f'- {c.get("id")} {c.get("title") or t.get("title")}|優先 {c.get("priority")}|難度 {c.get("grade")}')
            out += [f'  - {k}:{_line(b.get(f))}' for k, f in (('做什麼', 'what'), ('為什麼', 'why')) if b.get(f)]
            if lane == 'parked':
                out.append(f'  - 擱置原因:{_line(t.get("paused_reason")) or _line(c.get("reason")) or "未記錄"}')
    live = lanes.get('live') or []
    if board:
        out += [f'\n## live({len(live)})'] + [f'- {c.get("title")}' for c in live[:10]]
        out += [f'\n## dropped({len(lanes.get("dropped") or [])})']
    if LIVE_SRC[2] in use:
        out.append('\n## 額度')
        try:
            import decide
            out += [f'- {r.get("agent")}:週剩 {r.get("week_left")}%,{r.get("hours_to_reset")} 小時後重置,程度 {r.get("level")},'
                    f'5 小時視窗 {json.dumps(r.get("five_hour"), ensure_ascii=False)}' for r in decide.outlook(now)]
        except Exception as e:      # unreadable quota does not affect the rest
            out.append(f'- 讀不到({type(e).__name__})')
    if LIVE_SRC[3] not in use:
        return '\n'.join(out), use
    items = (_json(INCIDENTS, {}).get('items') or {}).values()
    keep = sorted((i for i in items if i.get('status') not in CLOSED or (i.get('last_seen') or 0) >= now - 7 * 86400),
                  key=lambda i: -(i.get('last_seen') or 0))
    out += ['\n## 事故(未結案或 7 天內)'] + ([
        f'- {i.get("title")}|{i.get("status")}|{i.get("count")} 次|最後 {_ts(i["last_seen"]) if i.get("last_seen") else "?"}'
        for i in keep] or ['- 沒有'])
    return '\n'.join(out), use


def _contents(now):
    c = drive.cfg()['context']
    body, notes = [], []
    blocks = re.split(r'^(?=## )', _read(os.path.join(CORE, c['handoff'])), flags=re.M)
    for pre in c['handoff_headings']:
        hit = next((b for b in blocks if b.startswith('## ' + pre)), None)
        body.append(hit.strip()) if hit else notes.append(f'HANDOFF 找不到標題:{pre}')
    left = {n: [] for n in NAMES}
    src = {n: _expand(c[n], c.get(f'{n}_exclude', []), left[n]) for n in ('system', 'decisions', 'memory', 'specs')}
    for rel in sorted(set(sum(left.values(), []))):
        drive._log('context-left-out', rel)
    live, src['live'] = _live(now, c.get('live_exclude', []))
    text = {'system': '\n\n'.join(body) + '\n\n' + _files(src['system']), 'decisions': _files(src['decisions']),
            'memory': _files(src['memory']), 'specs': _files(src['specs'], _summary), 'live': live}
    src['system'] = [c['handoff']] + src['system']
    return {n: f'# avalon 背景資料包:{n}\n{STAMP}{_ts(now)}\n來源:\n' + ''.join(f'- {s}\n' for s in src[n])
            + ''.join(f'註:{x}\n' for x in (notes if n == 'system' else []) + [f'沒收(檔名在否決清單):{r}' for r in left[n]])
            + '\n' + text[n].strip() + '\n' for n in NAMES}


def _git(*a):
    try:
        r = subprocess.run(['git', '-C', CORE, *a], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):    # no git: no code parts
        return None
    return r.stdout if r.returncode == 0 else None


def _glob_re(pat):     # * stays within a folder, ** crosses folders
    return re.compile(''.join('.*' if t == '**' else '[^/]*' if t == '*' else '[^/]' if t == '?' else re.escape(t)
                              for t in re.split(r'(\*\*|\*|\?)', pat)) + '$')


def context_names():
    return NAMES + ('code-index',) + tuple(f'code-{g}' for g in drive.cfg().get('code', {}).get('groups', {}))


def _numbered(text):
    """Every line as "number│indent│text without its indent"; a tab counts to 8, an empty line has indent 0."""
    out = []
    for n, l in enumerate(text.rstrip().split('\n'), 1):
        body = l.lstrip(' \t')
        ind = 0 if not body.strip() else sum(8 if c == '\t' else 1 for c in l[:len(l) - len(body)])
        out.append(f'{n:5d}│{ind:3d}│{body}')
    return '\n'.join(out)


def _pick(tracked, c):
    """Choose files of the commit by code.groups and code.exclude: {group: (sorted files, scripts with #!)}. A hit of the veto list stops the run."""
    excl, out = [_glob_re(e) for e in c.get('exclude', [])], {}
    for g, pats in c['groups'].items():
        rels, bang = [], set()
        for pat in pats:
            shebang = pat.startswith('shebang:')        # scripts without a suffix that begin with #!
            pat = pat.removeprefix('shebang:')
            _deny(pat, code=True)
            rx = _glob_re(pat)
            new = [f for f in tracked if rx.match(f) and f not in rels and not any(e.match(f) for e in excl)
                   and (not shebang or '.' not in os.path.basename(f))]
            rels += new
            bang |= set(new) if shebang else set()
        for rel in rels:
            _deny(rel, code=True)
        out[g] = (sorted(rels), bang)
    return out


def _code(now):
    """From git HEAD only; nothing when CORE is not the root of a repository. {code-<group>[-n]-<hash>: text, code-index: text}.
    The name has a hash of the content: same name = same content, so a new commit never overwrites parts that an old index points to."""
    c = drive.cfg().get('code') or {}
    top = _git('rev-parse', '--show-toplevel')
    sha = _git('rev-parse', '--verify', 'HEAD^{commit}')      # one commit for the whole run, even if another one comes
    if not c.get('groups') or not top or os.path.realpath(top.decode().strip()) != os.path.realpath(CORE) or not sha:
        return {}
    sha = sha.decode().strip()
    head, limit = _git('rev-parse', '--short', sha).decode().strip(), c.get('max_bytes', 409600)
    tracked = [f for f in (_git('ls-tree', '-r', '-z', '--name-only', sha) or b'').decode().split('\0') if f]   # not the index
    stamp = f'{STAMP}{_ts(now)}\n'      # no HEAD in a part: unchanged ones keep their name over commits
    out, index = {}, []
    for g, (rels, bang) in _pick(tracked, c).items():
        secs, skipped = [], []
        for rel in rels:
            raw = _git('show', f'{sha}:{rel}')
            if raw is None:
                continue
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:      # text files only
                continue
            if '\0' in text or (rel in bang and not raw.startswith(b'#!')):
                continue
            meta = (_git('log', '-1', '--format=%cd %h', '--date=format:%Y-%m-%d', sha, '--', rel) or b'').decode().strip()
            fence = '`' * max(3, 1 + max((len(m) for m in re.findall(r'`+', text)), default=0))
            secs.append((rel, f'## {rel}({meta})\n\n{fence}\n{_numbered(text)}\n{fence}\n'))

        def page(part):
            note = ''.join(f'- 略過(單檔超過 {limit} bytes):{r}\n' for r in skipped)
            return (f'# avalon 程式碼:{g}\n{stamp}檔案:\n' + ''.join(f'- {r}\n' for r, _ in part)
                    + (f'註:\n{note}' if note else '') + '\n' + '\n'.join(t for _, t in part))
        skipped += [r for r, t in secs if len(page([(r, t)]).encode()) > limit]
        parts = [[]]
        for r, t in secs:
            if r in skipped:
                continue
            if parts[-1] and len(page(parts[-1] + [(r, t)]).encode()) > limit:
                parts.append([])
            parts[-1].append((r, t))
        if not secs:
            continue
        for i, p in enumerate(parts, 1):
            text = page(p)
            name = f'code-{g}' + (f'-{i}' if len(parts) > 1 else '') + f'-{_hash(text)[:12]}'
            out[name] = text
            index.append((name, len(text.encode())))
    out['code-index'] = (f'# avalon 程式碼索引\n{stamp}HEAD:{head}\n\n只讀這份索引列出的分段;雲端上不在索引裡的 code-*.md 是舊的'
                         '(傳輸不刪檔,舊分段可能還在)。分段檔名結尾是內容指紋,同名檔內容不會換,所以索引列出的分段一定是同一個提交。'
                         '索引列出的分段有任何一份找不到或讀不到,就當作讀不到程式碼。\n\n'
                         '分段內每行格式:行號│縮排空白數│內容(內容已去掉行首空白,tab 以 8 格計,空行縮排為 0),例:`  806│  8│if x:`。'
                         '判斷 Python 的區塊結構(哪一行在哪個 if / def 底下)一律以縮排欄為準;'
                         '審查結論若依賴縮排,要寫出相關的行號與縮排數。\n\n' + ''.join(f'- {n}.md|{b} bytes|HEAD {head}\n' for n, b in index))
    return out


def _hash(text):
    return hashlib.sha256('\n'.join(l for l in text.splitlines() if not l.startswith(STAMP)).encode()).hexdigest()


def _write(path, text):     # in one step: a reader never sees half a file
    tmp = f'{path}.{os.getpid()}.tmp'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def build(out_dir=None, now=None):
    """Write the files and code parts to out_dir (700/600): {ok, vetoed, files: {name: {bytes, sha256, hits}}, blocked}. Vetoed: nothing."""
    out_dir, now = out_dir or OUT_DIR, now or time.time()
    try:
        docs = _contents(now)
        docs.update(_code(now))
        import goals_files                      # goals: only those with drive_copy; not a word of the others
        if g := goals_files.drive_text():
            docs['goals'] = g
    except Vetoed as e:
        drive._log('context-veto', str(e))
        return {'ok': False, 'vetoed': str(e), 'files': {}, 'blocked': []}
    os.makedirs(out_dir, mode=0o700, exist_ok=True), os.chmod(out_dir, 0o700)
    files, blocked = {}, []
    for n, t in docs.items():
        hits = sorted({kind for _, kind in secretscan.scan_text(f'context/{n}.md', t)})
        blocked += [{'file': f'{n}.md', 'kind': k} for k in hits]
        _write(os.path.join(out_dir, f'{n}.md'), t)
        files[n] = {'bytes': len(t.encode()), 'sha256': _hash(t), 'hits': hits}
    return {'ok': True, 'vetoed': None, 'files': files, 'blocked': blocked}


def push(now=None):
    """Build and upload from a folder of its own, so that two runs do not mix files. The index goes last, when all parts are surely there."""
    now = now or time.time()
    os.makedirs(DRIVE_DIR, mode=0o700, exist_ok=True)
    run = tempfile.mkdtemp(prefix='context-run-', dir=DRIVE_DIR)
    try:
        return _push(now, run)
    finally:
        shutil.rmtree(run, ignore_errors=True)


def _state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        assert isinstance(st.get('hashes'), dict)
        return st
    except (OSError, ValueError, AttributeError, AssertionError):
        return {'hashes': {}}


def _good_at(st):
    """Time of the last round after which the cloud had everything, or None. A record from before this check has no good_at and did not note
    failed uploads: its round counts when nothing was refused and every file of the local copy has the hash of what was uploaded."""
    last = st.get('last') or {}
    if 'good_at' in last:
        return last['good_at']
    if last.get('vetoed') or last.get('blocked') or last.get('oversize'):
        return None
    try:
        names = [n for n in os.listdir(OUT_DIR) if n.endswith('.md')]
        for n in names:
            with open(os.path.join(OUT_DIR, n), encoding='utf-8') as f:
                if st['hashes'].get(n[:-3]) != _hash(f.read()):
                    return None
        return int(datetime.datetime.fromisoformat(last['ts']).timestamp()) if names else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _push(now, run):
    r = build(run, now)
    st = _state()
    good, sent = _good_at(st), {}
    last = {'ts': _ts(now), 'vetoed': r['vetoed'], 'blocked': r['blocked'], 'pushed': [], 'oversize': [], 'failed': [], 'good_at': good}
    if r['blocked']:
        drive._log('context-blocked', ' '.join(f'{b["file"]}:{b["kind"]}' for b in r['blocked']))
    cfg, synced = drive.cfg(), True     # the index only when all parts of this run are in the cloud
    for n, f in sorted(r['files'].items(), key=lambda x: x[0] == 'code-index') if not r['blocked'] else ():
        code = n.startswith('code-')
        if n == 'code-index' and not synced:
            drive._log('context-index-held', 'code parts not all synced')
        elif f['bytes'] > (cfg.get('code') or {} if code else cfg['context']).get('max_bytes', 409600):
            last['oversize'].append(f'{n}.md')
            drive._log('context-oversize', f'{n}.md {f["bytes"]}')
            synced = synced and not code
        elif st['hashes'].get(n) == f['sha256']:
            pass
        elif drive.push(os.path.join(run, f'{n}.md'), f'context/{n}.md'):
            sent[n] = f['sha256']
            last['pushed'].append(f'{n}.md')
        else:
            last['failed'].append(f'{n}.md')
            synced = synced and not code
    if r['ok'] and not (r['blocked'] or last['failed'] or last['oversize']):
        last['good_at'] = int(now)          # also when nothing had changed
    _save(last, sent, r)
    if r['ok']:
        os.makedirs(OUT_DIR, mode=0o700, exist_ok=True)
        for n in os.listdir(OUT_DIR):       # a local copy of this run only, to look at
            if n.startswith('code-') and n[:-3] not in r['files']:
                os.remove(os.path.join(OUT_DIR, n))
        for n in r['files']:
            os.replace(os.path.join(run, f'{n}.md'), os.path.join(OUT_DIR, f'{n}.md'))
    return dict(r, pushed=last['pushed'], oversize=last['oversize'])


def _save(last, sent, r):
    """Add this round to the record as it is now: another run may have written it since this one began, and its success must stay."""
    with open(STATE_FILE + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = _state()
        last['good_at'] = max(last['good_at'] or 0, (st.get('last') or {}).get('good_at') or 0) or None
        st['last'] = last
        st['hashes'].update(sent)
        if r['ok'] and not r['blocked']:    # forget the parts of old commits
            st['hashes'] = {k: v for k, v in st['hashes'].items() if not k.startswith('code-') or k in r['files']}
        _write(STATE_FILE, json.dumps(st, ensure_ascii=False, indent=1))


def health(now=None):
    """(ok, one sentence) for checks.py: is the pack in the cloud current? Passes when Drive is switched off or was never set up."""
    now = now or time.time()
    if os.path.exists(OFF_FILE):
        return True, 'Drive upload is switched off'
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        last, good = st['last'], _good_at(st)
        last.get('ts')
    except FileNotFoundError:
        return True, 'Drive upload is not used here'
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False, 'the record of the last Drive upload is unreadable'
    if good and now - good <= STALE_H * 3600:
        return True, f'last complete upload {(now - good) / 3600:.0f} h ago'
    up, reason = drive.available()
    if not good and not up and reason.endswith(('not installed', 'not configured')):
        return True, f'Drive is not set up here ({reason})'
    blocked = ', '.join(f'{b["file"]} ({b["kind"]})' for b in last.get('blocked') or [])
    why = (f'Drive unavailable: {reason}' if not up else last.get('vetoed') or (f'blocked by the secret scan: {blocked}' if blocked else '')
           or next((f'{text}: {", ".join(last[k])}' for k, text in (('failed', 'upload fails'), ('oversize', 'too large')) if last.get(k)), '')
           or f'no round has finished since {last.get("ts")}')
    return False, (f'last complete upload {(now - good) / 3600:.0f} h ago' if good else 'no complete upload on record') + f'; {why}'


if __name__ == '__main__':
    if sys.argv[1:] == ['build', '--dry-run']:
        with tempfile.TemporaryDirectory() as d:
            r = build(d)
        print('vetoed: ' + r['vetoed'] if r['vetoed'] else '\n'.join(
            f'{n}.md {f["bytes"]}B {f["sha256"][:12]} {",".join(f["hits"]) or "clean"}' for n, f in r['files'].items()))
    elif sys.argv[1:] == ['push']:
        print(json.dumps({k: v for k, v in push().items() if k != 'files'}, ensure_ascii=False))
    else:
        print('usage: drive_context.py build --dry-run | push')
        sys.exit(2)

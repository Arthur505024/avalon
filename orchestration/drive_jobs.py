#!/usr/bin/env python3
"""avalon/jobs and results on Google Drive: write work orders for the Gemini web app and take in the replies as data.
A reply is only stored and hashed, and its card gets a pointer (drive_results); the text never reaches a shell, a model or eval.
Commands: new research --question-file F --context system,live [--card ID] | poll | list | tick"""
import argparse, contextlib, datetime, fcntl, hashlib, importlib, json, os, re, sys, time

import drive, drive_context, secretscan, spend_origin
import paths

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKLOG = f'{CORE}/backlog/tasks.json'
DRIVE_DIR = f'{paths.STATE}/drive'
JOBS_DIR, RESULTS_DIR = f'{DRIVE_DIR}/jobs', f'{DRIVE_DIR}/results'
LEDGER, SEEN = f'{DRIVE_DIR}/jobs.json', f'{DRIVE_DIR}/results-seen.json'
TYPES, EXPIRE_DAYS = ('research', 'model_weekly'), 14
ID_RE = re.compile(r'r-\d{8}-[0-9a-f]{6}|mw-\d{4}-W\d{2}')
HANDLERS = {'model_weekly': lambda jid: __import__('drive_model_weekly').process(jid)}    # type -> what to do with a result
OFF_FILE = f'{paths.STATE}/drive.off'
CODE_MISSING = ('找不到 code-index.md,或索引列出的分段有任何一份找不到、讀不到時,這次先不要在 results 建立任何檔案'
                '(建了就算結案,不會再處理);下一輪再試。')
TZ, DEFAULT_REPLY = drive_context.TZ, 'markdown,結論先講,每個說法附來源連結;不知道就寫不知道。'


def _ts(t):
    return datetime.datetime.fromtimestamp(t, TZ).isoformat(timespec='seconds')


def _load(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(path, text, mode=0o600):
    """Temporary file, then rename. 0o644 for the work list, as all others write it."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f'{path}.{os.getpid()}.tmp'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)


def _save(path, obj, mode=0o600):
    _write(path, json.dumps(obj, ensure_ascii=False, indent=1) + '\n', mode)


@contextlib.contextmanager
def _locked():
    """Lock for jobs.json and results-seen, shared by new and poll."""
    os.makedirs(DRIVE_DIR, mode=0o700, exist_ok=True)
    with open(f'{DRIVE_DIR}/jobs.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _merge(jid, fields, only_open=True):
    """Read the ledger again under the lock and change this one entry. Not open any more (another poll was first): nothing changes, False."""
    with _locked():
        ledger = _load(LEDGER, {})
        if jid not in ledger or (only_open and ledger[jid].get('status') != 'open'):
            return False
        ledger[jid].update(fields)
        _save(LEDGER, ledger)
        return True


def _require_origin(jid, card, now, frm='drive'):
    ok, why = spend_origin.gate(frm, 'gemini', None, {'id': jid, 'request': card, 'parent': None, 'region': 'hub'}, now=now)
    if not ok:
        drive._log('job-refused', f'{jid} {why}')
        raise PermissionError(why)


def new(type, question, context, reply_format, card=None, now=None, frm='drive'):
    """Write and upload a work order; returns its id. A bad name: ValueError, nothing written. It looks like a secret: None, nothing written or
    sent. The spending gate says no (docs/spend-origins.md): one log line, nothing written or sent, PermissionError(reason)."""
    now = now or time.time()
    context = [c.strip() for c in (context.split(',') if isinstance(context, str) else context) if c.strip()]
    bad = [c for c in context if c not in drive_context.context_names()]
    if type not in TYPES or bad or not context or not str(question).strip():
        raise ValueError(f'bad type/context or empty question: {type!r} {bad}')
    d = datetime.datetime.fromtimestamp(now, TZ)
    jid = f'r-{d:%Y%m%d}-{os.urandom(3).hex()}' if type == 'research' else 'mw-%d-W%02d' % d.isocalendar()[:2]
    text = (f'---\nid: {jid}\ntype: {type}\ncreated: {_ts(now)}\ncontext: [{", ".join(context)}]\n'
            f'reply_file: results/{jid}.md\ncard: {card or "null"}\n---\n\n'
            f'## 問題\n\n{str(question).strip()}\n\n## 回覆格式\n\n{str(reply_format).strip()}\n'
            + (f'\n## 讀不到程式碼時\n\n{CODE_MISSING}\n' if any(c.startswith('code-') for c in context) else ''))
    hits = sorted({k for _, k in secretscan.scan_text(f'jobs/{jid}.md', text)})
    if hits:
        drive._log('job-blocked', f'{jid} {",".join(hits)}')
        return None
    with _locked():
        ledger = _load(LEDGER, {})
        if jid in ledger:
            raise ValueError(f'job exists: {jid}')
        _require_origin(jid, card, now, frm)
        _write(f'{JOBS_DIR}/{jid}.md', text)
        ledger[jid] = {'type': type, 'card': card, 'status': 'open', 'created': _ts(now),
                       'pushed': drive.push(f'{JOBS_DIR}/{jid}.md', f'jobs/{jid}.md')}
        _save(LEDGER, ledger)
    return jid


def _attach(card, ptr):
    """Add the pointer to drive_results of the card, under the lock of the work list. Once per job; no other field changes."""
    with open(f'{BACKLOG}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = _load(BACKLOG, {})
        t = next((t for t in data.get('tasks') or [] if t.get('id') == card), None)
        if t is None:
            drive._log('result-no-card', f'{ptr["job"]} {card}')
            return False
        if any(isinstance(r, dict) and r.get('job') == ptr['job'] for r in t.get('drive_results') or []):
            return True
        t.setdefault('drive_results', []).append(ptr)
        _save(BACKLOG, data, 0o644)
        return True


def _match(name, ledger):          # only <id>, <id>.md, <id>.txt, <id>.md.txt (as Google Docs exports it)
    jid = re.sub(r'(\.md\.txt|\.md|\.txt)$', '', name)
    return jid if ID_RE.fullmatch(jid) and jid in ledger else None


def _reject(jid, why, tmp=None):
    if tmp and os.path.exists(tmp):
        os.remove(tmp)
    if not _merge(jid, {'status': 'rejected', 'reason': why}):
        return False
    drive._log('result-rejected', f'{jid} {why}')
    return True


def _finish_pending():
    """The steps after a reply (pointer on the card, weekly processing), one after the other; each is taken out of pending when it is done.
    After an interruption the next poll goes on there. The pointer is not added twice, and processing writes the same proposal again."""
    for jid, j in _load(LEDGER, {}).items():
        if j.get('status') != 'answered' or not j.get('pending'):
            continue
        if 'attach' in j['pending']:
            dst = f'{RESULTS_DIR}/{jid}.md'
            _attach(j['card'], {'job': jid, 'path': dst, 'sha256': j.get('sha256'), 'bytes': j.get('bytes'), 'ts': j.get('answered')})
            _done(jid, 'attach')
        if 'process' in j['pending'] and j['type'] in HANDLERS:
            try:
                r = HANDLERS[j['type']](jid)
            except Exception as e:                      # the reply is stored even if this fails
                r = {'ok': False, 'reason': f'{type(e).__name__}: {e}'}
            _done(jid, 'process', processed={k: r.get(k) for k in ('ok', 'reason', 'proposal') if r.get(k) is not None})


def _done(jid, step, **fields):
    with _locked():
        ledger = _load(LEDGER, {})
        if jid in ledger:
            ledger[jid].update(fields, pending=[s for s in ledger[jid].get('pending') or [] if s != step])
            _save(LEDGER, ledger)


def poll(now=None):
    """Take in the replies in results/ that belong to a job. No cloud: {'ok': False}. The ledger is read and written under the lock, ls and pull
    run outside it. Before writing, read it again and change only our own entries: a work order that new has added meanwhile must stay."""
    now, c = now or time.time(), drive.cfg()
    out = {'ok': False, 'answered': [], 'rejected': [], 'expired': [], 'ignored': []}
    with _locked():
        ledger = _load(LEDGER, {})
        for jid, j in ledger.items():
            age = now - datetime.datetime.fromisoformat(j['created']).timestamp()
            if j.get('status') == 'open' and age > c.get('job_expire_days', EXPIRE_DAYS) * 86400:
                j['status'] = 'expired'
                out['expired'].append(jid)
        _save(LEDGER, ledger)
    _finish_pending()                   # unfinished steps of the last run, also without the cloud
    ents = drive.ls('results')
    if ents is False:
        return out
    out['ok'], seen, new_seen, limit = True, _load(SEEN, []), [], c['result_max_bytes']
    for jid, j in ledger.items():       # upload work orders that could not be sent before
        if j.get('status') != 'open' or j.get('pushed'):
            continue
        try:
            _require_origin(jid, j.get('card'), now)
        except PermissionError:
            continue
        if drive.push(f'{JOBS_DIR}/{jid}.md', f'jobs/{jid}.md'):
            _merge(jid, {'pushed': True})
    def ignore(name):
        if name not in seen and name not in new_seen:
            new_seen.append(name)
            drive._log('result-ignored', json.dumps(name, ensure_ascii=False))
        out['ignored'].append(name)

    def rejected(jid, name, why, tmp=None):         # another poll closed it first: ignore this file (returns its name)
        if _reject(jid, why, tmp):
            ledger[jid]['status'] = 'rejected'
            out['rejected'].append(jid)
        else:
            ignore(name)
    for e in ents:                      # first come, first served per id; later ones of this run are ignored
        name, jid = str(e.get('name')), _match(str(e.get('name')), ledger)
        if not jid or ledger[jid].get('status') != 'open':
            ignore(name)
            continue
        if (e.get('size') or 0) > limit:       # -1 or missing (Google Docs): check after the download
            rejected(jid, name, f'ls size {e.get("size")} > {limit}')
            continue
        os.makedirs(RESULTS_DIR, mode=0o700, exist_ok=True)
        tmp = f'{RESULTS_DIR}/.incoming-{jid}.{os.getpid()}.{os.urandom(3).hex()}'      # two polls must not overwrite each other
        if not drive.pull(f'results/{name}', tmp):
            continue                                    # a passing failure: next time
        with open(tmp, 'rb') as f:
            body = f.read()
        why = f'actual size {len(body)} > {limit}' if len(body) > limit else None
        try:
            body.decode('utf-8')
        except UnicodeDecodeError:
            why = why or 'not utf-8'
        if why:
            rejected(jid, name, why, tmp)
            continue
        dst, sha = f'{RESULTS_DIR}/{jid}.md', hashlib.sha256(body).hexdigest()
        os.chmod(tmp, 0o600)
        with _locked():                                 # read again: another poll may have been first
            cur = _load(LEDGER, {})
            if jid not in cur or cur[jid].get('status') != 'open':
                os.remove(tmp)
                ledger[jid]['status'] = (cur.get(jid) or {}).get('status', 'gone')
                ignore(name)
                continue
            os.replace(tmp, dst)
            # pending: steps still to do. After an interruption (for example a timeout) the next run does them
            cur[jid].update(status='answered', sha256=sha, bytes=len(body), answered=_ts(now), source=name,
                            pending=(['attach'] if cur[jid].get('card') else []) + (['process'] if cur[jid]['type'] in HANDLERS else []))
            _save(LEDGER, cur)
        ledger[jid]['status'] = 'answered'
        drive._log('result', f'{jid} {len(body)}B')
        out['answered'].append(jid)
    _finish_pending()
    with _locked():
        cur = _load(SEEN, [])
        _save(SEEN, cur + [n for n in new_seen if n not in cur])
    return out


def tick(now=None):
    """Hourly: background files, then replies; on Mondays (Taipei) the weekly work order about models. Quiet when switched off or offline."""
    now = now or time.time()
    if os.path.exists(OFF_FILE) or not drive.available()[0]:
        return {'ran': False}
    drive_context.push(now)
    poll(now)
    mw = None
    if datetime.datetime.fromtimestamp(now, TZ).weekday() == 0:
        try:
            mw = importlib.import_module('drive_model_weekly').create(now)
        except ModuleNotFoundError as e:                # 公開版沒有每週模型工作單:其他兩步照常
            if e.name != 'drive_model_weekly':          # 模組在、它要用的東西缺了:照樣報錯
                raise
        except PermissionError as e:                    # the spending gate said no; it is in drive.log
            mw = {'refused': str(e)}
    return {'ran': True, 'mw': mw}


def main(argv):
    ap = argparse.ArgumentParser(prog='drive_jobs.py')
    ap.add_argument('cmd', choices=('new', 'poll', 'list', 'tick'))
    ap.add_argument('type', nargs='?', choices=TYPES)
    for f in ('--question-file', '--context', '--card', '--reply-format'):
        ap.add_argument(f, default=DEFAULT_REPLY if f == '--reply-format' else None)
    ap.add_argument('--from', dest='frm', default='hub', help='誰開的(花費來源閘門;對話中的 agent 名)')
    a = ap.parse_args(argv)
    if a.cmd == 'new' and not (a.type and a.question_file and a.context):
        ap.error('new needs TYPE --question-file F --context a,b')
    if a.cmd == 'new':
        with open(a.question_file, encoding='utf-8') as f:
            try:
                print(new(a.type, f.read(), a.context, a.reply_format, a.card, frm=a.frm) or 'blocked: looks like a secret (see drive.log)')
            except PermissionError as e:
                sys.exit(str(e))
    elif a.cmd == 'tick':
        r = tick()
        if r.get('ran'):                    # did not run: no line in the journal every hour
            print(json.dumps(r, ensure_ascii=False))
    elif a.cmd == 'poll':
        print(json.dumps(poll(), ensure_ascii=False))
    else:
        for jid, j in sorted(_load(LEDGER, {}).items()):
            print(f'{jid} {j.get("status")} {j.get("created")} card={j.get("card")}')


if __name__ == '__main__':
    main(sys.argv[1:])

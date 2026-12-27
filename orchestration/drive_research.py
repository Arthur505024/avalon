#!/usr/bin/env python3
"""Inbox for research: takes only the 6-hourly summaries of an outside researcher from research/ and sorts their items (docs/drive-research.md).
The content is data, never instructions: no shell, no model, no eval, and secretscan before anything is written. It never opens a card.
Commands: tick | list"""
import fcntl, json, os, re, sys

import drive, drive_jobs, secretscan
import paths

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKLOG = f'{CORE}/backlog/tasks.json'
DIR = f'{paths.STATE}/drive/research'
SEEN = f'{DIR}/seen.json'
INDEX = f'{paths.STATE}/drive/research-index.jsonl'
OWNER = f'{paths.STATE}/research-owner.jsonl'
OFF_FILE = drive_jobs.OFF_FILE
NAME_RE = re.compile(r'^(?:(\d{8})-(\d{2})-)?.*?(?:每6小時整理|六小時整理)-?(.*?)(?:\.md\.txt|\.md|\.txt)?$')
SECTIONS = (('top3', '最值得知道的3件事'), ('confirmed', '已確認的發現'), ('cards', '可直接開卡'), ('owner', '需要主人決定'), ('owner', '需要Arthur決定'))     # the last: files written before 2026-12-25
CARD_STATUSES = ('todo', 'queued', 'paused', 'parked')       # queued or parked; finished and reviewed cards get nothing
CARD_RE = re.compile(r'(?<![0-9A-Za-z])(?:[0-9a-f]{16}|[0-9a-f]{8})(?![0-9A-Za-z])')   # card ids have 8 or 16 digits
BULLET = re.compile(r'^\s*(?:[-*•]|\d+[.)、])\s+')
CTRL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


def parse_name(name):
    """File name -> (date YYYY-MM-DD or None, hour, title); None when it is not a 6-hourly summary."""
    m = NAME_RE.match(name or '')
    if not m or '/' in name:
        return None
    d, h, title = m.groups()
    return (f'{d[:4]}-{d[4:6]}-{d[6:]}' if d else None), h, (title or '').strip() or name


def _heading(line):
    s = line.strip()
    if s.startswith('#'):
        s = s.lstrip('#')
    elif not (s.startswith('**') and s.endswith('**') and len(s) > 4):
        return None
    s = re.sub(r'[\s*:：]', '', s)
    for key, label in SECTIONS:
        if label in s:
            return key
    return 'other:' + s[:40]


def split(text):
    """[(section, text of the item)], without the text before the first heading. One entry per list item, or per paragraph without a list."""
    out, sec, cur = [], None, []

    def flush():
        t = '\n'.join(cur).strip()
        if sec and t:
            out.append((sec, CTRL.sub('', t)[:2000]))
        cur.clear()
    for line in text.splitlines():
        k = _heading(line)
        if k:
            flush()
            sec = k
        elif BULLET.match(line) or not line.strip():
            flush()
            if line.strip():
                cur.append(BULLET.sub('', line).strip())
        else:
            cur.append(line.strip())
    flush()
    return out


def _jsonl_keys(path):
    try:
        with open(path, encoding='utf-8') as f:
            return {json.loads(l).get('key') for l in f if l.strip()}
    except (OSError, ValueError):
        return set()


def _append(path, rows):
    """Check for doubles and add, under one lock: two ticks may handle the same file."""
    if not rows:
        return 0
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        keys = _jsonl_keys(path)
        rows = [r for r in rows if r['key'] not in keys]
        if not rows:
            return 0
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), 'a', encoding='utf-8') as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + '\n' for r in rows)
        return len(rows)


def _save_keep_mode(path, obj):
    """Temporary file, then rename; the new file gets the mode of the old one, whatever the umask is."""
    mode, tmp = os.stat(path).st_mode & 0o777, f'{path}.{os.getpid()}.research.tmp'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as f:
        os.fchmod(f.fileno(), mode)
        f.write(json.dumps(obj, ensure_ascii=False, indent=1) + '\n')
    os.replace(tmp, path)


def redact(text):
    """Replace everything secretscan would find by a mask, before the full text is stored."""
    for _, pat in secretscan.PATTERNS:
        text = re.sub(pat, lambda m: m.group(0) if secretscan.PLACEHOLDER.search(m.group(0)) else '[已遮蔽]', text)
    return text


def _prepend(pointers):
    """Put pointers at the top of the notes of cards, under the lock, each line once. Changes only note. Returns the number of lines."""
    if not pointers:
        return 0
    n = 0
    with open(f'{BACKLOG}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = drive_jobs._load(BACKLOG, {})
        tasks = {t.get('id'): t for t in data.get('tasks') or [] if isinstance(t, dict)}
        for card, line in pointers:
            t = tasks.get(card)
            if t is None or t.get('status') not in CARD_STATUSES or line in (t.get('note') or ''):
                continue
            t['note'] = line + ('\n' + t['note'] if t.get('note') else '')
            n += 1
        n and _save_keep_mode(BACKLOG, data)
    return n


def route(name, text, local):
    """Sort one summary. Each step can be repeated without doubles. Returns counts per destination."""
    date, hour, title = parse_name(name)
    when = f'{date} {hour}時' if date and hour else (date or '')
    pointers, owner, index, secret = [], [], [], 0
    cards = {t.get('id') for t in drive_jobs._load(BACKLOG, {}).get('tasks') or [] if isinstance(t, dict) and t.get('status') in CARD_STATUSES}
    for i, (sec, item) in enumerate(split(text)):
        if secretscan.scan_text(f'research/{name}', item):
            secret += 1
            drive._log('research-secret', json.dumps(f'{name}#{i}', ensure_ascii=False))
            continue
        row = {'key': f'{name}#{i}', 'date': date, 'title': title, 'section': sec, 'text': item, 'source': local}
        named = sorted({c for c in CARD_RE.findall(item) if c in cards})
        if named:
            snippet = re.sub(r'\s+', ' ', item)[:80]
            pointers += [(c, f'[研究 {when}] {title}／{sec}:{snippet}(全文 {local})') for c in named]
        if sec == 'owner':                               # a decision goes to the owner's list, even if it names a card
            owner.append(row)
        elif not named:
            index.append(row)
    return {'cards': _prepend(pointers), 'owner': _append(OWNER, owner), 'index': _append(INDEX, index), 'secret': secret}


def tick():
    """Take in new 6-hourly summaries and sort them. Switched off or no cloud: {'ran': False}. Opens no card and deletes nothing in the cloud."""
    if os.path.exists(OFF_FILE) or not drive.available()[0]:
        return {'ran': False}
    if (ents := drive.ls('research')) is False:
        return {'ran': False}
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    with open(f'{DIR}/tick.lock', 'a') as lk:            # one tick at a time; seen is read under the lock
        fcntl.flock(lk, fcntl.LOCK_EX)
        return _tick(ents)


def _tick(ents):
    seen, out = drive_jobs._load(SEEN, []), {'ran': True, 'files': [], 'cards': 0, 'owner': 0, 'index': 0, 'secret': 0}
    for e in ents:
        name = str(e.get('name'))
        if name in seen or not parse_name(name):
            continue
        local = f'{DIR}/{re.sub(r"[^0-9A-Za-z一-鿿._-]", "_", name)[:120]}'
        tmp = f'{local}.{os.getpid()}.part'
        if not drive.pull(f'research/{name}', tmp):
            continue                                     # a passing failure, or too large: next time
        text = open(tmp, 'rb').read().decode('utf-8', 'replace')     # bytes that are not UTF-8 become �: still only data
        safe = redact(text)                              # the stored text has no secrets either
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_TRUNC), 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(safe if not secretscan.scan_text('research', safe) else '[已遮蔽:整份含疑似機密]\n')
        os.replace(tmp, local)
        r = route(name, text, local)
        for k in ('cards', 'owner', 'index', 'secret'):
            out[k] += r[k]
        out['files'].append(name)
        seen.append(name)                                # seen only when sorted; an interrupted run is repeated
        drive_jobs._save(SEEN, seen)
        drive._log('research', json.dumps(name, ensure_ascii=False) + f' {r}')
    return out


def main(argv):
    if argv == ['tick']:
        r = tick()
        if r.get('ran'):
            print(json.dumps(r, ensure_ascii=False))
    elif argv == ['list']:
        print('\n'.join(drive_jobs._load(SEEN, [])))
    else:
        print('usage: drive_research.py tick | list')
        sys.exit(2)


if __name__ == '__main__':
    main(sys.argv[1:])

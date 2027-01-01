"""Goal talk background: a fixed five-block template, plus a check that decided entries never change;
and talk sessions (start, list, read, send): load the goal within limits.per_talk, record who and why; only send calls a model. A background is a dict:
  decided: list of (title, text)   the owner's words, kept byte for byte
  not_doing / state / questions / discussion: str   free text (no surrounding blank lines)
Template and rules: docs/settings/goals.md#background-template
"""
import contextlib, datetime, json, os, re, threading, time, uuid

import paths
from jsonio import rjson

HEADERS = (('decided', '## Decided'), ('not_doing', '## Not doing'), ('state', '## Current state'),
           ('questions', '## Open questions'), ('discussion', '## Short discussion'))
_FREE = [k for k, _ in HEADERS[1:]]
_HEAD_ALT = '|'.join(re.escape(h) for _, h in HEADERS)
_ESC_RE = re.compile(r'^\\*(?:%s)$' % _HEAD_ALT, re.M)
_UNESC_RE = re.compile(r'^\\+(?:%s)$' % _HEAD_ALT, re.M)
_ESC_MARK = '<!-- header lines escaped -->\n'    # leads text whose header-like lines carry an added backslash
_ENTRY = re.compile(r'### ([^\n]*) \[(\d+)\]\n')


def empty():
    return {'decided': [], 'not_doing': '', 'state': '', 'questions': '', 'discussion': ''}


def render_background(blocks):
    """Blocks dict -> text. Raises ValueError for a title with a newline. If any free-text line equals a block header
    (with or without leading backslashes), the text starts with _ESC_MARK and every such line gets one more leading
    backslash; parse_background removes it only under the mark, so older text without the mark reads back unchanged."""
    esc = any(_ESC_RE.search(blocks.get(k, '')) for k in _FREE)
    out = [(_ESC_MARK if esc else '') + HEADERS[0][1] + '\n']
    for title, text in blocks.get('decided', []):
        if '\n' in title:
            raise ValueError('decided title must be one line')
        out.append('### %s [%d]\n%s\n' % (title, len(text), text))
    for key, head in HEADERS[1:]:
        body = blocks.get(key, '')
        out.append('%s\n%s\n' % (head, _ESC_RE.sub(lambda m: '\\' + m.group(0), body) if esc else body))
    return ''.join(out)


def parse_background(text):
    """Text -> blocks dict. Text that does not follow the template is one short-discussion block."""
    got = _parse(text)
    if got is not None:
        return got
    b = empty()
    b['discussion'] = text
    return b


def _parse(text):
    esc = text.startswith(_ESC_MARK)
    if esc:
        text = text[len(_ESC_MARK):]
    unesc = (lambda t: _UNESC_RE.sub(lambda m: m.group(0)[1:], t)) if esc else (lambda t: t)
    head = HEADERS[0][1] + '\n'
    if not text.startswith(head):
        return None
    pos, entries = len(head), []
    while True:
        m = _ENTRY.match(text, pos)
        if not m:
            break
        start, n = m.end(), int(m.group(2))
        end = start + n
        if text[end:end + 1] != '\n':
            return None
        entries.append((m.group(1), text[start:end]))
        pos = end + 1
    b = empty()
    b['decided'] = entries
    for i, key in enumerate(_FREE):
        h = HEADERS[i + 1][1] + '\n'
        if not text.startswith(h, pos):
            return None
        pos += len(h)
        if i + 1 < len(_FREE):
            nxt = text.find('\n' + HEADERS[i + 2][1] + '\n', pos)
            if nxt < 0:
                return None
            b[key] = unesc(text[pos:nxt])
            pos = nxt + 1
        else:
            if not text.endswith('\n'):
                return None
            b[key] = unesc(text[pos:-1])
    return b


def check_decided(before, after):
    """Differences between the decided entries of two backgrounds (dicts or text); [] only if all of before's are
    byte-identical, in the same order. Entries added after the old ones are not differences."""
    b = (parse_background(before) if isinstance(before, str) else before).get('decided', [])
    a = (parse_background(after) if isinstance(after, str) else after).get('decided', [])
    titles = [t for t, _ in a]
    diffs = []
    for i, (title, text) in enumerate(b):
        if title not in titles:
            diffs.append('removed: %s' % title)
        elif i >= len(a) or a[i][0] != title:
            diffs.append('reordered: %s' % title)
        elif a[i][1] != text:
            diffs.append('changed: %s' % title)
    return diffs


# ---------- Talk sessions: POST loads the goal within limits.per_talk and records a session; no model call here ----------
PARTS = ('open_questions', 'background', 'memory', 'file_list', 'progress')    # loaded in this order, open questions first


def _progress_text(p):
    lines = ['%d/%d milestones done, %d quests waiting' % (p['done'], p['total'], p['waiting'])]
    lines += ['- %s: %s (%d quests)' % (m['name'], m['state'], len(m['cards'])) for m in p['milestones']]
    return '\n'.join(lines)


def load(gid, backlog_path=None, runs=None):
    """{part: text} in PARTS order, read fresh from the goal; KeyError for a missing goal."""
    import goals, goals_files
    mem = goals.read(gid)['memory']
    bg = parse_background(mem['background'])
    rest = mem['background'] if not bg['questions'] else render_background(dict(bg, questions=''))
    entries = ['%s: %s — %s' % (k, e['title'], e['words']) for k in ('decided', 'not_doing') for e in mem.get(k, [])]
    entries += ['summary: %s — %s' % (s['topic'], s['text']) for s in mem['summaries']]
    return {'open_questions': bg['questions'], 'background': rest, 'memory': '\n'.join(entries),
            'file_list': goals_files.file_list(gid), 'progress': _progress_text(goals.progress(gid, backlog_path, runs))}


def _talks(gid):
    import goals
    if goals.milestones_of(gid) is None:
        raise KeyError(gid)
    return os.path.join(goals._dir(gid), 'talks')


def _load_within(gid, backlog_path=None, runs=None):
    """Load the goal fresh -> (loaded, tokens, limit, parts); over the current limits.per_talk -> SettingsError naming the biggest part."""
    import config_store as cs, goals
    limit = goals.read(gid)['goal']['limits']['per_talk']
    loaded = load(gid, backlog_path, runs)
    total = goals.tokens('\n\n'.join(loaded[k] for k in PARTS if loaded[k]))
    parts = {k: goals.tokens(loaded[k]) for k in PARTS}
    if total > limit:
        big = max(PARTS, key=lambda k: parts[k])
        raise cs.SettingsError(f'{gid}/talks', goals._err(
            f'loaded.{big}', f'the talk would load {total} tokens, over limits.per_talk = {limit}',
            f'cut {total - limit} tokens from {big} ({parts[big]} tokens, the largest part) or raise limits.per_talk'))
    return loaded, total, limit, parts


def start(gid, who, why=None, backlog_path=None, runs=None, now=None):
    """Load the goal and record a session at <PRIVATE>/goals/<id>/talks/<sid>.json (one commit "<who>: <why>").
    Over limits.per_talk -> SettingsError naming the biggest part; no session is written."""
    import goals
    return goals._serial(_start)(gid, who, why, backlog_path, runs, now)


def _start(gid, who, why, backlog_path, runs, now):
    """Runs under the lock of the goals: the first talk also changes goal.json, and a settings change at the same moment must not undo that."""
    import config_store as cs, goals, schema_check, secretscan
    d = _talks(gid)
    why = why if isinstance(why, str) and why.strip() else 'start talk'
    with cs._lock():                    # limit, loaded parts, write and commit see one state: no goal write in between
        loaded, total, limit, parts = _load_within(gid, backlog_path, runs)
        goal = goals.read(gid)['goal']
        first = goal.get('conversation') == 'ready' and not (os.path.isdir(d) and any(n.endswith('.json') for n in os.listdir(d)))
        at = datetime.datetime.fromtimestamp(now or time.time()).astimezone()
        sid = at.strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:6]
        rec = {'id': sid, 'goal': gid, 'started': at.isoformat(timespec='seconds'), 'by': who, 'why': why,
               'tokens': total, 'limit': limit, 'parts': parts, **({'first': True} if first else {})}
        errs = schema_check.validate(rec, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema')))
        if errs:
            raise cs.SettingsError(f'{gid}/talks/{sid}.json', errs)
        text = json.dumps(rec, ensure_ascii=False, indent=1) + '\n'
        if secretscan.scan_text(f'{sid}.json', text):
            raise ValueError('refusing to write the talk: looks like a secret')
        p = os.path.join(d, f'{sid}.json')
        os.makedirs(d, mode=0o700, exist_ok=True)
        with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
            f.write(text)
        gp, ps, undo = os.path.join(goals._dir(gid), 'goal.json'), [p], lambda: cs._restore(p, None)
        if first:                       # the goal has had its first talk, in the same commit: later talks are ordinary ones
            with open(gp, 'rb') as f:
                gold = f.read()
            cs._restore(gp, (json.dumps(dict(goal, conversation='talked'), ensure_ascii=False, indent=1) + '\n').encode())
            ps, undo = [p, gp], lambda: (cs._restore(p, None), cs._restore(gp, gold))
        cs._commit(paths.get('PRIVATE'), ps, f'{who}: {why}', undo=undo)
    return {'id': sid, 'loaded': loaded, 'tokens': total, 'limit': limit, 'first': first}


def list_talks(gid):
    """Earlier sessions of a goal, oldest first (record fields only; nothing is loaded). Read under the write lock,
    so a session whose commit is still running (and may be rolled back) is never listed."""
    import config_store as cs
    d = _talks(gid)
    with cs._lock():
        names = sorted(n for n in os.listdir(d) if n.endswith('.json')) if os.path.isdir(d) else []
        recs = [r for n in names if isinstance(r := rjson(os.path.join(d, n)), dict)]
    return [{k: v for k, v in r.items() if k not in ('messages', 'totals', 'waiting')} for r in recs]     # text, spend, waiting items: GET one talk


# ---------- Messages: the owner's line + the loaded goal + the session so far go to a model; the reply and totals are kept ----------
ZERO = {'tokens_in': 0, 'tokens_out': 0, 'cost': 0.0, 'unpriced': 0}     # cost = priced replies only; unpriced = replies without a price
_busy, _failed, _busy_lock = {}, {}, threading.Lock()                  # (goal, record) -> what waits on the model now, how the last run failed (one process: the site)
_decide_lock = threading.Lock()                                        # waiting items are decided one at a time


class Finished(Exception):          # the session has ended
    pass


class Busy(Exception):              # an earlier message still waits on the model; the next one must see its reply
    pass


@contextlib.contextmanager
def _hold(key, sid, kind, who, now, note=True, **more):
    """One model run at a time for a session, else Busy. While it runs, and after it failed, read_talk says so (`pending`, `failed`): the
    page that asked may have been reloaded or cut off since. note=False (the idle sweep keeps its own record): a failure is not kept here."""
    stamp = lambda: datetime.datetime.fromtimestamp(now or time.time()).astimezone().isoformat(timespec='seconds')  # noqa: E731
    with _busy_lock:
        if key in _busy:
            raise Busy(sid)
        _busy[key] = {'kind': kind, 'at': stamp(), 'by': who, **more}
        if note:
            _failed.pop(key, None)
    try:
        yield
        _failed.pop(key, None)
    except (Finished, NotIdle):
        raise
    except Exception as e:
        if note:
            why = '; '.join(x.get('message', '') for x in getattr(e, 'errors', [])) or getattr(e, 'strerror', None) or str(e) or type(e).__name__
            _failed[key] = {'kind': kind, 'at': stamp(), 'reason': _safe_reasons([why])[0][:500]}
        raise
    finally:
        with _busy_lock:
            _busy.pop(key, None)


def _rec_path(gid, sid):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', sid or ''):
        raise KeyError(sid)
    p = os.path.join(_talks(gid), f'{sid}.json')
    if not os.path.isfile(p):
        raise KeyError(sid)
    return p


def read_talk(gid, sid, full=False):
    """One session's record with its messages and totals; full: a finished session's messages from its archive. pending: the message or
    finish that waits on the model now; failed: why the last one failed, until the next one starts or the site restarts. Both None otherwise.
    KeyError for an unknown goal or session (or full with no archive)."""
    import config_store as cs
    key, now = (gid, _rec_path(gid, sid)), None
    while now is None or now != (_busy.get(key), _failed.get(key)):     # a run that ended while the record was read: read both again
        now = _busy.get(key), _failed.get(key)
        with cs._lock():
            rec = rjson(key[1])
    if not isinstance(rec, dict):
        raise KeyError(sid)
    if full and rec.get('archived'):
        rec = dict(rec, messages=read_archive(gid, sid).get('messages', []))
    return dict(rec, messages=rec.get('messages', []), waiting=rec.get('waiting', []), totals=dict(ZERO, **rec.get('totals', {})),
                pending=now[0], failed=now[1])


_owner = lambda w: w in (None, 'api:owner')                         # noqa: E731  only the signed-in owner; a token is its own caller
_PROPOSED = re.compile(r'```memory\n(.*?)(?:\n```|\Z)', re.S)   # an unclosed block runs to the end
MAX_PROPOSED = 10
REMEMBER = ('To keep something the owner decided or ruled out, end your reply with a ```memory block holding a JSON list of '
            '{"kind": "decided" or "not_doing", "title": short, "words": copied exactly from the owner\'s messages}; '
            'words that are not the owner\'s exact words are dropped.')


FIRST = ('This is the first talk about a goal the owner has just created in one sentence. Ask only what you cannot infer from what '
         'the goal already knows: where the finish line is, and where the material is. Ask one or two questions at a time, never more. '
         'You may propose milestones, instructions and file links: add them to the ```memory block at the end of your reply as '
         '{"kind": "milestone", "name": ..., "short": ...}, {"kind": "instructions", "text": ...} or {"kind": "link", "path": absolute folder}. '
         'Nothing in it is applied until the owner accepts it.')
_WAITING = re.compile(r'```waiting\n(.*?)(?:\n```|\Z)', re.S)
_WAIT_KEYS = {'milestone': ('name', 'short'), 'instructions': ('text',), 'link': ('path',)}


def prompt_text(loaded, messages, text, who='api:owner', first=False, sentence=''):
    """What the model receives: the loaded goal parts (in PARTS order), the session so far, then the new message, each labelled by who sent it.
    A goal's first session starts with the fixed FIRST instruction and the sentence the goal was created with (its finish line and material often are in it)."""
    speaker = lambda w: 'Owner' if _owner(w) else 'API caller %s (not the owner)' % re.sub(r'[^A-Za-z0-9_-]', '-', w)[:40]  # noqa: E731  a token is its own caller (api-<id>), as in the dispatch
    out = ([FIRST] if first else []) + ['You are talking with the owner about one of their goals. ' + REMEMBER + ' What the goal already knows:']
    out += ['## Goal as the owner created it\n' + sentence] if first and sentence else []
    out += ['## %s\n%s' % (k.replace('_', ' ').capitalize(), loaded[k]) for k in PARTS if loaded.get(k)]
    if messages:
        out.append('## Talk so far\n' + '\n\n'.join('%s: %s' % (speaker(m.get('by')) if m['role'] == 'owner' else 'You', m['text']) for m in messages))
    out.append('## %s says now\n%s' % (speaker(who), text))
    return '\n\n'.join(out)


def send(gid, sid, text, who, model, backlog_path=None, runs=None, now=None):
    """Owner's message -> model(prompt, gid, who) -> {reply, tokens_in, tokens_out, cost[, agent, model]}; the pair is appended
    to the session with running totals and committed as "<who>: talk message". KeyError: unknown goal/session;
    Finished: the session ended; Busy: an earlier message still waits on the model; SettingsError/ValueError: empty text,
    a secret, or the goal now loads over limits.per_talk. The model call runs outside the write lock."""
    import config_store as cs, secretscan
    if not isinstance(text, str) or not text.strip():
        raise cs.SettingsError(f'{gid}/talks/{sid}', [{'path': 'text', 'message': 'is required: the message', 'hint': 'Send what you want to say.'}])
    if secretscan.scan_text('message', text):          # before the model ever sees it
        raise ValueError('refusing to send the message: looks like a secret')
    key = (gid, _rec_path(gid, sid))
    with _hold(key, sid, 'message', who, now, text=text):
        return _send(gid, sid, key[1], text, who, model, backlog_path, runs, now)


def _send(gid, sid, p, text, who, model, backlog_path, runs, now):
    import config_store as cs, goals, secretscan
    with cs._lock():
        rec = rjson(p)
        if rec.get('ended'):
            raise Finished(sid)
        loaded = _load_within(gid, backlog_path, runs)[0]        # the limit as it is now, same rule as starting
        sentence = goals.read(gid)['goal'].get('purpose', '')
    ans = model(prompt_text(loaded, rec.get('messages', []), text, who, rec.get('first', False), sentence), gid, who)
    when = datetime.datetime.fromtimestamp(now or time.time()).astimezone()
    at = when.isoformat(timespec='seconds')
    said = [m['text'] for m in rec.get('messages', []) if m['role'] == 'owner' and _owner(m.get('by'))] + ([text] if _owner(who) else [])
    props, shown = proposed(ans)
    if rec.get('first'):        # milestones / instructions / links ride in the memory block (the site keeps a closing one whole when it clips a reply)
        waiting, shown = waiting_items(shown, [x for x in props if isinstance(x, dict) and x.get('kind') in _WAIT_KEYS])
        props = [x for x in props if not (isinstance(x, dict) and x.get('kind') in _WAIT_KEYS)]
    else:
        waiting = []
    if secretscan.scan_text(f'{sid}.json', json.dumps([shown, props, waiting], ensure_ascii=False)):   # before any entry is written
        raise ValueError('refusing to keep the message: looks like a secret')
    wrote, dropped = remember(gid, sid, props, said, who, when.date().isoformat())   # its own commits, outside the talk lock (not reentrant)
    try:
        return _keep(gid, sid, p, text, who, ans, at, shown, wrote, dropped, waiting)
    except BaseException:
        for w in wrote:                                          # the message is not kept: neither are the entries it wrote
            try:
                goals.undo_memory(gid, w['undo'], who, f'talk {sid} message not kept')
            except Exception:
                pass
        raise


def _keep(gid, sid, p, text, who, ans, at, shown, wrote, dropped, waiting=()):
    import config_store as cs, schema_check, secretscan
    n = lambda k: max(0, int(ans.get(k) or 0))                  # noqa: E731
    with cs._lock():
        with open(p, 'rb') as f:
            old = f.read()
        rec = json.loads(old)
        if rec.get('ended'):
            raise Finished(sid)
        t = dict(ZERO, **rec.get('totals', {}))
        cost = ans.get('cost') if isinstance(ans.get('cost'), (int, float)) and ans['cost'] >= 0 else None    # unknown price: None, never 0
        reply = {'role': 'model', 'text': shown, 'at': at, 'tokens_in': n('tokens_in'), 'tokens_out': n('tokens_out'),
                 'cost': None if cost is None else round(cost, 6), **{k: ans[k] for k in ('agent', 'model') if isinstance(ans.get(k), str)},
                 **{k: v for k, v in (('memory', wrote), ('dropped', dropped)) if v}}
        rec['messages'] = rec.get('messages', []) + [{'role': 'owner', 'text': text, 'at': at, 'by': who}, reply]
        rec['totals'] = {'tokens_in': t['tokens_in'] + reply['tokens_in'], 'tokens_out': t['tokens_out'] + reply['tokens_out'],
                         'cost': round(t['cost'] + (cost or 0), 6), 'unpriced': t['unpriced'] + (cost is None)}
        if waiting:
            rec['waiting'] = rec.get('waiting', []) + [dict(w, state='waiting', at=at) for w in waiting]
        errs = schema_check.validate(rec, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema')))
        if errs:
            raise cs.SettingsError(f'{gid}/talks/{sid}.json', errs)
        body = json.dumps(rec, ensure_ascii=False, indent=1) + '\n'
        if secretscan.scan_text(f'{sid}.json', body):
            raise ValueError('refusing to keep the message: looks like a secret')
        cs._restore(p, body.encode())
        cs._commit(paths.get('PRIVATE'), [p], f'{who}: talk message', undo=lambda: cs._restore(p, old))
    return {'id': sid, 'reply': reply, 'totals': rec['totals'], 'memory': wrote, 'dropped': dropped, 'waiting': rec.get('waiting', [])}


def proposed(ans):
    """Model answer -> (proposed memory entries, reply text shown). Entries come from ans['memory'] or a ```memory JSON block,
    which is cut from the shown reply."""
    text, got = str(ans.get('reply') or ''), ans.get('memory')
    m = _PROPOSED.search(text)
    if m:
        text = (text[:m.start()] + text[m.end():]).strip()
        if got is None:
            try:
                got = json.loads(m.group(1))
            except ValueError:
                got = [{'reason': 'the memory block is cut off or not a JSON list'}]
    return (got if isinstance(got, list) else []), text


def remember(gid, sid, props, said, who, date):
    """Write each proposed entry at once with goals.add_memory if its words appear verbatim in one of the owner's messages
    (said); otherwise drop it with a reason. -> (written entries each with an undo token, dropped entries)."""
    import config_store as cs, goals
    wrote, dropped = [], []
    for i, p in enumerate(props):
        e = {k: v if isinstance(v := (p.get(k) if isinstance(p, dict) else None), str) else '' for k in ('kind', 'title', 'words')}
        if isinstance(p, dict) and set(p) == {'reason'}:
            dropped.append(dict(e, reason=p['reason']))
            continue
        if i >= MAX_PROPOSED:
            dropped.append(dict(e, reason='more than %d entries in one reply' % MAX_PROPOSED))
            continue
        if not _owner(who) or not e['words'].strip() or not any(e['words'] in t for t in said):
            dropped.append(dict(e, reason="not the owner's exact words in this talk"))
            continue
        try:
            _, token = goals.add_memory(gid, e['kind'], e['title'], e['words'], f'talk {sid}', who, f'remember from talk {sid}', date, undo=True)
        except (cs.SettingsError, ValueError) as err:
            dropped.append(dict(e, reason='; '.join(x.get('message', '') for x in getattr(err, 'errors', [])) or str(err)))
            continue
        wrote.append(dict(e, undo=token))
    return wrote, dropped


def waiting_items(text, got=()):
    """Reply text (+ items from the memory block) -> (proposed milestones / instructions / links, text without a ```waiting block).
    Items without their fields are left out."""
    got, m = list(got), _WAITING.search(text)
    if m:
        try:
            more = json.loads(m.group(1))
        except ValueError:
            more = []
        got += more if isinstance(more, list) else []
        text = (text[:m.start()] + text[m.end():]).strip()
    out = []
    for p in got:
        keys = _WAIT_KEYS.get(p.get('kind')) if isinstance(p, dict) else None
        if keys and all(isinstance(p.get(k), str) and p[k].strip() for k in keys) and len(out) < MAX_PROPOSED:
            out.append({'kind': p['kind'], **{k: p[k].strip() for k in keys}})
    return out, text


def decide_waiting(gid, sid, n, action, who, now=None):
    """Accept (apply through goals / goals_files) or dismiss waiting item n of a session, once.
    -> the session's waiting list. KeyError: unknown goal, session or item; SettingsError: bad action or already decided.
    Decisions run one at a time (one process: the site), so two accepted instructions both land; applying is idempotent,
    so a retry after the item's own commit failed does not add the milestone or instructions twice."""
    import config_store as cs, goals, goals_files, schema_check
    if action not in ('accept', 'dismiss'):
        raise cs.SettingsError(f'{gid}/talks/{sid}', [{'path': 'action', 'message': 'must be accept or dismiss', 'hint': 'Send {"action": "accept"}.'}])
    p = _rec_path(gid, sid)
    with _decide_lock:
        with cs._lock():
            items = rjson(p).get('waiting', [])
        if not isinstance(n, int) or not 0 <= n < len(items):
            raise KeyError(n)
        item = items[n]
        if item['state'] != 'waiting':
            raise cs.SettingsError(f'{gid}/talks/{sid}', [{'path': 'n', 'message': f'item {n} is already {item["state"]}', 'hint': 'Each item is decided once.'}])
        why = f'{action} waiting {item["kind"]} from talk {sid}'
        g = goals.read(gid) if action == 'accept' else {}
        if action == 'accept' and item['kind'] == 'milestone':
            if not any(m.get('name') == item['name'] and m.get('short') == item['short'] for m in g['milestones']):
                goals.add_milestone(gid, {'name': item['name'], 'short': item['short'], 'state': 'later', 'needs': []}, who, why)
        elif action == 'accept' and item['kind'] == 'instructions':
            def add():                      # read and written under one lock, so instructions saved meanwhile are not lost
                old = goals.read(gid)['instructions'].rstrip('\n')
                if item['text'] not in old.split('\n\n'):
                    goals.put_instructions.__wrapped__(gid, (old + '\n\n' if old else '') + item['text'] + '\n', who, why)
            goals._serial(add)()
        elif action == 'accept':
            goals_files.link(gid, item['path'], who)            # the same folder linked again replaces its own entry
        at = datetime.datetime.fromtimestamp(now or time.time()).astimezone().isoformat(timespec='seconds')
        with cs._lock():
            with open(p, 'rb') as f:
                old = f.read()
            rec = json.loads(old)
            rec['waiting'][n] = dict(rec['waiting'][n], state='accepted' if action == 'accept' else 'dismissed', by=who, decided=at)
            errs = schema_check.validate(rec, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema')))
            if errs:
                raise cs.SettingsError(f'{gid}/talks/{sid}.json', errs)
            cs._restore(p, (json.dumps(rec, ensure_ascii=False, indent=1) + '\n').encode())
            cs._commit(paths.get('PRIVATE'), [p], f'{who}: {why}', undo=lambda: cs._restore(p, old))
        return rec['waiting']


# ---------- Finishing: the model tidies the session into a short record and a rewritten background; decided text never moves ----------
class Rejected(Exception):          # the tidy-up broke a rule: nothing is written, the session stays open
    def __init__(self, reasons):
        super().__init__('; '.join(reasons))
        self.reasons = reasons


class Conflict(Rejected):           # the goal or the talk changed while it was being tidied: transient, finishing again may pass
    pass


TIDY = ('The owner has finished this talk. Tidy it up. Answer with one JSON object only: {"summary": one line, "decisions": [short lines, '
        'what was decided in this talk], "background": {"decided": [[title, text], ...], "not_doing": text, "state": text, '
        '"questions": text, "discussion": text}}. The background replaces the one below: copy every decided entry exactly, '
        'byte for byte and in the same order (you may add new ones after them, each text copied exactly from the owner\'s own '
        'messages; an API caller is not the owner); rewrite the other blocks from the talk.')


def _speaker(w):
    return 'Owner' if _owner(w) else 'API caller %s (not the owner)' % re.sub(r'[^A-Za-z0-9_-]', '-', str(w))[:40]


def _wait_line(w):
    return '%s %s: %s' % ({'accepted': 'Accepted', 'dismissed': 'Dismissed'}.get(w.get('state'), 'Left undecided'), w.get('kind'),
                          ' / '.join(str(w.get(k, '')) for k in _WAIT_KEYS.get(w.get('kind'), ())))


def tidy_prompt(background, messages, waiting=()):
    talk = '\n\n'.join('%s: %s' % (_speaker(m.get('by')) if m['role'] == 'owner' else 'You', m['text']) for m in messages)
    out = [TIDY, '## Background now\n' + background, '## The talk\n' + (talk or '(no messages)')]
    if waiting:                     # what the owner accepted or dismissed from the talk's proposals is part of what was decided
        out.append('## Proposals the owner decided\n' + '\n'.join('- ' + _wait_line(w) for w in waiting))
    return '\n\n'.join(out)


def _tidied(ans):
    """Model answer -> (summary, decisions, background blocks); Rejected if it is not the asked-for JSON."""
    text = str(ans.get('reply') or '')
    try:
        got = json.loads(text[text.index('{'):text.rindex('}') + 1])
        bg = got['background']          # every field is required: a missing block would silently empty it
        blocks = dict({k: bg[k] for k in _FREE}, decided=[(str(t), str(x)) for t, x in bg['decided']])
        summary, decisions = got['summary'], got['decisions']
        if not isinstance(summary, str) or not summary.strip() or '\n' in summary.strip() or not isinstance(decisions, list) \
                or not all(isinstance(d, str) for d in decisions) \
                or not all(isinstance(blocks[k], str) for k in _FREE):
            raise ValueError
        return summary.strip(), [d.strip() for d in decisions if d.strip()], blocks
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Rejected(['the tidy-up is not the asked-for JSON (summary, decisions, background with decided, '
                        + ', '.join(_FREE) + '; every field present)'])


class NotStarted(RuntimeError):     # the model run never began (e.g. every agent is busy): it cost nothing, so the idle sweep does not count it
    pass


class NotIdle(Exception):           # an idle finish found a message newer than the idle interval once it held the session
    pass


def finish(gid, sid, who, model, why=None, now=None, idle_minutes=None):
    """End a session: model(prompt, gid, who) tidies it into {summary, decisions, background}. check_decided compares the
    decided block before and after; any change (or a record over limits.summary, or a background over its limit) -> Rejected,
    nothing is written and the session stays open. Otherwise one commit "<who>: <why>": the record keeps ended, summary and
    decisions (messages leave it), the full record moves to <PRIVATE>/goals/<id>/archive/<sid>.json (never loaded), and
    memory.json gets the rewritten background (its entries untouched). KeyError: unknown goal/session; Finished; Busy.
    idle_minutes (the idle sweep): rechecked once the session is held, so a message that landed after the sweep looked -> NotIdle."""
    import config_store as cs, goals, schema_check, secretscan
    p = _rec_path(gid, sid)
    why = why if isinstance(why, str) and why.strip() else f'finish talk {sid}'
    if secretscan.scan_text('why', why):                # it becomes the commit message
        raise ValueError('refusing to finish the talk: the reason looks like a secret')
    key = (gid, p)
    with _hold(key, sid, 'finish', who, now, note=idle_minutes is None):       # no message may land while the talk is being tidied
        with cs._lock():
            rec = rjson(p)
            if rec.get('ended'):
                raise Finished(sid)
            if idle_minutes is not None and (now or time.time()) - _last(rec, now) < idle_minutes * 60:
                raise NotIdle(sid)
            before = goals.read(gid)['memory']['background']
        waiting = [w for w in rec.get('waiting', []) if isinstance(w, dict)]
        ans = model(tidy_prompt(before, rec.get('messages', []), waiting), gid, who)
        summary, decisions, blocks = _tidied(ans)
        decisions += [x for x in (_wait_line(w) for w in waiting if w.get('state') == 'accepted') if x not in decisions]
        try:
            after = render_background(blocks)
        except ValueError as e:
            raise Rejected([str(e)])
        diffs = check_decided(before, after)
        if diffs:
            raise Rejected(['the tidy-up changed decided text: ' + ', '.join(diffs)])
        said = [m['text'] for m in rec.get('messages', []) if m['role'] == 'owner' and _owner(m.get('by'))]
        added = blocks['decided'][len(parse_background(before)['decided']):]
        if bad := [t for t, x in added if not x.strip() or not any(x in m for m in said)]:     # same rule as remember: the owner's exact words
            raise Rejected(["new decided text is not the owner's exact words in this talk: " + ', '.join(bad)])
        if added and goals.api_token(who):
            raise Rejected(['only the owner can add decided text when finishing a talk'])
        return goals._serial(_finish_write)(gid, sid, p, who, why, rec, before, after, summary, decisions, ans, now)


def _finish_write(gid, sid, p, who, why, rec, before, after, summary, decisions, ans, now):
    """Runs under goals' memory lock (as add_memory does), so a memory write cannot land a stale background over this one."""
    import config_store as cs, goals, schema_check, secretscan
    d, at = goals._dir(gid), datetime.datetime.fromtimestamp(now or time.time()).astimezone().isoformat(timespec='seconds')
    with cs._lock():
        g = goals.read(gid)
        if g['memory']['background'] != before or rjson(p) != rec:
            raise Conflict(['the goal or the talk changed while it was being tidied; finish again'])
        limits = g['goal']['limits']
        n = goals.tokens('\n'.join([summary] + decisions))
        if n > limits['summary']:
            raise Rejected([f'the record is {n} tokens, over limits.summary = {limits["summary"]}'])
        mem = dict(g['memory'], background=after)
        errs = goals.check('memory.json', mem, limits)
        if errs:
            raise Rejected([e['message'] for e in errs])
        # What tokens said counts whoever finishes the talk, and also when the tidied background reads as before
        tids = {t for w in [who, *(m.get('by') for m in rec.get('messages', []) if m['role'] == 'owner')] if w and (t := goals.api_token(w))}
        goal = goals.marked(gid, tids) if tids else None
        short = {k: v for k, v in rec.items() if k != 'messages'}
        short.update(ended=at, summary=summary, decisions=decisions, archived=True)
        t, cost = dict(ZERO, **rec.get('totals', {})), ans.get('cost')      # the tidy-up's spend counts like a reply's
        cost = cost if isinstance(cost, (int, float)) and cost >= 0 else None
        short['totals'] = {'tokens_in': t['tokens_in'] + max(0, int(ans.get('tokens_in') or 0)), 'cost': round(t['cost'] + (cost or 0), 6),
                           'tokens_out': t['tokens_out'] + max(0, int(ans.get('tokens_out') or 0)), 'unpriced': t['unpriced'] + (cost is None)}
        errs = schema_check.validate(short, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema')))
        if errs:
            raise cs.SettingsError(f'{gid}/talks/{sid}.json', errs)
        ap, mp = os.path.join(d, 'archive', f'{sid}.json'), os.path.join(d, 'memory.json')
        texts = {ap: dict(rec, ended=at), **({os.path.join(d, 'goal.json'): goal} if goal else {}), mp: mem}
        texts[p] = short                                            # the record last: until it is written the talk stays open
        texts = {k: (json.dumps(v, ensure_ascii=False, indent=1) + '\n').encode() for k, v in texts.items()}
        if any(secretscan.scan_text(os.path.basename(k), v.decode()) for k, v in texts.items()):
            raise ValueError('refusing to finish the talk: looks like a secret')
        os.makedirs(os.path.dirname(ap), mode=0o700, exist_ok=True)
        # Putting back must not need disk space (a full disk is the usual failure): each old file is kept by a hard link
        # and put back with a rename; a file that did not exist is removed.
        baks = {k: f'{k}.{os.getpid()}.bak' for k in texts if os.path.isfile(k)}
        for k, b in baks.items():
            with contextlib.suppress(FileNotFoundError):
                os.remove(b)
            os.link(k, b)
        done = []

        def drop():
            for b in baks.values():
                with contextlib.suppress(OSError):
                    os.remove(b)

        def undo():
            for k in reversed(done):
                if k in baks:
                    os.replace(baks[k], k)
                else:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(k)
            done.clear()
        try:
            try:
                for k, v in texts.items():
                    done.append(k)
                    cs._restore(k, v)
            except BaseException:                               # e.g. the disk filled up: put back what was written
                for k in texts:
                    with contextlib.suppress(OSError):
                        os.remove(f'{k}.{os.getpid()}.tmp')
                undo()
                raise
            cs._commit(paths.get('PRIVATE'), list(texts), f'{who}: {why}', undo=undo)
        finally:
            drop()
    return {'id': sid, 'ended': at, 'summary': summary, 'decisions': decisions, 'background': after}


def read_archive(gid, sid):
    """The full record a finished session left in archive/ (messages included); KeyError if it has none."""
    import config_store as cs, goals
    _rec_path(gid, sid)
    with cs._lock():
        rec = rjson(os.path.join(goals._dir(gid), 'archive', f'{sid}.json'))
    if not isinstance(rec, dict):
        raise KeyError(sid)
    return rec


# ---------- Idle sweep: an open session whose last message is older than limits.talk_idle_minutes finishes by itself ----------
def _at(s):
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def _last(rec, now=None):
    """When the session last moved: its newest message, else its start (now when neither parses)."""
    ts = [t for t in [_at(m.get('at')) for m in rec.get('messages', []) if isinstance(m, dict)] + [_at(rec.get('started'))] if t]
    return max(ts) if ts else (now or time.time())


def _safe_reasons(reasons):
    """Reasons can quote model output (e.g. a decided title): any that looks like a secret is withheld before it is stored or logged."""
    import secretscan
    return [r if isinstance(r, str) and not secretscan.scan_text('reason', r) else 'reason withheld: it looks like a secret'
            for r in reasons]


IDLE_TRIES = 3
_idle_failed = {}       # (goal, session) -> (last message, failed tries, not again before); in memory: one process, the site


def _idle_failure(key, last, now, tries=None):
    """Count a failed tidy-up: each try may have paid for a model run. The next one waits 2, then 4 minutes from now, the
    moment it failed; after IDLE_TRIES none follows. A newer message starts over. Returns the number of failed tries."""
    was = _idle_failed.get(key)
    n = tries or (was[1] + 1 if was and was[0] == last else 1)
    _idle_failed[key] = (last, n, now + 60 * 2 ** n if n < IDLE_TRIES else float('inf'))
    return n


def _idle_record(p, last, now, who, reasons):
    """Write idle_rejected {at, reasons} into the session's record (one commit), unless it ended or got a message meanwhile."""
    import config_store as cs
    with cs._lock():
        with open(p, 'rb') as f:
            old = f.read()
        r = json.loads(old)
        if r.get('ended') or _last(r, now) != last:
            return
        r['idle_rejected'] = {'at': datetime.datetime.fromtimestamp(now).astimezone().isoformat(timespec='seconds'), 'reasons': reasons}
        cs._restore(p, (json.dumps(r, ensure_ascii=False, indent=1) + '\n').encode())
        cs._commit(paths.get('PRIVATE'), [p], f'{who}: idle finish rejected', undo=lambda: cs._restore(p, old))


def finish_idle(model, now=None, who='system:idle', clock=time.monotonic):
    """Finish every open session idle past its goal's limits.talk_idle_minutes (last message, else the start) through finish().
    A Rejected tidy-up leaves the session open and writes idle_rejected {at, reasons} into its record; that session is not tried
    again until a newer message arrives. Any other failure (the model run, the write) is tried again 2, then 4 minutes after it failed
    (now + what clock says the sweep took so far: a model run can take minutes); the third one is recorded the same way. When the
    record cannot be written, this process still does not try again. A reason that looks like a secret is withheld. A Conflict (another write landed during the tidy-up) or a run that never started records
    nothing: the next sweep tries again. Returns [(goal, session, 'finished' | reasons)]; one failure never stops the rest."""
    import goals
    now, out, t0 = now or time.time(), [], clock()
    for g in goals.list_goals():
        gid, mins = g['id'], g.get('limits', {}).get('talk_idle_minutes', goals.LIMITS['talk_idle_minutes'])
        d = os.path.join(goals._dir(gid), 'talks')
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            p = os.path.join(d, n)
            rec = rjson(p) if n.endswith('.json') else None
            if not isinstance(rec, dict) or rec.get('ended'):
                continue
            last = _last(rec, now)
            if now - last < mins * 60 or (rec.get('idle_rejected') and (_at(rec['idle_rejected']['at']) or 0) > last):
                continue
            sid = rec['id']
            key = (gid, sid)
            if (was := _idle_failed.get(key)) and was[0] == last and now < was[2]:
                continue
            try:
                finish(gid, sid, who, model, f'talk idle {mins} minutes', now, idle_minutes=mins)
                _idle_failed.pop(key, None)
                out.append((gid, sid, 'finished'))
                continue
            except (Conflict, Finished, Busy, NotIdle):     # transient or settled elsewhere: nothing to count
                continue
            except Rejected as e:
                failed_at = now + clock() - t0
                _idle_failure(key, last, failed_at, IDLE_TRIES)
                reasons = _safe_reasons(e.reasons)
                out.append((gid, sid, reasons))
            except Exception as e:      # e.g. the model run or the write failed: the session stays open
                if isinstance(e, KeyError) and not os.path.isfile(p):       # the goal was removed meanwhile
                    continue
                failed_at = now + clock() - t0
                said = _safe_reasons([f'failed: {e}'[:200]])[0]
                out.append((gid, sid, said))
                if isinstance(e, NotStarted) or _idle_failure(key, last, failed_at) < IDLE_TRIES:
                    continue
                reasons = [f'tried {IDLE_TRIES} times, not again until a new message', said]
            try:
                _idle_record(p, last, failed_at, who, reasons)
            except Exception as e:      # e.g. the disk is full: _idle_failed still holds the session back
                out.append((gid, sid, _safe_reasons([f'not recorded: {e}'[:200]])[0]))
    return out

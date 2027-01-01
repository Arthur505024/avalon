"""One QUEST's full card for the website (GET /api/quest/<id>): contract, step history, rounds, review verdict,
parked reason and the cost ledger. Read-only; every field comes from a file the scheduler already writes:
backlog/tasks.json (contract), quest-runs/{,done/,parked/}<id>.json (history), quest-events.jsonl (field 'ledger',
written by quest_ledger.py). Nothing is guessed: a missing source is None.
A mothership's ledger also carries its children's spend (quest_ledger.with_children: children_usd_total, total_with_children,
children_unpriced), computed on read from the children's ledger rows; an open mothership shows its spend so far (quest_ledger.so_far).
The owner's confirm / send back: 'owner_actions' (quest_requests.owner_actions) and 'origin_words' (his words, scanned).
Plain-language parts for the owner: 'brief' (the card's five-field brief), 'result' (the builder's RESULT block) and
review['plain'] (the reviewer's plain reason, secret-scanned); each is None when absent.

The card's `note` goes out without its origin/region/reply_to trailer, path-rewritten, secret-scanned and cut to 3000;
the run's log path is never copied out; long strings are cut."""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
QID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
CONTRACT_FIELDS = ('done_when', 'allowed_paths', 'verify', 'not_doing', 'max_diff_lines', 'max_rounds', 'crew', 'sealed_at')
RUN_DIRS = (('running', ''), ('done', 'done'), ('parked', 'parked'))
TEXT_MAX, DETAIL_MAX, LIST_MAX = 1500, 600, 50
LINE_MAX = 160
NOTE_MAX = 3000
TRAILER = re.compile(r'^(origin|region|reply_to):')
PATHISH = re.compile(r'\S*/\S*')
PATH_RUN = re.compile(r'\S*/\S*(?:[\s,;]+\S*/\S*)+')   # two or more path-like words in a row
RETRY_TAIL = 400            # quest_runner keeps only the last 400 chars of a retry reason: a full buffer starts mid-word
VERDICT_TAIL = re.compile(r'(REJECT[^:\n]*:).*', re.S)


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _cut(value, limit):
    return value if not isinstance(value, str) or len(value) <= limit else value[:limit] + '…'


def _line(value, limit=LINE_MAX):
    """Free text from the runner or a reviewer -> one short, path-free, secret-scanned line. Never the raw text."""
    if not isinstance(value, str):
        return None
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import secretscan
    first = next((l.strip() for l in value.splitlines() if l.strip()), '')
    first = VERDICT_TAIL.sub(r'\1', first)                 # what follows 'REJECT:' is reviewer/log text
    first = PATH_RUN.sub(lambda m: f'{len(PATHISH.findall(m.group(0)))} files', first)   # '[path][path][path]' reads as noise
    first = PATHISH.sub('[path]', first)
    if secretscan.scan_text('detail.txt', first):
        return '[redacted]'
    return _cut(first, limit)


def _scanned(value, limit=200):
    """Plain text shown as written (no path rewriting), but secret-scanned and cut."""
    if not isinstance(value, str) or not value.strip():
        return None
    sys.path.insert(0, HERE)
    import secretscan
    return '[redacted]' if secretscan.scan_text('detail.txt', value) else _cut(value.strip(), limit)


def _note(value):
    """The card's note without its trailing origin/region/reply_to lines; paths rewritten, secret-scanned, cut."""
    if not isinstance(value, str):
        return None
    lines = value.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and TRAILER.match(lines[-1]):
        while lines and TRAILER.match(lines[-1]):
            lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    text = '\n'.join(lines).strip()
    if not text:
        return None
    text = '\n'.join(PATHISH.sub('[path]', PATH_RUN.sub(lambda m: f'{len(PATHISH.findall(m.group(0)))} files', l))
                     for l in text.splitlines())
    sys.path.insert(0, HERE)
    import secretscan
    return '[redacted]' if secretscan.scan_text('detail.txt', text) else _cut(text, NOTE_MAX)


def _short(value):
    """A brief/result dict: strings cut to 300, lists to 5 items. Not a dict = None."""
    if not isinstance(value, dict):
        return None
    return {str(k): [_cut(i, 300) for i in v[:5] if isinstance(i, str)] if isinstance(v, list) else _cut(v, 300)
            for k, v in list(value.items())[:LIST_MAX] if isinstance(v, (str, list))}


def _plain(value, limit=TEXT_MAX):
    if isinstance(value, str):
        return _cut(value, limit)
    if isinstance(value, (list, tuple)):
        return [_plain(v, limit) for v in value[:LIST_MAX]]
    if isinstance(value, dict):
        return {str(k): _plain(v, limit) for k, v in list(value.items())[:LIST_MAX]}
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)


def _ids(value):
    items = [value] if isinstance(value, str) else value if isinstance(value, (list, tuple)) else []
    return [_cut(i, 64) for i in items[:LIST_MAX] if isinstance(i, str)]


def _run(state_dir, qid):
    for where, sub in RUN_DIRS:
        run = _read_json(os.path.join(state_dir, 'quest-runs', sub, f'{qid}.json'))
        if isinstance(run, dict) and run.get('id') == qid:
            return where, run
    return None, None


def _ledger(state_dir, qid, run):
    if isinstance((run or {}).get('ledger'), dict):
        return run['ledger']
    found = None
    try:
        with open(os.path.join(state_dir, 'quest-events.jsonl'), encoding='utf-8') as f:
            for line in f:
                if '"ledger"' not in line or qid not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get('id') == qid and row.get('field') == 'ledger' and isinstance(row.get('ledger'), dict):
                    found = row['ledger']          # append-only: the last one wins
    except OSError:
        pass
    return found


def _mothership(state_dir, qid, run, ledger):
    """Mothership: recompute the children's rollup on every read (and name the planning step);
    an open one without a ledger gets its spend so far."""
    try:
        sys.path.insert(0, HERE)
        import quest_ledger
        if not quest_ledger.is_mothership(run):
            return ledger
        if ledger is None:
            return quest_ledger.so_far(qid, run, state_dir)
        return quest_ledger.with_children(ledger, run, state_dir)
    except Exception:
        return ledger


def _with_approx_pct(ledger, state_dir=None):
    """Add approx_pct {provider: {window: x}} = equivalent USD x calibrated k (quest_k). No k yet -> no entry."""
    if not isinstance(ledger, dict):
        return ledger
    out = {}
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import quest_k
        usd = ledger.get('equiv_usd_by_provider') if isinstance(ledger.get('equiv_usd_by_provider'), dict) else {}
        delta = ledger.get('quota_delta_pct') if isinstance(ledger.get('quota_delta_pct'), dict) else {}
        for prov, v in usd.items():
            for win in sorted({'5h', *(delta.get(prov) or {})}):
                pct = quest_k.approx_pct(v, prov, win, state_dir)
                if pct is not None:
                    out.setdefault(prov, {})[win] = pct
    except Exception:
        out = {}
    return {**ledger, 'approx_pct': out} if out else ledger


def _event_detail(event):
    detail = event.get('detail') or ''
    if event.get('event') == 'retry' and isinstance(detail, str) and len(detail) >= RETRY_TAIL:
        return None          # only the tail was kept, so its first line is cut mid-word: show nothing rather than half a word
    return _line(detail)


def _rounds(history):
    rounds = {}
    for event in history:
        if not isinstance(event, dict):
            continue
        number = event.get('round') if isinstance(event.get('round'), int) else 1
        rounds.setdefault(number, []).append({'ts': event.get('ts'), 'step': event.get('step'), 'event': event.get('event'),
                                              'detail': _event_detail(event)})
    return [{'round': number, 'events': rounds[number]} for number in sorted(rounds)]


def _open_blockers(run):
    """What the last review left open: after a second rejection only its own points, as long as they belong to the list the card has now."""
    listed, later = run.get('blockers') or [], run.get('still_open')
    return later.get('blockers') or listed if listed and isinstance(later, dict) and later.get('of') == listed else listed


def _review(run, history):
    blockers = [_line(b, DETAIL_MAX) if b.lstrip().startswith('BLOCKER:') else 'review gave no verdict'
                for b in _open_blockers(run)[:LIST_MAX] if isinstance(b, str)]   # raw review text never goes out
    accepted = any(isinstance(e, dict) and e.get('event') == 'accepted' for e in history)
    reviewed = accepted or bool(blockers) or any(isinstance(e, dict) and e.get('step') == 'review' for e in history)
    return {'verdict': 'ACCEPT' if accepted else 'REJECT' if blockers else None, 'blockers': blockers, 'reviewed': reviewed,
            'plain': _scanned(run.get('review_plain'))}


def detail(qid, state_dir, backlog_path):
    """The full card, or None when the id is unknown to both the Backlog and the run records."""
    if not isinstance(qid, str) or not QID_RE.match(qid):
        return None
    data = _read_json(backlog_path)
    tasks = data.get('tasks', []) if isinstance(data, dict) else []
    task = next((t for t in tasks if isinstance(t, dict) and t.get('id') == qid), None)
    where, run = _run(state_dir, qid)
    if task is None and run is None:
        return None
    task, run = task or {}, run or {}
    history = [e for e in (run.get('history') or []) if isinstance(e, dict)]
    contract = task.get('contract') if isinstance(task.get('contract'), dict) else {}
    park = next((e for e in reversed(history) if e.get('event') == 'park'), None)
    parked = task.get('paused_reason') if task.get('status') == 'paused' else None
    if not parked and where == 'parked' and park:
        parked = park.get('detail')
    sys.path.insert(0, HERE)
    import quest_requests
    try:                                              # quest_options is outside the engine release: optional
        opts = __import__(quest_requests.OPTIONS).for_card(qid, state_dir, task, {t.get('id'): t for t in tasks if isinstance(t, dict)})
    except ImportError:
        opts = {}
    said = task.get('origin_words') if isinstance(task.get('origin_words'), list) else []
    return {'id': qid, 'title': _cut(task.get('title') or qid, 300), 'priority': task.get('priority'),
            'grade': task.get('grade'), 'source': task.get('source'), 'added': task.get('added'),
            'status': task.get('status'), 'chain': task.get('chain'), 'after': _ids(task.get('after')),
            'excl': _ids(task.get('excl')),
            'contract': {k: _plain(contract[k]) for k in CONTRACT_FIELDS if contract.get(k) not in (None, '', [])},
            'run': {'where': where, 'step': run.get('step'), 'round': run.get('round'), 'max_rounds': run.get('max_rounds'),
                    'started': run.get('started'), 'step_started': run.get('step_started'),
                    'files': _plain(run.get('files')), 'merge_sha': _plain(run.get('merge_sha'))} if run else None,
            'rounds': _rounds(history), 'review': _review(run, history) if run else None,
            'note': _note(task.get('note')),
            'brief': _short(task.get('brief')), 'result': _short(task.get('result')),
            'parked_reason': _line(parked) if parked else None,
            'summary': _line((task.get('last_run') or {}).get('summary')) if isinstance(task.get('last_run'), dict) else None,
            'ledger': _plain(_with_approx_pct(_mothership(state_dir, qid, run, _ledger(state_dir, qid, run)), state_dir), 200),
            'owner_actions': quest_requests.owner_actions(task, where),
            **opts,
            'origin_words': [w for w in (_scanned(w, 499) for w in said[-20:]) if w]}

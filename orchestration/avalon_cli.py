#!/usr/bin/env python3
"""avalon: kubectl-style reads and Terraform-style writes for quests (spec: docs/cli.md, section 'First slice'). Reads use what the board
and scheduler use (quest-board.json with the tick's queue reasons, quest_detail); writes take the tick's locks (scheduler, then Backlog)."""
import argparse, contextlib, hashlib, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
HERE in sys.path or sys.path.insert(0, HERE)
sys.dont_write_bytecode |= __name__ == '__main__'     # a stop on the next lines writes nothing
import paths
if __name__ == '__main__':
    paths.stop_if_broken('avalon')       # before the other imports: they may read the paths too
import quest_detail, requests, scheduler  # noqa: E402

BACKLOG = None                       # None = scheduler.BACKLOG (tests point it at a fixture)
# A new card's fields come from requests.CARD_FIELDS / CONTRACT_FIELDS (the one list submit and POST /api/v1/quests read), read at call
# time so a field added there is accepted here with no edit. The CLI's own extras: origin, region, after; crew/crew_by sit on the card.
CLI_CARD_KEYS = ('origin', 'region', 'crew', 'crew_by', 'after')
TOP_CREW = ('crew', 'crew_by')
card_keys = lambda: tuple(k for k in requests.CARD_FIELDS if k != 'request_id') + CLI_CARD_KEYS  # noqa: E731
new_contract_keys = lambda: tuple(k for k in (*requests.CONTRACT_FIELDS, 'private_tests') if k not in TOP_CREW)  # noqa: E731
EDIT_KEYS = ('title', 'note', 'priority', 'grade', 'brief', 'contract', 'goal', 'milestone', 'after')
# A change to these fields is refused while the card is in one of these steps (the step reads that field).
AFFECTS = {'contract.allowed_paths': ('build', 'scope', 'review'), 'contract.max_diff_lines': ('scope',), 'contract.verify': ('build', 'test', 'review'),
           'contract.done_when': ('build', 'review'), 'contract.not_doing': ('build', 'review'), 'brief': ('build',)}
PRIORITIES = ('P0', 'P1', 'P2', 'P3')

class Refused(Exception):
    pass

_backlog = lambda: BACKLOG or scheduler.BACKLOG  # noqa: E731
_state = lambda *parts: os.path.join(paths.STATE, *parts)  # noqa: E731
_actor = lambda: os.environ.get('AVALON_ACTOR') or os.environ.get('USER') or 'unknown'  # noqa: E731
_run = lambda qid: quest_detail._run(paths.STATE, qid)  # noqa: E731

def _tasks():
    data = quest_detail._read_json(_backlog())
    return {t['id']: t for t in (data or {}).get('tasks', []) if isinstance(t, dict) and t.get('id')}

def resolve(prefix, ids=None):
    """Unique-prefix id → full id. Exact match wins; ambiguous or unknown is refused (with candidates)."""
    given, ids = ids is not None, set(_tasks() if ids is None else ids)
    if not given:
        for sub in ('', 'done', 'parked'):
            d = _state('quest-runs', sub)
            ids |= {n[:-5] for n in (os.listdir(d) if os.path.isdir(d) else []) if n.endswith('.json')}
    if prefix in ids:
        return prefix
    hits = sorted(i for i in ids if i.startswith(prefix))
    if len(hits) != 1:
        raise Refused(f'ambiguous id {prefix}: {", ".join(hits[:10])}' if hits else f'no quest matches {prefix}')
    return hits[0]

def quests(state=None, priority=None, labels=()):
    board = quest_detail._read_json(_state('quest-board.json'))
    if not isinstance(board, dict):
        raise Refused('quest-board.json not published yet (the scheduler tick writes it)')
    tasks, want = _tasks(), set((state or '').split(',')) - {''}
    task = lambda c: tasks.get(c['id'], {})  # noqa: E731
    rows = [c for lane in board.get('lanes', {}).values() for c in lane if isinstance(c, dict)]
    rows = [c for c in rows if (not want or c.get('state') in want) and (not priority or c.get('priority') == priority)]
    for k, _, v in (l.partition('=') for l in labels):
        rows = [c for c in rows if str(c.get(k, task(c).get('agent' if k == 'region' else k))) == v]
    return rows

def blocked():
    """{reason: [ids]} from the board's queued lane: the reasons the last tick decided (its start gates, quota gate included,
    then queue_reasons), published by quest_board. Not recomputed here, so it always says what the board says."""
    board = quest_detail._read_json(_state('quest-board.json'))
    if not isinstance(board, dict):
        raise Refused('quest-board.json not published yet (the scheduler tick writes it)')
    out = {}
    for c in (board.get('lanes') or {}).get('queued') or []:
        if isinstance(c, dict) and c.get('id'):
            out.setdefault(c.get('reason') or 'no reason published', []).append(c['id'])
    return out

def _parse(f, *a):
    try:
        return f(*a)
    except (ValueError, TypeError):
        return None

def _yaml():
    try:
        import yaml
        return yaml
    except ImportError:
        raise Refused('YAML needs the PyYAML package, which this python3 does not have; write the card as JSON instead (docs/cli.md)') from None

def events(quest=None, since=None, action=None):
    m, acts = re.fullmatch(r'(\d+)([smhd])', since or ''), set((action or '').split(',')) - {''}
    if since and not m:
        raise Refused(f'--since {since}: use a number and s, m, h or d, for example 30m or 2h')
    cut = time.time() - int(m.group(1)) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2)] if m else None
    try:
        with open(_state('scheduler-actions.jsonl')) as f:
            rows = [r for r in (_parse(json.loads, l) for l in f) if isinstance(r, dict)]
    except FileNotFoundError:
        rows = []
    ts = lambda r: time.mktime(_parse(time.strptime, str(r.get('ts'))[:19], '%Y-%m-%dT%H:%M:%S') or time.localtime(0))  # noqa: E731
    return [r for r in rows if not (quest and r.get('id') != quest or acts and r.get('action') not in acts or cut and ts(r) < cut)]

def quota():
    roster = quest_detail._read_json(_state('roster.json')) or {}
    return [{'vendor': a.get('agent') or a.get('name') or a.get('id'), 'window': w.get('name'), 'used_pct': w.get('used_pct'),
             'resets_at': w.get('resets_at'), 'checked_at': w.get('checked_at') or (a.get('quota') or {}).get('checked_at')}
            for a in roster.get('agents', []) for w in ((a.get('quota') or {}).get('windows') or [])]

def _texts(run):
    """Test/review evidence: run and stage logs that still exist, plus history details (they carry the last 40 lines)."""
    logs = [run.get('log')] + [s.get('log') for s in run.get('stages') or [] if isinstance(s, dict)]
    out = [str(e.get('detail') or '') for e in run.get('history') or [] if isinstance(e, dict)]
    for p in dict.fromkeys(l for l in logs if isinstance(l, str)):
        try:
            with open(p, errors='replace') as f:
                out.append(f.read())
        except OSError:
            pass
    return '\n'.join(out)

def fail_lines(qid):
    import quest_runner
    text = _texts(_run(qid)[1] or {})
    return [l for l in text.splitlines() if quest_runner.FAIL_RE.match(l) or 'timed out' in l]

def describe(qid):
    import quest_runner
    d = quest_detail.detail(qid, paths.STATE, _backlog())
    if d is None:
        raise Refused(f'no quest {qid}')
    text = _texts(_run(qid)[1] or {})
    d['tests'] = {'failed': quest_runner.failed_tests(text), 'suite_timeout': bool(re.search(r'tests[^\n]{0,30} timed out', text))}
    d['events'], d['blocked'] = events(quest=qid)[-8:], None
    if d.get('status') in ('todo', 'queued') and (d.get('run') or {}).get('where') is None:
        try:
            d['blocked'] = next((why for why, ids in blocked().items() if qid in ids), None)
        except Refused as e:            # no board yet; say so rather than guess
            d['blocked'] = f'unknown ({e})'
    return d

def _load(path):
    text = Path(path).read_text()
    if text.lstrip().startswith('{'):
        card = json.loads(text)
    else:
        yaml = _yaml()
        try:
            card = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise Refused(f'{path}: not valid YAML: {" ".join(str(e).split())}') from None
    if not isinstance(card, dict):
        raise Refused(f'{path}: not a card (expected a mapping)')
    return card

def _fields(card):
    """contract and brief are compared key by key, everything else whole."""
    return dict(kv for k, v in card.items() for kv in (((f'{k}.{x}', y) for x, y in v.items()) if k in ('contract', 'brief') and isinstance(v, dict) else [(k, v)]))

def plan(card, qid=None):
    """→ {'problems': [...], 'changes': [{field, old, new}], 'target': id or None}. Writes nothing."""
    bad_pri = [{'path': 'priority', 'message': 'must be P0-P3', 'hint': 'e.g. P1'}] if card.get('priority') not in (None, *PRIORITIES) else []
    if isinstance(c := card.get('contract'), dict) and not isinstance(c.get('private_tests'), (bool, type(None))):
        bad_pri.append({'path': 'contract.private_tests', 'message': 'must be a bool', 'hint': 'fix the type or leave it out'})
    if qid is None:
        keys, ckeys = card_keys(), new_contract_keys()
        c = card.get('contract') if isinstance(card.get('contract'), dict) else {}
        probs = bad_pri + [{'path': k, 'message': 'not a card field for a new card', 'hint': f'use {", ".join(keys)}'} for k in sorted(set(card) - set(keys))]
        probs += [{'path': f'contract.{k}', 'message': 'not a contract field for a new card', 'hint': f'use {", ".join(ckeys)}'}
                  for k in sorted(set(c) - set(ckeys))]
        probs += [{'path': f'contract.{k}', 'message': f'must be a {requests.CONTRACT_FIELDS[k][0]}', 'hint': 'fix the type or leave it out'}
                  for k, v in c.items() if k in requests.CONTRACT_FIELDS and k in ckeys and v is not None and not requests.type_ok(requests.CONTRACT_FIELDS[k][0], v)]
        probs += [{'path': k, 'message': 'required', 'hint': 'add it'} for k in ('title', 'note', 'origin') if not card.get(k)]
        if 'allowed_paths' not in c:    # requests.submit would guess the scope from the text and may find none; the CLI never guesses
            probs.append({'path': 'contract.allowed_paths', 'message': 'required', 'hint': 'list the files or directories the card may change'})
        probs += _after_problems(card)
        # every field apply hands to requests.submit (card and contract), so plan sees each check submit refuses on
        args = dict({k: v for k, v in card.items() if k not in ('contract', 'title', 'note')}, **c)
        probs += requests.problems(**dict(args, allowed_paths=c.get('allowed_paths'), content=False))
        probs += _scope_problems(c.get('allowed_paths'), card.get('title'), c.get('done_when') or card.get('note'),
                                 c.get('wide_scope_why'), c.get('project') or card.get('project'))
        return {'target': None, 'problems': probs, 'changes': [{'field': k, 'old': None, 'new': v} for k, v in _fields(card).items()]}
    task = _tasks().get(qid)
    if task is None:
        raise Refused(f'no backlog card {qid}')
    probs = bad_pri + [{'path': k, 'message': 'not editable here', 'hint': f'use {", ".join(EDIT_KEYS)}'} for k in sorted(set(card) - set(EDIT_KEYS))]
    probs += _after_problems(card, qid)
    contract = card['contract'] if 'contract' in card else None
    if 'contract' in card and not isinstance(contract, dict):
        probs.append({'path': 'contract', 'message': 'must be a object', 'hint': 'fix the type or leave it out'})
    elif isinstance(contract, dict):
        probs += [{'path': f'contract.{k}', 'message': f'must be a {requests.CONTRACT_FIELDS[k][0]}', 'hint': 'fix the type or leave it out'}
                  for k, v in contract.items() if k in requests.CONTRACT_FIELDS and v is not None
                  and not requests.type_ok(requests.CONTRACT_FIELDS[k][0], v)]
    if isinstance(contract, dict) and 'allowed_paths' in contract:
        c = dict(task.get('contract') or {}, **contract)
        probs += requests.problems(allowed_paths=c['allowed_paths'], content=False)
        probs += _scope_problems(c['allowed_paths'], card.get('title') or task.get('title'), c.get('done_when') or task.get('note'),
                                 c.get('wide_scope_why'), task.get('project'))
    if isinstance(card.get('contract'), dict) and {'verify_timeout_s', 'verify_timeout_why'} & set(card['contract']):
        c = dict(task.get('contract') or {}, **card['contract'])   # the test limit and its reason travel together on edits too
        probs += requests._timeout_problems(c.get('verify_timeout_s'), c.get('verify_timeout_why'),
                                            lambda path, msg, hint: {'path': path, 'message': msg, 'hint': hint})
    old = _fields({k: task.get(k) or ({} if k in ('contract', 'brief') else None) for k in card})
    changes = [{'field': k, 'old': old.get(k), 'new': v} for k, v in _fields(card).items() if old.get(k) != v]
    where, run = _run(qid)
    step = (run or {}).get('step') if where == 'running' else None
    probs += [{'path': ch['field'], 'message': f'card is in step {step}, which reads this field', 'hint': 'wait for the step to end or park'}
              for ch in changes if step in _affects(ch['field'])]
    return {'target': qid, 'problems': probs, 'changes': changes}

def _scope_problems(allowed_paths, title, done_when, wide_scope_why, project):
    """The scope content checks requests.submit refuses on (admission on every path, the card's project repo).
    plan calls problems(content=False) and runs admission here, against the card's project repo."""
    if not requests._paths_ok(allowed_paths):
        return []
    try:
        root = requests._root(project)
    except Exception as exc:  # noqa: BLE001 - submit would fail the same way
        return [{'path': 'project', 'message': f'unknown project {project!r} ({exc})', 'hint': 'use an existing project id or leave it out'}]
    return requests.admission(allowed_paths, title or '', done_when or '', wide_scope_why, root, extras=False)['problems']

def _affects(field):
    """Steps that read a field: its own entry, else its parent's (brief.what → brief)."""
    return AFFECTS.get(field) or AFFECTS.get(field.split('.')[0], ())

def _after_problems(card, qid=None):
    if 'after' not in card:
        return []
    after, ids = card['after'], set(_tasks())
    if not isinstance(after, list) or not all(isinstance(a, str) and requests.valid_id(a) for a in after):
        return [{'path': 'after', 'message': 'must be a list of card ids', 'hint': 'e.g. ["1111222233334444"]'}]
    return [{'path': 'after', 'message': f'no backlog card {a}' if a != qid else 'a card cannot wait for itself', 'hint': 'use full card ids'}
            for a in after if a not in ids or a == qid]

@contextlib.contextmanager
def _locked():
    """The tick's lock order (scheduler lock, then the Backlog lock, as requests.close): no tick can start or advance a card
    between our check and our write, and the tick reads the Backlog only after taking the scheduler lock."""
    path = Path(_backlog()).absolute()
    os.makedirs(paths.STATE, exist_ok=True)
    with requests._lock(Path(paths.STATE) / 'scheduler.lock', mode=0o640):
        yield path

def _edit(qid, mutate):
    """Change one Backlog card under the scheduler lock and the Backlog lock."""
    with _locked() as path, requests._lock(Path(f'{path}.lock'), mode=0o640):
        data = requests._read(path, {'tasks': []})
        task = next((t for t in data['tasks'] if t.get('id') == qid), None)
        if task is None:
            raise Refused(f'no backlog card {qid}')
        mutate(task)
        requests._write(path, data, path.stat().st_mode & 0o777)
    return task

def _noted(task, what, why):
    stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime())
    task['note'] = f'{(task.get("note") or "").rstrip()}\n\n[{stamp} {_actor()} via avalon cli] {what}: {why}'.lstrip()

def apply(card, qid=None, why=''):
    p = plan(card, qid)
    if p['problems']:
        raise Refused('plan has problems: ' + '; '.join(f'{e["path"]}: {e["message"]}' for e in p['problems']))
    if qid is None:
        c = card.get('contract') or {}
        rid = 'cli-' + hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()[:16]
        with _locked():                 # held across submit and the after/note write: no tick sees the card without its after
            rec = requests.submit(rid, card['title'], card['note'], card['origin'], region=card.get('region') or 'hub',
                                  backlog_path=_backlog(), brief=card.get('brief'),
                                  **{k: c[k] for k in new_contract_keys() if k in c},
                                  **{k: card[k] for k in card_keys() if k not in ('title', 'note', 'origin', 'region', 'brief', 'contract', 'after')
                                     and card.get(k) is not None})
            if not rec.get('deduplicated'):
                path = Path(_backlog()).absolute()
                with requests._lock(Path(f'{path}.lock'), mode=0o640):
                    data = requests._read(path, {'tasks': []})
                    task = next(t for t in data['tasks'] if t.get('id') == rec['backlog_id'])
                    task.update({'after': list(card['after'])} if card.get('after') else {})
                    _noted(task, 'created', (why or '').strip() or 'no --why given')
                    requests._write(path, data, path.stat().st_mode & 0o777)
        return {'created': rec['backlog_id'], 'changes': p['changes']}
    if not (why or '').strip():
        raise Refused('editing an existing card needs --why')
    if not p['changes']:
        return {'updated': qid, 'changes': []}

    def mutate(task):
        if plan(card, qid)['problems']:            # re-checked under the lock: the card may have started a step meanwhile
            raise Refused('card changed since plan; run plan again')
        for k, v in card.items():
            task[k] = dict(task.get(k) or {}, **v) if k in ('contract', 'brief') and isinstance(v, dict) else v
        _noted(task, 'edited ' + ', '.join(ch['field'] for ch in p['changes']), why)
    _edit(qid, mutate)
    return {'updated': qid, 'changes': p['changes']}

def set_priority(qid, pri, why):
    if pri not in PRIORITIES or not (why or '').strip():
        raise Refused('usage: set priority ID P0|P1|P2|P3 --why "..."')
    return _edit(qid, lambda t: _noted(t, f'priority {t.get("priority")} -> {pri}', why) or t.update(priority=pri))

def _rm(p):
    shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.unlink(p)

def uninstall(purge=False, yes=False, ask=None):
    """Stop and remove user services, code, command link and caches; keep settings and state unless purge=True."""
    home, cfg = os.path.abspath(os.path.expanduser('~')), paths._config()
    if paths.get('EDITION') == 'private':     # not cfg: a host without paths.json is private by default, and that is the one to protect
        raise Refused('refusing to uninstall a private host edition (EDITION is set in ~/.config/avalon/paths.json or AVALON_EDITION; private when unset)')
    exp = lambda k, d: os.path.abspath(os.path.expanduser(cfg.get(k) or d))  # noqa: E731
    root = exp('ROOT', '~/.local/share/avalon')
    core, venv, wts, state = exp('CORE', f'{root}/core'), f'{root}/venv', exp('WORKTREES', f'{root}/worktrees'), exp('STATE', f'{root}/state')
    conf, priv, goals = f'{home}/.config/avalon', exp('PRIVATE', f'{home}/.config/avalon/private'), exp('GOAL_DATA', f'{home}/.local/share/avalon/goal-files')
    if any(p in ('/', home) for p in (root, core, state, conf)) or (not all(p.startswith(home + os.sep) for p in (root, core, state, conf)) and cfg.get('EDITION') != 'public'):
        raise Refused('refusing unsafe uninstall path')
    if not yes:
        q = 'Uninstall Avalon and remove settings and state too? [y/N] ' if purge else 'Uninstall Avalon (services, code, command link and caches; keeping settings and state)? [y/N] '
        with contextlib.suppress(EOFError):
            if (ask or input)(q).strip().lower() in ('y', 'yes'):
                q = ''
        if q:
            return {'aborted': True, 'removed': [], 'kept': []}
    removed, sysname = [], (subprocess.run(['uname', '-s'], capture_output=True, text=True).stdout.strip() or os.uname().sysname)
    if sysname == 'Darwin':
        for lbl in ('dev.avalon.scheduler', 'dev.avalon.usage', 'dev.avalon.quest-events', 'dev.avalon.site'):
            if os.path.lexists(pl := f'{home}/Library/LaunchAgents/{lbl}.plist'):
                with contextlib.suppress(OSError):
                    subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}/{lbl}'], capture_output=True)
                os.unlink(pl), removed.append(pl)
        if os.path.lexists(logs := f'{home}/Library/Logs/avalon'):
            _rm(logs), removed.append(logs)
    else:
        udir, live, ones = f'{home}/.config/systemd/user', ('avalon-scheduler.timer', 'avalon-usage.timer', 'avalon-quest-events.timer', 'avalon-site.service'), ('avalon-scheduler.service', 'avalon-usage.service', 'avalon-quest-events.service')
        if present := [f'{udir}/{n}' for n in (*live, *ones) if os.path.lexists(f'{udir}/{n}')]:
            with contextlib.suppress(OSError):
                subprocess.run(['systemctl', '--user', 'disable', '--now', *live], capture_output=True)
                subprocess.run(['systemctl', '--user', 'stop', *ones], capture_output=True)
            for p in present:
                os.unlink(p), removed.append(p)
            with contextlib.suppress(OSError):
                subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True)
    link = f'{home}/.local/bin/avalon'
    if os.path.islink(link) and os.path.abspath(os.path.join(os.path.dirname(link), os.readlink(link))) == f'{core}/bin/avalon':
        os.unlink(link), removed.append(link)
    for c in (f'{home}/.cache/avalon-cpu-slots', f'{home}/.cache/avalon-verify'):
        if os.path.lexists(c):
            _rm(c), removed.append(c)
    data = list(dict.fromkeys([conf, *([priv] if priv != conf and not priv.startswith(conf + os.sep) else []),
                               state, *([goals] if goals != state and not goals.startswith(state + os.sep) else [])]))
    for d in (wts, venv, core):
        if os.path.lexists(d) and (purge or not any(d == k or k.startswith(d + os.sep) for k in data)):
            _rm(d), removed.append(d)
    kept = [p for p in data if os.path.lexists(p) and not (purge and (_rm(p), removed.append(p)))]
    if os.path.isdir(root) and not os.listdir(root):
        os.rmdir(root)
    return {'removed': removed, 'kept': kept}

def _site_can_open(port):
    """Whether the running site answers /open without a code with its sign-in page (local_session.page)."""
    import http.client
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        c.request('GET', '/open')
        return b'<code>avalon open' in c.getresponse().read(8192)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        c.close()

def open_board(port=None, revoke=False):
    """Print a link that signs a browser in to the site of this install, and open it on a desktop (hub-web/avalon/local_session.py)."""
    sys.path.append(os.path.join(os.path.dirname(HERE), 'hub-web'))
    from avalon import local_session
    if not local_session.enabled():
        raise Refused('avalon open is only for a local install without a sign-in service (docs/security-model.md)')
    if revoke:
        local_session.revoke()
        return print('All browser sessions of this install have ended.')
    port = port or __import__('doctor').probe_site_port()
    try:
        paths.local_token(port=port)            # only asks who listens: a link must not go to the program of another account
    except paths.SiteDown:
        raise Refused(f'nothing listens on 127.0.0.1:{port}; avalon doctor says how to start the site')
    if not _site_can_open(port):                # e.g. a site that still runs the code from before an update: its answer to the link is a bare 401
        raise Refused(f'the site on 127.0.0.1:{port} does not know avalon open; it probably still runs an older version. Restart it, then try again: '
                      'run install.sh again, or stop the site and start it by hand (docs/install.md)')
    link = f'http://127.0.0.1:{port}/open?code={local_session.new_code()}'
    print(f'{link}\nThis link works once, for two minutes. Do not share it: it gives full use of the board.', flush=True)
    mac = os.uname().sysname == 'Darwin'
    tool = shutil.which('open' if mac else 'xdg-open')
    if tool and not os.environ.get('SSH_CONNECTION') and (mac or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        with contextlib.suppress(OSError):
            subprocess.Popen([tool, link], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

def _short(v, n=60):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n - 1] + '…'

def emit(obj, fmt, cols=(), wide=()):
    if fmt == 'json':
        return print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))
    if fmt == 'yaml':
        return print(_yaml().safe_dump(obj, allow_unicode=True, sort_keys=False, default_flow_style=False).rstrip())
    if not isinstance(obj, list):
        return print('\n'.join(f'{k}: {_short(v, 200)}' for k, v in obj.items() if v not in (None, [], {}, '')))
    cols = list(cols) + (list(wide) if fmt == 'wide' else [])
    cell = lambda r, c: '-' if r.get(c) is None else r[c][:8] if c == 'id' and fmt != 'wide' else _short(r[c])  # noqa: E731
    table = [[c.upper() for c in cols]] + [[cell(r, c) for c in cols] for r in obj]
    w = [max(len(row[i]) for row in table) for i in range(len(cols))]
    print('\n'.join('  '.join(x.ljust(w[i]) for i, x in enumerate(row)).rstrip() for row in table))

def main(argv=None):
    """0 on success, 1 on a refusal (printed as 'avalon: refused: ...')."""
    return _main(argv) or 0

def _main(argv=None):
    ap = argparse.ArgumentParser(prog='avalon', description=__doc__.splitlines()[0])
    ap.add_argument('-o', '--output', choices=('table', 'wide', 'json', 'yaml'), default='table')
    sub = ap.add_subparsers(dest='verb', required=True)
    g = sub.add_parser('get')
    g.add_argument('resource', choices=('quests', 'q', 'quest', 'blocked', 'events', 'ev', 'quota')), g.add_argument('id', nargs='?')
    g.add_argument('--state'), g.add_argument('--priority'), g.add_argument('-l', action='append', default=[])
    g.add_argument('--quest'), g.add_argument('--since'), g.add_argument('--action')
    sub.add_parser('describe').add_argument('resource', choices=('quest', 'q')).container.add_argument('id')
    sub.add_parser('logs').add_argument('id').container.add_argument('--fail', action='store_true', required=True, help='FAIL / ERROR / timed out lines')
    for p in (sub.add_parser('plan'), sub.add_parser('apply')):
        p.add_argument('-f', required=True), p.add_argument('--id'), p.add_argument('--why', default='')
    s = sub.add_parser('set')
    s.add_argument('what', choices=('priority',)), s.add_argument('id'), s.add_argument('value'), s.add_argument('--why', required=True)
    r = sub.add_parser('resume')
    r.add_argument('id'), r.add_argument('step'), r.add_argument('--cause', required=True), r.add_argument('--why', default=''), r.add_argument('--fresh', action='store_true')
    x = sub.add_parser('delete')
    x.add_argument('resource', choices=('quest', 'q')), x.add_argument('id'), x.add_argument('--reason', required=True)
    x.add_argument('--as', dest='as_', default='cancelled', choices=requests.CLOSE_AS), x.add_argument('--into')
    u = sub.add_parser('uninstall')
    u.add_argument('--yes', '-y', action='store_true', help='do not ask before uninstalling')
    u.add_argument('--purge', '--all', action='store_true', help='also remove settings and state')
    o = sub.add_parser('open', help='open the board of a local install in the browser')
    o.add_argument('--port', type=int, help='port of the site (default: the installed one)')
    o.add_argument('--revoke', action='store_true', help='end all browser sessions')
    a = ap.parse_args(argv)
    fmt, quest_res = a.output, a.resource in ('quests', 'q', 'quest') if a.verb == 'get' else False
    try:
        if a.verb == 'uninstall':
            res = uninstall(purge=a.purge, yes=a.yes)
            if fmt in ('json', 'yaml') or res.get('aborted'):
                return emit(res, fmt) if fmt in ('json', 'yaml') else print('nothing changed')
            kept = [f'kept settings and state ({len(res["kept"])}; pass --purge to remove):', *(f'  {p}' for p in res['kept'])] if res['kept'] else ['kept: none']
            return print('\n'.join([f'removed ({len(res["removed"])}):', *(f'  {p}' for p in res['removed']), *kept]))
        if a.verb == 'open':
            return open_board(a.port, a.revoke)
        if quest_res and not a.id:
            return emit(quests(a.state, a.priority, a.l), fmt, ('id', 'priority', 'state', 'step', 'title'), ('grade', 'chain', 'run'))
        if quest_res:
            qid = resolve(a.id)
            return emit(next((c for c in quests() if c['id'] == qid), None) or {'id': qid, 'state': 'not on the board'}, fmt)
        if a.verb == 'get' and a.resource == 'blocked':
            b = blocked()
            return emit(b, fmt) if fmt in ('json', 'yaml') else print('\n'.join(f'{why} ({len(ids)})\n  ' + ' '.join(i[:8] for i in ids)
                                                                           for why, ids in b.items()) or 'nothing queued')
        if a.verb == 'get' and a.resource in ('events', 'ev'):
            q = resolve(a.quest or a.id) if (a.quest or a.id) else None
            return emit(events(q, a.since, a.action), fmt, ('ts', 'id', 'action', 'step'), ('reason', 'actor'))
        if a.verb == 'get':
            return emit(quota(), fmt, ('vendor', 'window', 'used_pct', 'resets_at'), ('checked_at',))
        if a.verb == 'describe':
            return emit(describe(resolve(a.id)), fmt)
        if a.verb == 'logs':
            lines = fail_lines(resolve(a.id))
            return emit(lines, fmt) if fmt in ('json', 'yaml') else print('\n'.join(lines) or 'no FAIL lines')
        if a.verb in ('plan', 'apply'):
            card, qid = _load(a.f), resolve(a.id) if a.id else None
            if a.verb == 'plan':
                p = plan(card, qid)
                return emit(p, fmt) if fmt in ('json', 'yaml') else print('\n'.join(
                    [f'{"~ " + qid if qid else "+ new card"}'] + [f'  {c["field"]}: {_short(c["old"])} -> {_short(c["new"])}' for c in p['changes']]
                    + [f'  ! {e["path"]}: {e["message"]} ({e["hint"]})' for e in p['problems']] + [f'{len(p["changes"])} change(s), {len(p["problems"])} problem(s); nothing written']))
            return emit(apply(card, qid, a.why), fmt)
        if a.verb == 'set':
            t = set_priority(resolve(a.id), a.value, a.why)
            return emit({'id': t['id'], 'priority': t['priority']}, fmt)
        if a.verb == 'resume':
            import rescue
            return emit(rescue.resume(resolve(a.id), a.step, a.cause, a.why, _actor(), a.fresh), fmt, ('id', 'action', 'step'))
        if not a.reason.strip():
            raise Refused('delete needs a --reason')
        reason = f'{a.reason.strip()} [by {_actor()} via avalon cli]'   # requests.close keeps only the reason: put who in it
        t = requests.close(resolve(a.id), a.as_, reason, a.into, backlog_path=_backlog())
        return emit({'id': t['id'], 'closed_as': t['closed_as']}, fmt)
    except (Refused, ValueError, LookupError, RuntimeError, OSError) as e:
        print(f'avalon: refused: {e}', file=sys.stderr)
        return 1

if __name__ == '__main__':
    sys.exit(main())

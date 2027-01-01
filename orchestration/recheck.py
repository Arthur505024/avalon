"""A card was merged after a review by the same vendor: another vendor reviews it later, read-only. Nothing is held up or undone; a BLOCKER opens
a fix card. No result: again the next day, at most twice. Queue: <STATE>/recheck-queue.json = {'items', 'running', 'sent': {date: count},
'cards': fix cards that could not be opened yet}."""
import errno, json, os, re, subprocess, tempfile, time
import language, nightly, paths, quest_runner as qr

MAX_TRIES, TIMEOUT_S = 2, 15 * 60
ROOM = 64 * 1024                           # spaces kept in the queue file, so that it can still be written on a full disk
CARD_WAIT_S, CARD_RETRIES = 10 * 60, 6     # a fix card that could not be opened: again after 10, 20, 40 ... minutes
VERDICT_LINE = re.compile(r'^[\s*#>]*' + qr.VERDICT_RE.pattern, re.M)   # a verdict at the start of a line only, not one quoted in a message
BRIEF = {'what': '修正另一家補審時找到的問題', 'why': '原本只由同一家審查就合併了,另一家事後複查認為還有必須修的地方',
         'steps': ['讀補審列出的每個問題', '逐一修正並補上對應測試', '全部測試通過後交回審查'],
         'see': ['任務板上這張卡結案,補審提到的問題都有對應測試'], 'scope': '只改原卡動過的檔案'}

def _path():
    return os.path.join(paths.STATE, 'recheck-queue.json')

def _load():
    q = nightly.rjson(_path()) or {}
    return {'items': q.get('items') or [], 'running': q.get('running'), 'sent': q.get('sent') or {}, 'cards': q.get('cards') or [],
            **({'off_noted': True} if q.get('off_noted') else {})}

def _save(q):
    os.makedirs(os.path.dirname(_path()), exist_ok=True)
    try:
        nightly.wjson(_path(), dict(q, room=' ' * ROOM))
    except OSError as e:
        if e.errno not in (errno.ENOSPC, errno.EDQUOT):
            raise
        try:                                    # no room for a new file: write over the old one, in the blocks it already has
            os.unlink(f'{_path()}.{os.getpid()}.tmp')
        except FileNotFoundError:
            pass
        text = json.dumps(q, ensure_ascii=False).encode()
        with open(_path(), 'r+b', buffering=0) as f:
            size = os.fstat(f.fileno()).st_size
            if len(text) > size:
                raise
            f.write(text.ljust(size))           # same length: nothing of the old text is left, and the room stays for the next time
            os.fsync(f.fileno())

def _day(now, plus=0):
    return time.strftime('%Y-%m-%d', time.gmtime(now + 8 * 3600 + plus * 86400))   # date in Taipei

def _cfg():
    try:
        import scheduler
        return scheduler.load_config()
    except Exception:
        return None

def single_vendor(cfg):
    """True when the settings know only one vendor family (review order, ladder, matrix): nobody else can review. Settings not readable: False."""
    if not isinstance(cfg, dict):
        return False
    names = set(cfg.get('review_vendors') or []) | set(qr._ladder(cfg)['vendors'])
    for g in ('simple', 'dev', 'heavy'):
        names |= set(qr._review_vendors({'grade': g}, cfg))
    return len({qr._family(v, cfg) for v in names if v}) <= 1

def enqueue(st, now=None, cfg=None):
    """Called by done(): queue a merged card with a same-vendor review, once. Not with a single vendor (advance says so once)."""
    q = _load()
    if st.get('review_fallback') != 'same-vendor' or not st.get('merge_sha') or single_vendor(cfg or _cfg()) or \
            st['id'] in [i['id'] for i in q['items']] + [(q['running'] or {}).get('id')]:
        return False
    task = next((t for t in (nightly.rjson(qr.BACKLOG or nightly.BACKLOG) or {}).get('tasks', []) if t.get('id') == st['id']), {})
    project, repo = st.get('project') or task.get('project'), qr._repo(st)
    q['items'].append({'id': st['id'], 'merge_sha': st['merge_sha'], 'impl': (st.get('built_by') or [st.get('agent')])[0],
                       'reviewer': st.get('reviewed_by'), 'title': task.get('title') or '', 'files': st.get('files') or [],
                       'grade': task.get('grade') or st.get('grade') or 'dev', 'queued_at': int(now or time.time()),
                       **({'project': project} if project and project != qr.projects.DEFAULT else {}),
                       **({'repo': repo} if repo != qr.MAIN else {})})
    _save(q)
    return True

def _vendor(item, cfg, quota_ok, now):
    import decide
    return next((v for v in qr._review_vendors({'grade': item.get('grade')}, cfg) if qr._family(v, cfg) != qr._family(item.get('impl'), cfg) and quota_ok.get(v)
                 and decide.gate(v, '5h', 'simple', now=now, cfg=cfg).get('ok')), None)

def _diff(item):
    """(diff, files left out) of the merge, from the review step (_review_diff in steps/review.py: whole files, the others named with their size).
    That one compares the target branch with the branch of a work copy, but here the merge is on the target branch already. So it reads a short-lived
    clone that borrows the objects of the repository, with the two branches set to the commit before the merge and to the merge.
    git or the disk fails: ('', None)."""
    st, diff, omitted = {'wt': 'recheck'}, '', []
    try:
        with tempfile.TemporaryDirectory() as st['repo']:
            qr._git('clone', '-q', '--bare', '--shared', '--no-tags', qr._repo(item), st['repo'])
            for branch, rev in ((qr._target(st), f'{item["merge_sha"]}^1'), ('avalon/recheck', item['merge_sha'])):
                qr._rgit(st, 'update-ref', f'refs/heads/{branch}', rev)
            diff, omitted = qr._review_diff(st)
    except (OSError, subprocess.SubprocessError):
        pass
    return diff, omitted if diff or omitted else None

def _left_out(item, omitted, t):
    """The note on files whose text is not in the prompt. It sends the reviewer to the merge: the current folder has moved on since then."""
    if omitted is None:
        rows = '\n'.join(f'- {qr.shown(f)}' for f in item.get('files') or [])
        return t['recheck_no_diff'].format(rows=rows, sha=item['merge_sha'])
    return qr._omitted_note(omitted, {'omitted': t['recheck_omitted'].replace('{sha}', item['merge_sha'])})

def _start(q, item, v, now):
    sha, (diff, omitted) = item['merge_sha'], _diff(item)
    work = language.work_language(item)
    body = (language.prompts(work)['recheck'].format(id=item['id'], title=item.get('title') or '', sha=sha)
            + language.review_bundle(work, language.interface_language())[0] + f'\n\ndiff({sha}^1..{sha}):\n{diff}\n{_left_out(item, omitted, language.prompts(work))}')
    st = {'id': item['id'], 'step': 'recheck', 'round': item.get('tries', 0) + 1}
    q['items'].remove(item)                     # note it as running before the start: a failed write must not send it twice
    q['running'], q['sent'] = dict(item, vendor=v, pid=None, log=None, step_started=int(now)), {_day(now): q['sent'].get(_day(now), 0) + 1}
    _save(q)
    who = ['claude', '--model', 'sonnet'] if v == 'claude' else [v]          # as in _reviewer: codex default, claude at least sonnet
    qr.launch(st, [qr.DISPATCH, 'ask', *who, '--from', 'scheduler', '--mode', 'read', '--kind', 'review',
                   '--request', f'recheck:{item["id"]}', '--dir', qr._repo(item), '--work-language', work,
                   '--timeout', str(TIMEOUT_S - qr.GRACE_S), '--title-stdin', '--', '-'],
              qr.safe_title(item['id'], f'QUEST {item["id"]} recheck', body) + '\n' + body, now=now)
    q['running'].update(pid=st['pid'], pid_born=st.get('pid_born'), log=st['log'], step_started=st['step_started'])
    return {'id': item['id'], 'action': 'recheck', 'step': 'start', 'reason': f'cross-vendor recheck by {v} of merge {sha[:7]}'}

def _fix_card(item, blockers):
    import requests
    t = language.prompts(language.work_language(item))
    root = requests._root(item.get('project'))              # a file whose folder is gone cannot be in a scope: the whole card would be refused
    files = [f for f in item.get('files') or [] if os.path.isdir(os.path.join(root, os.path.dirname(f)))]
    # The merge is in the request id: a card merged again after a reject gets a fix card of its own (an id has at most 64 characters)
    return requests.submit(f'recheck-{item["id"][:43]}-{item["merge_sha"][:12]}', t['fix_title'].format(title=item.get('title') or item['id'])[:200],
                           t['fix_note'].format(id=item['id'], sha=item['merge_sha']) + '\n'.join(blockers),
                           'scheduler', region='hub', backlog_path=qr.BACKLOG, allowed_paths=files,
                           done_when=t['fix_done'] + '\n'.join(blockers), verify=t['fix_verify'],
                           brief=dict(BRIEF), grade=item.get('grade') or 'dev', priority='P1', project=item.get('project'),
                           grows_from={'id': item['id']},      # its goal as the work list has it then, not as it was queued
                           block=False).get('backlog_id')      # a held lock is an error here, tried again later: the tick must not wait for it

def _open_card(q, job, now):
    """Open the fix card of a reject ({'item', 'blockers', 'tries'}). Refused: said once. Any other error: kept in the queue file and tried
    again later. Never raises, so the other rechecks go on."""
    item, blockers, tries = job['item'], job['blockers'], job.get('tries', 0)
    act = {'id': item['id'], 'action': 'recheck'}
    try:
        return [dict(act, step='fix_card', reason=f'opened fix card {_fix_card(item, blockers)} for {len(blockers)} blocker(s)')]
    except Exception as e:
        err, left = f'{type(e).__name__}: {e}'[:300], '; still to fix: ' + ' | '.join(blockers)
        if isinstance(e, (ValueError, LookupError)) and not isinstance(e, json.JSONDecodeError):    # a cut-off file is no refusal
            return [dict(act, step='fix_card_refused', reason=f'no fix card, it was refused: {err}{left}')]
        if tries >= CARD_RETRIES:
            return [dict(act, step='fix_card_gave_up', reason=f'no fix card, gave up after {tries} more tries: {err}{left}')]
        q['cards'].append(dict(job, tries=tries + 1, next_at=int(now) + CARD_WAIT_S * 2 ** tries))
        return [] if tries else [dict(act, step='fix_card_wait', reason=f'fix card not opened yet, trying again later: {err}')]

def _retry_cards(q, now):
    due = [j for j in q['cards'] if j['next_at'] <= now]
    q['cards'] = [j for j in q['cards'] if j['next_at'] > now]
    acts = [a for j in due for a in _open_card(q, j, now)]
    if due:
        _save(q)
    return acts

def _finish(q, now):
    run = q['running']
    if not run.get('log') and now - (run.get('step_started') or now) <= TIMEOUT_S + qr.GRACE_S:
        return []                               # noted, but no log (a write failed): wait for the timeout
    rc = qr.poll(run, TIMEOUT_S + qr.GRACE_S, now)
    if rc is None:
        return []
    item, act = {k: v for k, v in run.items() if k not in ('vendor', 'pid', 'pid_born', 'log', 'step_started')}, {'id': run['id'], 'action': 'recheck'}
    text = qr._tail(run.get('log'), 400)
    found = VERDICT_LINE.findall(text) if rc == 0 else []      # a failed job has no result
    blockers = [l.strip() for l in text.splitlines() if l.strip().startswith('BLOCKER:')]
    if found and found[-1] == 'ACCEPT':
        out = [dict(act, step='accept', reason=f'cross-vendor recheck by {run["vendor"]} ACCEPT; closed')]
    elif found and blockers:
        out = [dict(act, step='reject', reason=f'cross-vendor recheck by {run["vendor"]} REJECT: ' + ' | '.join(blockers)),
               *_open_card(q, {'item': item, 'blockers': blockers}, now)]
    else:
        item['tries'] = item.get('tries', 0) + 1
        why = 'timed out' if rc == 'timeout' else f'exited {rc}' if rc != 0 else 'no VERDICT' if not found else 'REJECT without BLOCKER'
        if item['tries'] >= MAX_TRIES:
            out = [dict(act, step='gave_up', reason=f'recheck {why}; gave up after {item["tries"]} tries')]
        else:
            q['items'].append(dict(item, not_before=_day(now, 1)))
            out = [dict(act, step='retry', reason=f'recheck {why}; back in queue, retry tomorrow')]
    q['running'] = None
    return out

def advance(cfg, quota_ok, busy, now):
    """Once a tick: collect the result; if none runs, start one when the conditions allow it. Errors become actions, nothing is raised."""
    acts = []
    try:
        q = _load()
        acts += _retry_cards(q, now)
        if single_vendor(cfg):                  # only one vendor: say so once, then do nothing
            if q.get('off_noted'):
                return acts
            q['off_noted'] = True
            _save(q)
            vs = sorted(set(cfg.get('review_vendors') or []) | set(qr._ladder(cfg)['vendors'])) or ['?']
            return acts + [{'id': None, 'action': 'recheck', 'step': 'off',
                            'reason': f'cross-vendor recheck is off: only one vendor ({", ".join(vs)}) is configured'}]
        if q.pop('off_noted', None):            # there are others again: next time say it again
            _save(q)
        if q['running']:
            acts += _finish(q, now)
            _save(q)
        per_day = int((cfg.get('recheck') or {}).get('per_day', 3))
        if q['running'] or len(busy) >= cfg.get('wip_live', 1) or q['sent'].get(_day(now), 0) >= per_day:
            return acts
        for item in [i for i in q['items'] if i.get('not_before', '') <= _day(now)]:
            v = _vendor(item, cfg, quota_ok or {}, now)
            if v:
                acts.append(_start(q, item, v, now))
                _save(q)
                break
    except Exception as e:
        acts.append({'id': None, 'action': 'recheck', 'step': 'error', 'reason': f'recheck error: {type(e).__name__}: {e}'[:500]})
    return acts

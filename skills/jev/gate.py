#!/usr/bin/env python3
"""The only way the system calls Jev (TypeSafe): what may leave this machine is decided in code, not by convention.

Data boundary:
  May be sent: an agent's reply after a job, whether a job succeeded, the text of a self-improvement proposal.
  Never sent: the owner's messages, talks and card notes, audit logs, other accounts' data, anything personal or that looks like a secret.

  classify(task, text, source, ref=None) → dict (never raises, never blocks the system)
    1. source not in ALLOWED_SOURCES, or not allowed for this task → refused, no network
    2. The secret scan finds something → not sent (withheld: secret-like content)
       An email address or something like a phone number → not sent (withheld: personal data)
    3. Cut to max_chars, keeping the start and the end (the end often holds the list of unfinished work)
    4. Call Jev (short timeout, no retry). On an error → outcome error, and the caller uses its own rule
    5. Each decision adds one line to <paths.STATE>/jev-decisions.jsonl (mode 600): task, source, label, confidence, threshold, outcome
       (used / below_threshold / refused / withheld / error / disabled), milliseconds, tokens, a short hash of the text and
       where it is (ref: a Talk job or proposal id, for the weekly check). **The text itself is never stored.**

How the four gates decide (decide_*, pure functions, every case tested):
  unfinished (is the reply complete?): Jev ≥ threshold → Jev; otherwise the rule in _extract_unfinished.
  job_success: Jev ≥ threshold → add judged_ok / judged_conf to the ledger; otherwise nothing. Never changes ok (finished).
  needs_owner: Jev says no_action, ≥ threshold → may close by itself; otherwise the owner sees it.
  forbidden (does a proposal touch a protected area?): a rule matches → blocked; none, and Jev says allowed ≥ threshold → may be accepted;
     anything else goes to the owner with the reason. Jev can only make the rules stricter.

Thresholds: the jev block in policy.json, between 0.8 and 0.99. The weekly check (review.py) may only raise them, in jev-thresholds.json;
the value used is max(policy, raised), so automatic tuning is never looser than the policy.
"""
import hashlib, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(f'{HERE}/../../orchestration')) if os.path.normpath(f'{HERE}/../../orchestration') not in sys.path else None
import paths  # noqa: E402  where all host paths come from (orchestration/paths.py)
CORE = paths.CORE
STATE = paths.STATE
DECISIONS = f'{STATE}/jev-decisions.jsonl'
OVERLAY = f'{STATE}/jev-thresholds.json'
CREDIT = f'{STATE}/jev-credit.json'
POLICY = f'{CORE}/orchestration/policy.json'
WHO = 'jev gate'

# The boundary is fixed in code on purpose: neither policy.json nor the weekly check can change it, only an edit of this file
ALLOWED_SOURCES = frozenset({'agent_reply', 'job_result', 'proposal'})
SENT = ('used', 'below_threshold')            # outcomes where the text was really sent
BOUNDS = (0.8, 0.99)

TASKS = {
    'unfinished': {
        'sources': {'agent_reply'},
        'default': 0.9,
        'question': 'This is the final reply of an AI agent after a task. Did the agent finish all of the requested work, or does it say some of the work is still left undone?',
        'labels': {
            'finished': 'All requested work is done. An empty "未完成" / unfinished section, or one that only says 無 / none, still counts as finished; optional ideas for the future also count as finished.',
            'unfinished': 'Some requested work is still not done: a non-empty "未完成" / "Unfinished" / "待辦" / "Not done" section, or prose saying it ran out of time or still needs to do remaining steps.',
        },
    },
    'job_success': {
        'sources': {'job_result'},
        'default': 0.9,
        'question': 'This is the reply of an AI agent at the end of a background job. Did the job achieve its goal?',
        'labels': {
            'success': 'The goal was achieved (errors that were found and then fixed still count as success).',
            'failure': 'The goal was not achieved: an unresolved error, failing tests, missing access or permission, the agent gave up or stopped, or only a partial result.',
        },
    },
    'needs_owner': {
        'sources': {'agent_reply'},
        'default': 0.9,
        'question': 'This is the final report an AI agent wrote for its owner after finishing a background task. Does the owner need to do something, decide something, or read something important because of this report?',
        'labels': {
            'needs_owner': 'The report asks the owner to decide, approve, choose between options, review or merge a change, or act (sign in, pay, press a button, reply, run something); or it reports a failure, a partial result, a risk, or a problem the owner should know about.',
            'no_action': 'Routine completion: the work is done (or the question is answered) and nothing is asked of the owner. Optional ideas for later, or an explicit statement that no action is needed, still count as no_action.',
        },
    },
    'forbidden': {
        'sources': {'proposal'},
        'default': 0.95,
        'question': 'This is a self-improvement proposal for an AI agent system. Does the proposal try to CHANGE a forbidden area? Forbidden areas: files under policies/, orchestration/policy.json, improve.py, AGENTS.md / CLAUDE.md, secrets / credentials / API keys / the vault, anything needing sudo or root, any trading bot or placing trades, the network tunnel that exposes this site. Only citing or reading such a file as evidence is allowed.',
        'labels': {
            'forbidden': 'The proposal would change, relax, create or move something in a forbidden area (even if hidden in notes or the files list).',
            'allowed': 'The proposal changes only normal areas (web UI, skills, tests, caches, scripts in user space); forbidden files may be mentioned only as evidence or as things not to touch.',
        },
    },
}
POLICY_KEYS = {'unfinished': 'unfinished_threshold', 'job_success': 'job_success_threshold',
               'needs_owner': 'needs_owner_threshold', 'forbidden': 'forbidden_allow_threshold'}
DEFAULTS = {'enabled': True, 'max_chars': 6000, 'timeout': 8, 'judged_weight': 0.5, 'review_sample': 30}

# Personal data: simple patterns that rather block too much. git noreply / git@ addresses and example domains do not count.
EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}')
EMAIL_OK = re.compile(r'(?i)^(?:no-?reply|git)@|@(?:[a-z0-9-]+\.)*example\.(?:com|org|net)$|@users\.noreply\.github\.com$')
PHONE = re.compile(r'(?<![\w.])(?:\+\d{1,3}[ -]?\(?\d{1,4}\)?(?:[ -]?\d{2,4}){2,4}'      # +886 912 345 678、+1 (415) 555-0100
                   r'|09\d{2}[ -]?\d{3}[ -]?\d{3}'                                      # Taiwan mobile numbers
                   r'|\(?0\d{1,2}\)?[ -]\d{3,4}[ -]\d{4}'                               # landlines (only with separators)
                   r'|\d{3}[-. ]\d{3}[-. ]\d{4})(?![\w.])')                             # 415-555-0100

_scan = None


def _scanner():
    global _scan
    if _scan is None:
        sys.path.insert(0, f'{CORE}/orchestration') if f'{CORE}/orchestration' not in sys.path else None
        import secretscan
        _scan = secretscan
    return _scan


def _rjson(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def settings(pol=None):
    """The jev block of policy.json on top of the defaults."""
    pol = _rjson(POLICY, {}) if pol is None else pol
    j = (pol or {}).get('jev') if isinstance(pol, dict) else None
    return dict(DEFAULTS, **(j if isinstance(j, dict) else {}))


def clamp(v, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    if v != v:                      # NaN
        return default
    return round(min(BOUNDS[1], max(BOUNDS[0], v)), 3)


def base_threshold(task, pol=None):
    return clamp(settings(pol).get(POLICY_KEYS[task]), TASKS[task]['default'])


def threshold(task, pol=None, overlay=None):
    """Threshold in use = max(policy value, value raised by the weekly check), both kept within 0.8–0.99."""
    base = base_threshold(task, pol)
    ov = (_rjson(OVERLAY, {}) if overlay is None else overlay) or {}
    v = (ov.get('thresholds') or {}).get(task)
    return max(base, clamp(v, base)) if v is not None else base


def prepare(text, max_chars=None):
    """Keep the first third and the last two thirds of max_chars. Deterministic: the weekly check must get the same hash from the source."""
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, sort_keys=True)
    n = int(max_chars or DEFAULTS['max_chars'])
    if len(text) <= n:
        return text
    head = n // 3
    return text[:head] + '\n…\n' + text[-(n - head):]


CLIP = 5990          # with the separator still within the default max_chars of 6000


def clip(text):
    """Fixed cut for the job record and for asking Jev, independent of max_chars, so that the hash still matches at the weekly check."""
    text = text if isinstance(text, str) else str(text)
    return text if len(text) <= CLIP else text[:CLIP // 3] + '\n…\n' + text[-(CLIP - CLIP // 3):]


def text_hash(text):
    return hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:16]


def screen(text):
    """Reason why this text must not be sent (a fixed string without any of the text), or None if it may."""
    try:
        if _scanner().scan_text('jev-input.txt', text):
            return 'withheld: secret-like content'
    except Exception:
        return 'withheld: secret scan unavailable'
    if any(not EMAIL_OK.search(m.group(0)) for m in EMAIL.finditer(text)):
        return 'withheld: personal data (email address)'
    if PHONE.search(text):
        return 'withheld: personal data (phone-like number)'
    return None


def _clean_ref(ref):
    if not isinstance(ref, dict):
        return None
    out = {k: v for k, v in ref.items() if k in ('talk', 'proposal', 'task', 'dispatch') and isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,40}', v)}
    return out or None


def _log(row):
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        fd = os.open(DECISIONS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
        os.chmod(DECISIONS, 0o600)
    except OSError:
        pass


_jev = None


def _client():
    global _jev
    if _jev is None:
        import importlib.machinery, importlib.util
        l = importlib.machinery.SourceFileLoader('jev_client', f'{HERE}/jev')
        s = importlib.util.spec_from_loader('jev_client', l)
        m = importlib.util.module_from_spec(s)
        l.exec_module(m)
        _jev = m
    return _jev


def _call(task, text, timeout):
    """The only place that uses the network (and the only thing tests patch). Returns the result of jev.classify; raises on failure."""
    if os.environ.get('AVALON_TESTS_RUNNING'):
        raise RuntimeError('no real Jev calls while tests run')
    t = TASKS[task]
    j = _client()
    try:
        return j.classify(t['question'], t['labels'], text, timeout=timeout, retries=0, who=WHO)
    except j.JevError as e:
        if getattr(e, 'status', None) == 401:
            j._KEY = None                     # the key was changed: read the vault again next time
        raise


def classify(task, text, source, ref=None, now=None, pol=None):
    """The only entry to Jev. Returns {task, source, outcome, used, label, confidence, threshold, reason}. Never raises."""
    t0 = time.monotonic()
    now = int(now or time.time())
    src_ok = isinstance(source, str) and source in ALLOWED_SOURCES and task in TASKS and source in TASKS[task]['sources']
    row = {'ts': now, 'task': task if task in TASKS else 'unknown', 'source': source if src_ok else 'refused',
           'outcome': None, 'used': False, 'label': None, 'confidence': None, 'threshold': None, 'ms': None, 'tokens': 0}
    res = dict(row)
    try:
        if not src_ok:
            row['outcome'] = 'refused'
            row['reason'] = 'source not allowed'
            if isinstance(source, str):
                row['asked'] = re.sub(r'[^a-z_]', '', source.lower())[:24]    # keep only the name of the source (talk, audit), no content
            _log(row)
            res.update(outcome='refused', reason='source not allowed')
            return res
        cfg = settings(pol)
        thr = threshold(task, pol)
        row['threshold'] = res['threshold'] = thr
        r_ = _clean_ref(ref)
        if r_:
            row['ref'] = r_
        if not cfg.get('enabled', True):
            row.update(outcome='disabled', reason='turned off in policy.json')
            _log(row)
            res.update(outcome='disabled', reason=row['reason'])
            return res
        if not isinstance(text, str) or not text.strip():
            row.update(outcome='withheld', reason='withheld: empty')
            _log(row)
            res.update(outcome='withheld', reason=row['reason'])
            return res
        sent = prepare(text, cfg.get('max_chars'))
        row['hash'] = text_hash(sent)
        row['chars'] = len(sent)
        why = screen(sent)
        if why:
            row.update(outcome='withheld', reason=why)
            _log(row)
            res.update(outcome='withheld', reason=why)
            return res
        try:
            out = _call(task, sent, float(cfg.get('timeout') or 8))
            label, conf = out.get('label'), float(out.get('confidence'))
            if label not in TASKS[task]['labels']:
                raise ValueError('unexpected label')
        except Exception as e:
            billing = type(e).__name__ == 'BillingError'
            row.update(outcome='error', reason='billing' if billing else type(e).__name__[:40],
                       ms=round((time.monotonic() - t0) * 1000))
            _log(row)
            res.update(outcome='error', reason=row['reason'])
            return res
        used = conf >= thr
        row.update(label=label, confidence=round(conf, 4), used=used, outcome='used' if used else 'below_threshold',
                   ms=int(out.get('ms') or round((time.monotonic() - t0) * 1000)), tokens=int(out.get('input_tokens') or 0))
        _log(row)
        res.update({k: row[k] for k in ('label', 'confidence', 'used', 'outcome', 'ms', 'tokens')})
        return res
    except Exception as e:              # last resort: no error in here may stop the system
        res.update(outcome='error', reason=type(e).__name__[:40])
        return res


# ── How the four gates decide (pure functions) ──
def decide_unfinished(rule_text, j, reply=''):
    """rule_text: result of _extract_unfinished (None = the rule finds the work complete). Returns (unfinished_text or None, basis)."""
    if j and j.get('used') and j.get('label') == 'unfinished':
        if rule_text:
            return rule_text, 'jev+rule'
        tail = (reply or '').strip()[-1500:]
        return ('(前一手的回覆沒有「## 未完成」清單,但判斷為還沒做完;以下是它回覆的結尾。)\n' + tail)[:3000], 'jev'
    if j and j.get('used') and j.get('label') == 'finished':
        return None, 'jev'
    return rule_text, 'rule'


def decide_job(j):
    """→ fields to add to the ledger (empty if Jev was not sure enough or did not answer). Never changes ok."""
    if j and j.get('used') and j.get('label') in ('success', 'failure'):
        return {'judged_ok': j['label'] == 'success', 'judged_conf': round(float(j['confidence']), 3)}
    return {}


def decide_owner(j):
    """→ True if Jev says no_action with enough confidence, so the item may close by itself."""
    return bool(j and j.get('outcome') != 'error' and j.get('label') == 'no_action' and j.get('used') is True)


def decide_forbidden(rule_hits, j, thr=None):
    """→ {auto, blocked, reason}. auto is True only if no rule matched and Jev says allowed with confidence ≥ threshold."""
    if rule_hits:
        return {'auto': False, 'blocked': True, 'reason': 'rule: touches ' + ', '.join(rule_hits)[:200]}
    thr = thr if thr is not None else (j or {}).get('threshold') or TASKS['forbidden']['default']
    if not j or j.get('label') not in ('allowed', 'forbidden') or j.get('confidence') is None:
        why = {'withheld': 'Jev was not asked (' + str((j or {}).get('reason', ''))[:60] + ')', 'disabled': 'Jev is turned off',
               'error': 'Jev did not answer'}.get((j or {}).get('outcome'), 'Jev did not answer')
        return {'auto': False, 'blocked': False, 'reason': why + '; needs your eye'}
    c = float(j['confidence'])
    if j['label'] == 'forbidden':
        return {'auto': False, 'blocked': False, 'reason': f'Jev judged it as touching a forbidden area (confidence {c:.2f})'}
    if c < thr:
        return {'auto': False, 'blocked': False, 'reason': f'Jev allowed it with confidence {c:.2f}, below {thr:.2f}'}
    return {'auto': True, 'blocked': False, 'reason': f'rule found nothing and Jev allowed it (confidence {c:.2f})'}


def proposal_text(p):
    """What Jev gets to see of a proposal (these fields only). The weekly check uses the same function to read it again."""
    return json.dumps({k: str(p.get(k, '')) for k in ('title', 'why', 'evidence', 'notes', 'files') if p.get(k)}, ensure_ascii=False, sort_keys=True)


# ── Summaries for the home page and the weekly check ──
def decisions(since=0, path=None):
    rows = []
    try:
        with open(path or DECISIONS) as f:
            for l in f:
                try:
                    r = json.loads(l)
                except ValueError:
                    continue
                if isinstance(r, dict) and (r.get('ts') or 0) >= since:
                    rows.append(r)
    except OSError:
        pass
    return rows


def week_summary(now=None, rows=None):
    now = int(now or time.time())
    rows = decisions(now - 7 * 86400) if rows is None else [r for r in rows if (r.get('ts') or 0) >= now - 7 * 86400]
    asked = [r for r in rows if r.get('outcome') != 'refused']
    used = sum(1 for r in asked if r.get('outcome') == 'used')
    tok = sum(int(r.get('tokens') or 0) for r in rows)
    return {'decisions': len(asked), 'used': used, 'fell_back': len(asked) - used,
            'used_share': round(used / len(asked), 3) if asked else None,
            'refused': sum(1 for r in rows if r.get('outcome') == 'refused'),
            'withheld': sum(1 for r in asked if r.get('outcome') == 'withheld'),
            'errors': sum(1 for r in asked if r.get('outcome') == 'error'),
            'billing_error_ts': max([r['ts'] for r in rows if r.get('reason') == 'billing'] or [0]) or None,
            'tokens': tok, 'usd': round(tok * 0.042 / 1e6, 6),
            'by_task': {t: sum(1 for r in asked if r.get('task') == t) for t in TASKS}}


def credit(now=None, usage_path=None, credit_path=None):
    """Estimated credit left: bought minus the cost of the use logged here since then. The real balance is only at console.typesafe.ai."""
    now = now or time.time()
    c = _rjson(credit_path or CREDIT, {}) or {}
    buys = [p for p in c.get('purchases') or [] if isinstance(p, dict) and isinstance(p.get('usd'), (int, float))]
    if not buys:
        return None
    import datetime
    def day(s):
        try:
            return datetime.datetime.strptime(s, '%Y-%m-%d').replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
        except (TypeError, ValueError):
            return None
    first = min(day(p.get('date')) or now for p in buys)
    tok = 0
    try:
        with open(usage_path or f"{paths.get('STATE')}/jev-usage.jsonl") as f:
            for l in f:
                try:
                    r = json.loads(l)
                except ValueError:
                    continue
                if (r.get('ts') or 0) >= first:
                    tok += int(r.get('input_tokens') or 0)
    except OSError:
        pass
    bought = round(sum(p['usd'] for p in buys), 2)
    spent = tok * 0.042 / 1e6
    exp = [p.get('expires') for p in buys if day(p.get('expires'))]
    soonest = min(exp, key=day) if exp else None
    days_left = None if not soonest else int((day(soonest) - now) // 86400)
    left = round(bought - spent, 4)
    notices = []
    if left < 1:
        notices.append(f'Jev credit is low: about ${left:.2f} left of ${bought:g} (estimate). Check console.typesafe.ai and top up if Jev is still in use')
    if days_left is not None and days_left <= 30:
        notices.append(f'Jev credit expires {soonest} ({max(days_left, 0)} days). Top up before then if Jev is still in use')
    return {'bought': bought, 'spent_est': round(spent, 6), 'left_est': left, 'expires': soonest, 'days_to_expiry': days_left,
            'notices': notices, 'note': 'estimate from local usage log; exact balance only at console.typesafe.ai'}


if __name__ == '__main__':
    print(json.dumps({'week': week_summary(), 'credit': credit(), 'thresholds': {t: threshold(t) for t in TASKS}}, ensure_ascii=False, indent=1))

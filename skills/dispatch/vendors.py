"""Shared helpers for Codex (OpenAI) and Grok (xAI), used by dispatch, the site, decide.py, models.py and the sign-in checks.

Standard library only. Nothing here returns or prints credentials: only whether signed in, when renewed, the plan, a short account name.

  quota    codex_quota()   account/rateLimits/read of codex app-server (uses no quota). Fallback: the latest rate_limits event in
                         ~/.codex/sessions/**/rollout-*.jsonl. Common format, windows: 5h / week.
         grok_quota()    _x.ai/billing of grok agent stdio (the weekly SuperGrok quota). Fallback: `grok usage --json`.
  output   parse_codex_jsonl() / parse_grok_json(): reply, conversation id, tokens, error message.
  errors   classify(text, patterns): not_found / unauthorized / quota_exhausted / rate_limited.
  pauses   mark_exhausted() / exhausted_until(): after a quota error, no jobs until the reset (if unknown: next midnight, UTC+8);
         release_if_reset(): lifted earlier when a newer reading shows quota again.
  sign-in  local_login(provider): this account's own file, metadata only. parse_device_auth(): URL and one-time code on a sign-in screen.
"""
import contextlib, datetime, fcntl, glob, json, math, os, re, signal, stat, subprocess, sys, threading, time

_ORCH = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../../orchestration'))
if _ORCH not in sys.path:
    sys.path.append(_ORCH)      # last, so it does not hide the caller's own modules (the site, for example)
import paths  # noqa: E402  where all host paths come from

STATE = paths.STATE
LOCAL_MODEL = paths.LOCAL_MODEL     # the local model set for this host; read once at import, the settings file is not read again
USAGE_DIR = f'{STATE}/usage'
TZ = datetime.timezone(datetime.timedelta(hours=8))

# Sign-in file of each vendor (from their docs: OpenAI ~/.codex/auth.json, xAI ~/.grok/auth.json, both mode 600)
AUTH_FILES = {'codex': ('CODEX_HOME', '.codex', 'auth.json'), 'grok': ('GROK_HOME', '.grok', 'auth.json')}
WINDOW_NAMES = {300: '5h', 10080: 'week'}
ANSI = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(\x07|\x1b\\)')


def _now():
    return time.time()


def _rjson(p):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _wjson(p, obj):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = f'{p}.{os.getpid()}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _bin(name):
    """Look on PATH only, never fall back to a real binary: in tests, PATH holds only fakes and system folders."""
    from shutil import which
    return which(name)


def next_midnight_taipei(now=None):
    d = datetime.datetime.fromtimestamp(now or _now(), TZ) + datetime.timedelta(days=1)
    return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


# ── Quota: codex ──
def _window(w, name_hint=None):
    """Accepts the spelling of app-server (camelCase) and of the session files (snake_case). None if it makes no sense."""
    if not isinstance(w, dict):
        return None
    used = w.get('usedPercent', w.get('used_percent'))
    mins = w.get('windowDurationMins', w.get('window_minutes'))
    reset = w.get('resetsAt', w.get('resets_at'))
    if not isinstance(used, (int, float)) or isinstance(used, bool):
        return None
    name = WINDOW_NAMES.get(mins) if isinstance(mins, int) and not isinstance(mins, bool) else name_hint    # never guess an unknown length
    if not name:
        return None
    if isinstance(reset, str):
        try:
            reset = int(datetime.datetime.fromisoformat(reset.replace('Z', '+00:00')).timestamp())
        except ValueError:
            reset = None
    if not (isinstance(reset, (int, float)) and reset > 86400):
        reset = None
    return {'name': name, 'used_pct': round(max(0.0, min(100.0, float(used))), 1), 'resets_at': int(reset) if reset else None}


def codex_windows(rl):
    """rateLimits object → [{name, used_pct, resets_at}]. primary is usually 5 hours and secondary the week; windowDurationMins decides."""
    if not isinstance(rl, dict):
        return []
    out = []
    for key, hint in (('primary', '5h'), ('secondary', 'week')):
        w = _window(rl.get(key), hint)
        if w and w['name'] not in {x['name'] for x in out}:
            out.append(w)
    return out


def app_server_rpc(requests, timeout=25, binary=None, env=None, cwd=None):
    """Run `codex app-server` once (stdio, one JSON per line): send initialize and the requests, stop when every id has an answer.
    Returns {id: response dict}, or {} on any failure. Uses no shell and puts nothing on the command line."""
    binary = binary or _bin('codex')
    if not binary:
        return {}
    msgs = [{'id': 0, 'method': 'initialize', 'params': {'clientInfo': {'name': 'avalon', 'version': '1'}}}, {'method': 'initialized'}]
    msgs += [{'id': i + 1, **r} for i, r in enumerate(requests)]
    want = set(range(len(requests) + 1))
    got = {}
    try:
        pr = subprocess.Popen([binary, 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, env=env, cwd=cwd or os.path.expanduser('~'), start_new_session=True)
    except OSError:
        return {}
    timer = threading.Timer(timeout, lambda: _killpg(pr))
    timer.daemon = True
    timer.start()
    try:
        pr.stdin.write(''.join(json.dumps(m) + '\n' for m in msgs))
        pr.stdin.flush()
        for line in pr.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if isinstance(m, dict) and m.get('id') in want and ('result' in m or 'error' in m):
                got[m['id']] = m
                if want <= set(got):
                    break
    except (OSError, ValueError):
        pass
    finally:
        timer.cancel()
        _killpg(pr)
    return {k - 1: v for k, v in got.items() if k}


def _killpg(pr):
    try:
        os.killpg(pr.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        pr.wait(timeout=5)
    except Exception:
        pass


def codex_session_quota(home=None, max_files=20):
    """The last event with rate_limits in the newest codex session files (written by codex itself; only the numbers are read)."""
    home = home or os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    files = sorted(glob.glob(f'{home}/sessions/**/*.jsonl', recursive=True), key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)[-max_files:]
    for path in reversed(files):
        try:
            lines = open(path, errors='replace').read().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if 'rate_limits' not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            p = ev.get('payload') if isinstance(ev.get('payload'), dict) else ev
            rl = p.get('rate_limits') if isinstance(p, dict) else None
            w = codex_windows(rl)
            if w:
                ts = ev.get('timestamp')
                try:
                    ts = int(datetime.datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp()) if isinstance(ts, str) else int(os.path.getmtime(path))
                except ValueError:
                    ts = int(os.path.getmtime(path))
                return {'windows': w, 'checked_at': ts, 'source': 'session-file'}
    return None


# The start gate accepts readings of up to 30 minutes (decide.GATE_STALE_S). After a failed read, do not ask again for 5 minutes
KEEP_READING_S, RETRY_FAILED_S = 1800, 300


def _cached(old, refresh, now, max_age):
    """Use the cache without asking: the reading is new enough, or the last attempt failed just now."""
    return bool(old and not refresh and (now - (old.get('checked_at') or 0) < max_age or 0 <= now - (old.get('read_failed_at') or 0) < RETRY_FAILED_S))


def _keep_last(old, q, now):
    """Nothing newer was read and the last reading is under 30 minutes old: keep it and note only the time of the failure."""
    if not (old and old.get('visible') and old.get('windows')) or not 0 <= now - (old.get('checked_at') or 0) < KEEP_READING_S:
        return q
    return q if q.get('visible') and (q.get('checked_at') or 0) >= old['checked_at'] else dict(old, read_failed_at=int(now))


def _store(path, old, q, now):
    """Write a reading and return what counts now. Another process can have written a newer one while this one asked: never replace that."""
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        lock = os.open(os.path.dirname(path), os.O_RDONLY)      # closing it frees the lock
    except OSError:
        return _keep_last(old, q, now)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cur = _rjson(path)
        if cur and cur != old and cur.get('visible') and cur.get('windows') and (cur.get('checked_at') or 0) >= max(int(now), q.get('checked_at') or 0):
            return cur
        q = _keep_last(cur or old, q, now)
        _wjson(path, q)
    except OSError:
        pass
    finally:
        os.close(lock)
    return q


def codex_quota(refresh=False, rpc=None, now=None, max_age=1500):
    """Codex quota, cached in usage/codex.json for 25 minutes; refresh=True really asks. Common format; visible: False when there is no reading."""
    now = now or _now()
    path = f'{USAGE_DIR}/codex.json'
    old = _rjson(path)
    if _cached(old, refresh, now, max_age):
        return old
    res = (rpc or app_server_rpc)([{'method': 'account/rateLimits/read', 'params': {'excludeResetCreditDetails': True}}])
    r0 = (res.get(0) or {}).get('result') or {}
    rl = r0.get('rateLimits') if isinstance(r0, dict) else None
    w = codex_windows(rl)
    q = None
    if w:
        q = {'windows': w, 'checked_at': int(now), 'source': 'app-server', 'visible': True,
             'plan': (rl or {}).get('planType') if isinstance((rl or {}).get('planType'), str) else None,
             'limit_reached': bool((rl or {}).get('rateLimitReachedType')) or r0.get('ordinaryUsageAllowed') is False,
             'note': 'ChatGPT 方案的 Codex 額度(5 小時 / 週),從 codex app-server 讀'}
    else:
        s = codex_session_quota()
        if s:
            q = dict(s, visible=True, note='從最近一次 codex 工作記錄的額度讀數(可能較舊)')
    if q is None:
        err = (res.get(0) or {}).get('error') or {}
        q = {'windows': [], 'checked_at': int(now), 'visible': False,
             'note': 'not visible yet' + (f' ({str(err.get("message"))[:80]})' if err.get('message') else '')}
    return _store(path, old, q, now)


_METRIC_WINDOWS = {'5h': 'five_hour', 'week': 'seven_day', 'fable_week': 'fable_week'}


def metric_quotas(usage_dir=None):
    """Quota readings of codex / grok / agclaude, only from the cache files of codex_quota, grok_quota and dispatch; asks no vendor.
    {vendor: {window: {used_pct, resets_at, checked_at}}}, windows five_hour / seven_day; those without a reading are left out."""
    d = usage_dir or USAGE_DIR
    out = {}
    for vendor, fname, pick in (('codex', 'codex.json', None), ('grok', 'grok.json', None), ('agclaude', 'antigravity.json', 'other')):
        j = _rjson(f'{d}/{fname}') or {}
        ws = {}
        for w in j.get('windows') or []:
            if not isinstance(w, dict) or not isinstance(w.get('used_pct'), (int, float)) or isinstance(w.get('used_pct'), bool):
                continue
            if pick and w.get('group') != pick:
                continue
            key = _METRIC_WINDOWS.get(str(w.get('name') or '').split(' ')[0])
            if key:
                ws[key] = {'used_pct': w['used_pct'], 'resets_at': w.get('resets_at'), 'checked_at': w.get('checked_at') or j.get('checked_at')}
        if ws:
            out[vendor] = ws
    return out


def codex_models(rpc=None):
    """model/list of app-server → [{'id','label','default'}], without hidden models."""
    res = (rpc or app_server_rpc)([{'method': 'model/list', 'params': {}}])
    data = ((res.get(0) or {}).get('result') or {}).get('data')
    out = []
    for m in data if isinstance(data, list) else []:
        if not isinstance(m, dict) or m.get('hidden') or not isinstance(m.get('id') or m.get('model'), str):
            continue
        mid = m.get('model') or m.get('id')
        if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,80}', mid):
            out.append({'id': mid, 'label': str(m.get('displayName') or mid)[:60], 'default': bool(m.get('isDefault'))})
    return out


# ── Quota: grok ──
def grok_acp_rpc(requests, binary=None, timeout=30, env=None):
    """Send the requests one by one over ACP stdio. Returns {request index: response}, or {} if any request fails."""
    binary = binary or _bin('grok')
    if not binary:
        return {}
    initialize = {'method': 'initialize', 'params': {
        'protocolVersion': 1,
        'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
    }}
    try:
        pr = subprocess.Popen([binary, 'agent', '--no-leader', 'stdio'], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env,
                              cwd=os.path.expanduser('~'), start_new_session=True)
    except (OSError, ValueError):
        return {}
    timer = threading.Timer(timeout, _killpg, args=(pr,))
    timer.daemon = True
    timer.start()
    responses = {}
    try:
        with pr.stdin, pr.stdout:
            for ident, request in enumerate((initialize, *requests), 1):
                message = dict(request, jsonrpc='2.0', id=ident)
                pr.stdin.write(json.dumps(message) + '\n')
                pr.stdin.flush()
                while line := pr.stdout.readline():
                    try:
                        response = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(response, dict) or type(response.get('id')) is not int or response['id'] != ident:
                        continue
                    if 'error' in response or 'result' not in response:
                        return {}
                    if ident > 1:
                        responses[ident - 2] = response
                    break
                else:
                    return {}
    except (OSError, ValueError):
        return {}
    finally:
        timer.cancel()
        _killpg(pr)
    return responses


def grok_billing_windows(result):
    """ACP billing result → (windows, plan, prepaid). Only quota windows of a known length are used."""
    config = result.get('config') if isinstance(result, dict) else None
    if not isinstance(config, dict):
        return [], None, None
    tier = config.get('subscription_tier') or result.get('subscription_tier')      # seen at the top level of result, not in config
    plan = tier if isinstance(tier, str) and len(tier) <= 40 else None
    balance = config.get('prepaidBalance')
    prepaid = balance.get('val') if isinstance(balance, dict) else None
    if type(prepaid) is not int and (type(prepaid) is not float or not math.isfinite(prepaid)):
        prepaid = None
    period = config.get('currentPeriod')
    kind = period.get('type') if isinstance(period, dict) else None
    name = None
    if isinstance(kind, str):
        if 'WEEKLY' in kind:
            name = WINDOW_NAMES.get(10080)
        elif 'DAILY' in kind:
            name = WINDOW_NAMES.get(1440)
    used = config.get('creditUsagePercent')
    if not name or type(used) not in (int, float) or not 0 <= used <= 100:
        return [], plan, prepaid
    w = _window({'usedPercent': used, 'resetsAt': period.get('end') or config.get('billingPeriodEnd')}, name)
    return [w], plan, prepaid


def grok_usage_windows(j):
    """The format of `grok usage --json` is not documented: accept only a clear used percentage, mapped to 5h / week by name or length."""
    out = []

    def visit(o, key=''):
        if isinstance(o, dict):
            pct = None
            for k in ('used_percent', 'usedPercent', 'percent_used', 'percentUsed', 'used_pct'):
                v = o.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100:
                    pct = float(v)
            if pct is not None:
                mins = o.get('window_minutes', o.get('windowDurationMins', o.get('windowMinutes')))
                label = f'{key} {o.get("name", "")} {o.get("window", "")} {o.get("period", "")}'.lower()
                name = WINDOW_NAMES.get(mins) if isinstance(mins, int) else ('week' if 'week' in label else '5h' if re.search(r'\b5\s*h|five|hour', label) else None)
                reset = o.get('resets_at', o.get('resetsAt', o.get('reset_at')))
                w = _window({'usedPercent': pct, 'resetsAt': reset}, name) if name else None
                if w and w['name'] not in {x['name'] for x in out}:
                    out.append(w)
            for k, v in o.items():
                visit(v, k)
        elif isinstance(o, list):
            for v in o:
                visit(v, key)
    visit(j)
    return out


def grok_quota(refresh=False, runner=None, now=None, max_age=1500, rpc=None):
    now = now or _now()
    path = f'{USAGE_DIR}/grok.json'
    old = _rjson(path)
    if _cached(old, refresh, now, max_age):
        return old
    res = (rpc or grok_acp_rpc)([{'method': '_x.ai/billing', 'params': {}}])
    result = (res.get(0) or {}).get('result')
    windows, plan, prepaid = grok_billing_windows(result)
    if windows:
        q = {'windows': windows, 'checked_at': int(now), 'visible': True, 'source': 'acp billing',
             'plan': plan, 'prepaid': prepaid, 'limit_reached': result['config']['creditUsagePercent'] >= 100,
             'note': 'xAI 方案的週額度(grok agent stdio 的 _x.ai/billing,不花額度)'}
    else:
        w = []
        b = _bin('grok')
        if b or runner:
            try:
                r = (runner or (lambda: subprocess.run([b, 'usage', '--json'], capture_output=True, text=True, timeout=40,
                                                       cwd=os.path.expanduser('~'), start_new_session=True)))()
                if r.returncode == 0 and r.stdout.strip().startswith(('{', '[')):
                    w = grok_usage_windows(json.loads(r.stdout))
            except Exception:
                w = []
        q = ({'windows': w, 'checked_at': int(now), 'visible': True, 'source': 'grok usage', 'note': 'xAI 方案的用量(grok usage)'} if w else
             {'windows': [], 'checked_at': int(now), 'visible': False,
              'note': 'not visible yet: no xAI plan quota reading; learning from tokens and quota errors'})
    return _store(path, old, q, now)


def parse_grok_models(text):
    """The output of `grok models` is not documented: take the first word of each line if it looks like a model id and contains "grok"."""
    out = []
    for line in ANSI.sub('', text or '').splitlines():
        tok = line.strip().lstrip('*•-> ').split()
        if tok and re.fullmatch(r'[a-z0-9][a-z0-9._:-]{1,60}', tok[0]) and 'grok' in tok[0] and tok[0] not in {x['id'] for x in out}:
            out.append({'id': tok[0], 'label': tok[0]})
    return out


# ── Output parsers ──
def parse_codex_jsonl(stdout):
    """codex exec --json, one event per line: thread.started → conversation id; item.completed (agent_message) → reply;
    turn.completed.usage → tokens; turn.failed / error → error. Returns dict(reply, conversation, usage, error, ok)."""
    reply, conv, usage, err, done, model = [], None, None, None, False, None
    for line in (stdout or '').split('\n'):      # not splitlines: a JSON string may contain U+2028 / U+0085
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get('type')
        if isinstance(ev.get('model'), str) and ev['model']:
            model = ev['model']
        if t == 'thread.started':
            conv = ev.get('thread_id') or conv
        elif t == 'item.completed':
            it = ev.get('item') or {}
            if it.get('type') in ('agent_message', 'assistant_message') and isinstance(it.get('text'), str):
                reply.append(it['text'])
        elif t == 'turn.completed':
            done = True
            usage = ev.get('usage') if isinstance(ev.get('usage'), dict) else usage
        elif t == 'turn.failed':
            err = ((ev.get('error') or {}).get('message') if isinstance(ev.get('error'), dict) else None) or 'turn failed'
        elif t == 'error':
            err = str(ev.get('message') or 'error')
    u = None
    if usage:
        u = {'input_tokens': max(0, (usage.get('input_tokens') or 0) - (usage.get('cached_input_tokens') or 0)),
             'output_tokens': (usage.get('output_tokens') or 0)}
        kinds = _usage_kinds_dict(input=u['input_tokens'], output=u['output_tokens'], cache_read=usage.get('cached_input_tokens'),
                                  thinking=usage.get('reasoning_output_tokens'))
        if 'thinking' in kinds:                          # output_tokens includes reasoning: subtract it in the breakdown, not in the total
            kinds['output'] = max(0, kinds.get('output', 0) - kinds['thinking'])
        if kinds:
            u['kinds'] = kinds                           # usage_tokens does not add up 'kinds'
    text = '\n\n'.join(x for x in reply if x.strip()).strip()
    return {'reply': text, 'conversation': conv, 'usage': u, 'error': err, 'ok': done and not err and bool(text), 'model': model}


def _usage_kinds_dict(**kw):
    """Keep only finite numbers >= 0 (no bools), as int; drop the rest."""
    out = {}
    for k, v in kw.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float('inf') and v >= 0:
            try:
                out[k] = int(v)
            except (OverflowError, ValueError):
                continue
    return out


GROK_OK_STOPS = ('end_turn', 'stop', 'max_turns')


def parse_grok_json(stdout):
    """grok -p --output-format json: one object on success (text, stopReason, sessionId, usage), {"type":"error","message":…} on failure."""
    s = (stdout or '').strip()
    j = None
    for cand in (s, s.split('\n')[-1]):
        try:
            j = json.loads(cand)
            break
        except ValueError:
            continue
    if not isinstance(j, dict):
        return {'reply': '', 'conversation': None, 'usage': None, 'error': None, 'ok': False, 'parsed': False}
    u = j.get('usage') if isinstance(j.get('usage'), dict) else None
    usage = {'input_tokens': u.get('input_tokens') or 0, 'output_tokens': (u.get('output_tokens') or 0)} if u else None
    if usage:
        kinds = _usage_kinds_dict(input=usage['input_tokens'], output=usage['output_tokens'], cache_read=u.get('cache_read_input_tokens'),
                                  thinking=u.get('reasoning_tokens'))
        if kinds:
            usage['kinds'] = kinds                       # the breakdown; usage_tokens does not add up 'kinds'
    if j.get('type') == 'error':
        return {'reply': (j.get('text') or '').strip(), 'conversation': j.get('sessionId'), 'usage': usage,
                'error': str(j.get('message') or j.get('error') or 'error'), 'ok': False, 'parsed': True}
    text = (j.get('text') or '').strip()
    stop = j.get('stopReason')
    err = j.get('error') if isinstance(j.get('error'), str) else None
    ok = bool(text) and stop in GROK_OK_STOPS and not err
    return {'reply': text, 'conversation': j.get('sessionId'), 'usage': usage, 'error': err or (None if ok else f'stop reason {stop}'),
            'ok': ok, 'parsed': True, 'model': next((x for x in (j.get('model'), j.get('modelId')) if isinstance(x, str) and x), None)}


def codex_config_model(home=None):
    """The top-level model = "…" in ~/.codex/config.toml (or $CODEX_HOME); None if it cannot be read."""
    d = os.environ.get('CODEX_HOME') or os.path.join(home or os.path.expanduser('~'), '.codex')
    try:
        for line in open(os.path.join(d, 'config.toml'), encoding='utf-8'):
            if line.lstrip().startswith('['):
                break                                    # top level only: stop at the first [table]
            m = re.match(r'\s*model\s*=\s*["\']([^"\']+)["\']', line)
            if m:
                return m.group(1)
    except OSError:
        pass
    return None


def claude_reported_model(res):
    """modelUsage of a Claude result has the models that really ran as keys: take the one with the most tokens."""
    mu = (res or {}).get('modelUsage')
    if not isinstance(mu, dict) or not mu:
        return None
    def w(k):
        e = mu[k] if isinstance(mu[k], dict) else {}
        return (e.get('inputTokens') or 0) + (e.get('outputTokens') or 0)
    return max(mu, key=w)


def resolve_model(reported, requested, config):
    """→ (model, model_source): reported (by the CLI) > requested (--model) > config (providers.json / codex config) > 'default'."""
    for val, src in ((reported, 'reported'), (requested, 'requested'), (config, 'config')):
        if val:
            return val, src
    return 'default', 'default'


OUTPUT_PARSERS = {'codex_jsonl': parse_codex_jsonl, 'grok_json': parse_grok_json}

# When grok cannot apply its read-only sandbox it only warns and runs anyway (its docs, 18-sandbox: "warning: sandbox could not be applied")
SANDBOX_NOT_APPLIED = re.compile(r'sandbox could not be applied|sandbox\.not-enforced', re.I)


# ── Error classes ──
def classify(text, patterns):
    """Classify by `errors` in providers.json (class → regular expression). Order: unauthorized, quota_exhausted, rate_limited, not_found."""
    text = text or ''
    for k in ('unauthorized', 'quota_exhausted', 'rate_limited', 'not_found'):
        pat = (patterns or {}).get(k)
        if pat:
            try:
                if re.search(pat, text, re.I):
                    return k
            except re.error:
                continue
    return None


EXHAUSTED = f'{STATE}/dispatch-runtime/exhausted.json'


def _exhaustion(path):
    current = _rjson(path or EXHAUSTED)
    if current is None and path is None:
        current = _rjson(f'{STATE}/exhausted.json')
    return current or {}


@contextlib.contextmanager
def file_lock(p):
    """One writer of the file p at a time (lock file p.lock)."""
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with os.fdopen(os.open(f'{p}.lock', os.O_WRONLY | os.O_CREAT, 0o600), 'w') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _exhausted_lock(path=None):
    """For exhausted.json: a release must not delete a pause that another job writes in the same moment."""
    return file_lock(path or EXHAUSTED)


def mark_exhausted(agent, until=None, now=None, path=None):
    """Quota used up: no jobs until `until` (if unknown: next midnight, UTC+8). Stores only the vendor id and times. A newer pause, written while
    this job waited for the lock, stays as it is: an older `since` would let a reading from before that pause lift it. If a reading from after this
    error has already lifted a pause meanwhile, nothing is written. Returns the end that holds, or None when there is no pause."""
    now = now or _now()
    until = int(until) if until and until > now else next_midnight_taipei(now)
    p = path or EXHAUSTED
    with _exhausted_lock(path):
        d = _exhaustion(path)
        old = d.get(agent) or {}
        if (old.get('since') or 0) > int(now) and (old.get('until') or 0) > now:
            return old['until']
        if int(now) < (((d.get('_released') or {}).get(agent) or {}).get('clears_before') or 0):
            return None                      # the reading behind that release is newer than this error too
        d[agent] = {'until': until, 'since': int(now)}
        _wjson(p, d)
    return until


def exhausted_until(agent, now=None, path=None):
    now = now or _now()
    v = (_exhaustion(path).get(agent) or {}).get('until')
    return v if isinstance(v, (int, float)) and v > now else None


def _deciding(q):
    """The windows of a reading that can block all jobs of a vendor: not `other`, not of one model."""
    return [w for w in (q or {}).get('windows') or [] if isinstance(w, dict) and w.get('group', 'main') != 'other' and not w.get('model')]


def reading_clears(agent, q, blocked, now=None, path=None, since=None):
    """Did the vendor reset the quota early? True only if every window that can block jobs (not `other`, not of one model) was read after
    `since` (default: the pause in exhausted.json), has used_pct and is not blocked(w). An older reading or none → False."""
    now = now or _now()
    if since is None:
        e = _exhaustion(path).get(agent) or {}
        since = e.get('since') if isinstance(e.get('until'), (int, float)) and e['until'] > now else None
    ws = _deciding(q)
    if not isinstance(since, (int, float)) or not ws:
        return False
    for w in ws:
        t = w.get('checked_at') or q.get('checked_at')
        if not isinstance(t, (int, float)) or int(t) <= since or not isinstance(w.get('used_pct'), (int, float)) or blocked(w):
            return False
    return True


def release_if_reset(agent, q, blocked, now=None, path=None):
    """If reading_clears holds, lift this vendor's pause and record it (_released in exhausted.json). Returns that record, or None."""
    now = now or _now()
    if not reading_clears(agent, q, blocked, now, path):
        return None
    with _exhausted_lock(path):
        d = _exhaustion(path)
        since = (d.get(agent) or {}).get('since')
        if since is None or not reading_clears(agent, q, blocked, now, since=since):
            return None                      # the pause was removed or replaced by a newer one
        rec = {'note': '提前重置,解除停派', 'at': int(now), 'paused': d.pop(agent), 'reading_at': q.get('checked_at'),
               'clears_before': min(int(w.get('checked_at') or q['checked_at']) for w in _deciding(q)),      # an error from before this is settled
               'windows': [{k: w.get(k) for k in ('name', 'used_pct', 'resets_at', 'checked_at')} for w in q.get('windows') or [] if isinstance(w, dict)]}
        d.setdefault('_released', {})[agent] = rec
        _wjson(path or EXHAUSTED, d)
    return rec


def newer_entries(mine, disk, began, now=None):
    """Roster entries to save: `mine`, but for each vendor the entry on disk when another run judged it after `began` (the start of this run) and
    knows more: the newer quota reading, or with the same reading the later judgement. The later one also holds if it found the vendor
    not installed, signed out or not verified, whatever the readings."""
    now = now or _now()
    num = lambda v: v if isinstance(v, (int, float)) else 0
    judged = lambda x: num(x.get('judged_at'))

    def read(x):
        q = x.get('quota') or {}
        return max([num(q.get('checked_at'))] + [num(w.get('checked_at')) for w in _deciding(q)])

    def barred(x):
        return not x.get('installed') or x.get('logged_in') is False or bool(x.get('ready_unverified') and not x.get('ready'))
    other = {x.get('agent'): x for x in disk or [] if isinstance(x, dict) and judged(x) and began <= judged(x) <= now}
    out = []
    for m in mine:
        o = other.get(m.get('agent'))
        if o and (judged(m) or read(m)):     # a legacy entry can still have a reading; the free local ones have neither time
            late, early = (o, m) if judged(o) > judged(m) else (m, o)
            m = late if barred(late) or read(late) >= read(early) else early
        out.append(m)
    return out


_RESETS_IN = re.compile(r'Resets in (?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?', re.I)


def resets_in(text, now=None):
    """'Resets in 4h47m57s' in an error message (a 429 of agy) → time stamp of the reset, or None. The last one counts, as it is the newest."""
    now = now or _now()
    found = [m for m in _RESETS_IN.finditer(text or '') if any(m.groups())]
    if not found:
        return None
    h, m, s = (int(x or 0) for x in found[-1].groups())
    secs = h * 3600 + m * 60 + s
    return int(now + secs) if secs > 0 else None


def reset_after_exhausted(q, now=None):
    """The latest reset time among the windows that are used up (≥ 99%), or None."""
    now = now or _now()
    ts = [w['resets_at'] for w in (q or {}).get('windows') or [] if (w.get('used_pct') or 0) >= 99 and (w.get('resets_at') or 0) > now]
    return max(ts) if ts else None


# ── Sign-in state (metadata only) ──
def auth_path(provider, home=None):
    var, d, f = AUTH_FILES[provider]
    base = os.environ.get(var) if home is None else None
    return os.path.join(base or os.path.join(home or os.path.expanduser('~'), d), f)


def _read_small_own(path):
    """Read a small regular file that this user owns; do not follow symbolic links."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 262144 or st.st_uid != os.getuid():
            raise OSError('unexpected file')
        return os.read(fd, 262144), st
    finally:
        os.close(fd)


def _has_key(o, names, depth=0):
    if depth > 4:
        return False
    if isinstance(o, dict):
        return any((k in names and isinstance(v, str) and v) or _has_key(v, names, depth + 1) for k, v in o.items())
    if isinstance(o, list):
        return any(_has_key(v, names, depth + 1) for v in o)
    return False


def local_login(provider, home=None):
    """This account's own sign-in: {'logged_in', 'last_refresh', 'mode_ok', 'error'}. Never returns a token."""
    path = auth_path(provider, home)
    try:
        raw, st = _read_small_own(path)
        j = json.loads(raw)
    except FileNotFoundError:
        return {'logged_in': False, 'last_refresh': None, 'mode_ok': None, 'error': None}
    except (OSError, ValueError) as e:
        return {'logged_in': None, 'last_refresh': None, 'mode_ok': None, 'error': f'status unreadable ({type(e).__name__})'}
    mode_ok = (st.st_mode & 0o077) == 0
    if provider == 'codex':
        ok = bool(((j.get('tokens') or {}) if isinstance(j, dict) else {}).get('refresh_token'))
        lr = j.get('last_refresh') if isinstance(j, dict) else None
        try:
            lr = int(datetime.datetime.fromisoformat(lr.replace('Z', '+00:00')).timestamp()) if isinstance(lr, str) else None
        except ValueError:
            lr = None
        api_key = bool(isinstance(j, dict) and j.get('OPENAI_API_KEY'))
        return {'logged_in': ok, 'last_refresh': lr, 'mode_ok': mode_ok, 'api_key': api_key, 'error': None if ok or not api_key else 'API key, not a ChatGPT sign-in'}
    ok = _has_key(j, {'refresh_token', 'access_token', 'refreshToken', 'accessToken', 'token'})
    return {'logged_in': ok, 'last_refresh': int(st.st_mtime), 'mode_ok': mode_ok, 'error': None}


def parse_device_auth(pane):
    """Sign-in screen (color codes removed) → (URL, one-time code). Both vendors say: open this URL, enter this code."""
    t = ANSI.sub('', pane or '')
    url = next(iter(re.findall(r'https://(?:auth\.openai\.com|accounts\.x\.ai|[a-z0-9.-]*(?:openai|x\.ai|grok)[a-z0-9.-]*)/[^\s"\'<>]*', t)), None)
    code = None
    after = t.split(url, 1)[1] if url else t
    m = re.search(r'(?m)^\s*([A-Z0-9]{4,5}-[A-Z0-9]{4,6})\s*$', after) or re.search(r'(?m)^\s*([A-Z0-9]{4,5}-[A-Z0-9]{4,6})\s*$', t)
    if m:
        code = m.group(1)
    return url, code


# Sandbox kinds, the same set as sandboxes.KINDS (a test compares them). In providers.json: "sandbox": {"read": kind, "work": kind}.
SANDBOX_KINDS = ('none', 'bwrap', 'seatbelt', 'vendor_native', 'landlock_verified')


def sandbox_kinds(p):
    """providers.json entry → {'read': kind, 'work': kind}. read_guard: grok_sandbox is an old name for landlock_verified. Unknown: ValueError."""
    declared = p.get('sandbox')
    if declared is None:
        k = 'landlock_verified' if p.get('read_guard') == 'grok_sandbox' else 'none'
        declared = {'read': k, 'work': k}
    for mode in ('read', 'work'):
        if declared.get(mode) not in SANDBOX_KINDS:
            raise ValueError(f'unknown sandbox kind {declared.get(mode)!r} for {mode}')
    return {'read': declared['read'], 'work': declared['work']}


def load_providers(path=None):
    """Read providers.json without the fields that start with _; refuse an unknown sandbox kind. LOCAL_MODEL of this host replaces the file's."""
    with open(path or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'providers.json')) as f:
        d = {k: v for k, v in json.load(f).items() if not k.startswith('_')}
    for name, p in d.items():
        try:
            sandbox_kinds(p)
        except ValueError as e:
            raise ValueError(f'{name}: {e}') from None
    if LOCAL_MODEL and (d.get('local') or {}).get('kind') == 'ollama':
        d['local']['model'] = LOCAL_MODEL
    return d

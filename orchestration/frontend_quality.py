#!/usr/bin/env python3
"""Quality of the rendered pages: a browser collects facts (hub-web/quality/render.js), and rules (rules.json) judge them.
Rules are data: each has a probe, params and a status (trial / active / demoted / retired).
  a hit of an active rule fails the check; hits of trial and demoted rules are only recorded

  frontend_quality.py live                       look at http://127.0.0.1:$HUB_WEB_PORT (default 8790)
  frontend_quality.py fixture --state F [--web DIR] [--me F] [--api-dir DIR]   render without a site, from made-up data (writes no state without
  --record)
  Options: --json; --shots DIR (screenshots, outside the time limit); --pages, --viewports (default: by the rules); --timeout 60; --settle 400
  (ms); --no-record
State files in $AVALON_FQ_DIR (default: frontend-quality in the state folder): rules-local.json, rules-state.json, last.json, runs.jsonl.
"""
import argparse, contextlib, fcntl, json, os, pwd, re, signal, subprocess, sys, time, urllib.parse

import paths

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(HERE)
WEB = os.path.join(CORE, 'hub-web')
QUALITY = os.path.join(WEB, 'quality')
RENDER_JS = os.path.join(QUALITY, 'render.js')
RULES_FILE = os.path.join(QUALITY, 'rules.json')
RUNS_KEEP = 2000
PATROL_MAX_FAILURES = 3          # "cannot run" this often in a row = broken; "patrol".max_consecutive_failures in rules.json overrides it
DEFAULT_PAGES = 'index,talk'
DEFAULT_VIEWPORTS = '390x844'          # a phone; 1440 px only for rules that name it in viewports
DEFAULT_SETTLE_MS = 400
BROWSER_ENV = {'PLAYWRIGHT_BROWSERS_PATH': f'{paths.ROOT}/tools/browser/ms-playwright',
               'NODE_PATH': f'{paths.ROOT}/tools/browser/node_modules'}


def fq_dir():
    """Worked out at each call, because tests/run.sh changes HOME. Created with mode 0700."""
    d = os.environ.get('AVALON_FQ_DIR') or os.path.join(paths.STATE, 'frontend-quality')
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


_NODE_VER = {}          # path -> major version (None = does not run); asked once per process
MIN_NODE = 20


def _node_major(path):
    if path not in _NODE_VER:
        try:
            r = subprocess.run([path, '--version'], capture_output=True, text=True, timeout=10)
            m = re.match(r'v(\d+)\.', r.stdout.strip())
            _NODE_VER[path] = int(m.group(1)) if m else None
        except (OSError, subprocess.SubprocessError):
            _NODE_VER[path] = None
    return _NODE_VER[path]


def node_candidates():
    """Not by $HOME, which tests/run.sh changes, but by the real home of the account."""
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    return [c for c in (os.environ.get('AVALON_NODE'), os.path.join(real_home, '.local', 'node', 'bin', 'node'), '/usr/bin/node', 'node') if c]


def node_bin():
    """The first node of version 20 or newer. None: RuntimeError that says which ones were tried."""
    tried = []
    for c in node_candidates():
        if os.sep in c and not os.path.exists(c):
            tried.append(f'{c} (not found)'); continue
        v = _node_major(c)
        if v is not None and v >= MIN_NODE:
            return c
        tried.append(f'{c} (' + (f'v{v}' if v is not None else 'cannot run') + ')')
    raise RuntimeError(f'需要 Node {MIN_NODE}+(Node {MIN_NODE}+ required),找過:' + '; '.join(tried))


def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _atomic_write(path, text):
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        f.write(text)
    os.replace(tmp, path)


# -- Rules --

def load_rules(rules_file=None):
    """rules.json of git and rules-local.json (trial rules the system added; for the same id git wins), with status
    and params of rules-state.json on top, key by key."""
    d = fq_dir()
    base = _read_json(rules_file or RULES_FILE, {}).get('rules') or []
    local = _read_json(os.path.join(d, 'rules-local.json'), {}).get('rules') or []
    state = (_read_json(os.path.join(d, 'rules-state.json'), {}).get('rules')) or {}
    seen, out = set(), []
    for r in list(base) + list(local):
        if not isinstance(r, dict) or not r.get('id') or r['id'] in seen:
            continue
        seen.add(r['id'])
        st = state.get(r['id']) if isinstance(state.get(r['id']), dict) else {}
        eff = dict(r)
        eff['defined_status'] = r.get('status', 'trial')
        eff['status'] = st.get('status') or r.get('status', 'trial')
        eff['params'] = {**(r.get('params') or {}), **(st.get('params') or {})}
        out.append(eff)
    return out


# -- Judging (pure functions) --
# Each probe: (view, params, facts, now) -> a sentence when the rule is broken, else None

_RES_ERR = re.compile(r'status of (\d{3})\b.*\((https?://[^\s)]+)\)\s*$', re.S)


def _resource_error(text):
    """'Failed to load resource: ... status of 403 (Forbidden) (http://h:8790/api/talk)' -> (403, '/api/talk'); None for other texts."""
    m = _RES_ERR.search(str(text))
    if not m:
        return None
    return int(m.group(1)), urllib.parse.urlsplit(m.group(2)).path


def _ignored_live(view, err, entries):
    """Ignored only when status and path are exactly those listed (maybe only for some pages); there are no patterns."""
    pe = _resource_error(err)
    if not pe:
        return False
    for e in entries or []:
        if isinstance(e, dict) and e.get('status') == pe[0] and e.get('path') == pe[1] \
                and (not e.get('pages') or view.get('page') in e['pages']):
            return True
    return False


def _console_errors_split(view, p, facts):
    """(real errors, ignored errors). ignore is for every mode, ignore_fixture and ignore_live only for their own."""
    mode = (facts or {}).get('mode') or 'live'
    pats = [re.compile(x) for x in p.get('ignore', []) + (p.get('ignore_fixture', []) if mode == 'fixture' else [])]
    live_entries = p.get('ignore_live', []) if mode == 'live' else []
    errs, skipped = [], []
    for e in (view.get('pageerrors') or []) + (view.get('console_errors') or []):
        if any(r.search(str(e)) for r in pats):
            continue
        (skipped if _ignored_live(view, e, live_entries) else errs).append(e)
    return errs, skipped


def _p_console(view, p, facts, now):
    errs, _ = _console_errors_split(view, p, facts)
    if len(errs) > p.get('max', 0):
        return f'{len(errs)} errors, first: {(str(errs[0]).splitlines() or [""])[0][:200]}'
    return None


def _p_overflow(view, p, facts, now):
    sw, w = view.get('scroll_width'), view.get('width')
    if isinstance(sw, (int, float)) and isinstance(w, (int, float)) and sw > w + p.get('tolerance_px', 0):
        return f'scroll_width {sw} > width {w}'
    return None


def _p_height(view, p, facts, now):
    h = view.get('height')
    if isinstance(h, (int, float)) and h >= p.get('max', 20000):
        return f'page height {h} px >= {p.get("max", 20000)}'
    return None


def _p_lamp(view, p, facts, now):
    exempt, prefixes = set(p.get('exempt', [])), tuple(p.get('exempt_prefixes', []))
    bad = [n.get('id') for n in view.get('nodes') or []
           if not n.get('off') and not n.get('lamp') and n.get('id') not in exempt
           and not (prefixes and str(n.get('id')).startswith(prefixes))]
    return f'{len(bad)} nodes without a lamp state: {", ".join(map(str, bad[:8]))}' if bad else None


def _p_running_busy(view, p, facts, now):
    pat = re.compile(p.get('pattern', r'(\d+) running'))
    bad = []
    for n in view.get('nodes') or []:
        m = pat.search(n.get('text') or '')
        if m and int(m.group(1) or 0) > 0 and not n.get('busy'):
            bad.append(f'{n.get("id")} ("{m.group(0)}")')
    return f'running but not busy: {", ".join(bad[:6])}' if bad else None


def _expired_only(win_map, now, red, grace):
    """True when a red window has expired and no red window is still valid."""
    expired_red = live_red = False
    for w in (win_map or {}).values():
        if not isinstance(w, dict) or w.get('used_pct') is None or not w.get('resets_at'):
            continue
        if (w.get('used_pct') or 0) < red:
            continue
        if w['resets_at'] < now - grace:
            expired_red = True
        else:
            live_red = True
    return expired_red and not live_red


def _vendor_signed_out(state, vendor):
    """True when a sign-in of this vendor is missing or its agent is not connected: then its light is not about quota, and is not judged."""
    for a in state.get('agents') or []:
        if not isinstance(a, dict):
            continue
        for pr in a.get('providers') or []:
            if isinstance(pr, dict) and pr.get('provider') == vendor and (pr.get('logged_in') is False or a.get('connected') is False):
                return True
    return False


def _p_expired_quota(view, p, facts, now):
    state = facts.get('state') if isinstance(facts, dict) else None
    if not isinstance(state, dict):
        return None
    t = state.get('now') or now
    usage = state.get('usage') or {}
    red, grace = p.get('red_pct', 95), p.get('grace_s', 0)
    stale = {v for v in usage if _expired_only(usage.get(v), t, red, grace)}
    bad = []
    # Nodes: only those in params.quota_nodes, whose light follows the quota windows, and not without a sign-in
    for vendor, node_id in (p.get('quota_nodes') or {}).items():
        if vendor in stale and not _vendor_signed_out(state, vendor):
            for n in view.get('nodes') or []:
                if n.get('id') == node_id and n.get('lamp') == 'bad':
                    bad.append(f'node {node_id} is red but {vendor} quota already reset')
    # Dots: compare only with the quota windows of the same provider (dot.provider = vendor, or one of params.dot_names[vendor])
    if stale and p.get('dot_why_regex'):
        pat = re.compile(p['dot_why_regex'], re.I)
        names = p.get('dot_names') or {}
        for d in view.get('dots') or []:
            if d.get('level') != 'bad' or not pat.search(d.get('title') or ''):
                continue
            prov = str(d.get('provider') or '').strip().lower()
            for vendor in sorted(stale):
                if prov in {vendor.lower(), *[str(x).lower() for x in names.get(vendor, [])]} and not _vendor_signed_out(state, vendor):
                    bad.append(f'dot {d.get("agent")}/{d.get("provider")} is red ("{d.get("title")}") but {vendor} quota already reset')
    return '; '.join(bad[:3]) if bad else None


def _p_page_rendered(view, p, facts, now):
    """Was the page really drawn? Limits are in params. A view with an error is a hit;
    a limited view (live, not signed in) is judged by the text around the content only."""
    pg = view.get('page')
    if view.get('error'):
        return f'page did not render, no facts: {str(view["error"])[:160]}'
    if (facts or {}).get('mode') == 'live' and (facts or {}).get('state_seen') is False:
        return 'no /api/state response was seen'
    text_len = view.get('text_len')
    if view.get('limited'):
        need = p.get('min_text_len_limited')
        if need and isinstance(text_len, (int, float)) and text_len < need:
            return f'limited page has only {text_len} chars of text (< {need})'
        return None
    if view.get('ready') is False:
        return f'.node never appeared (waited {view.get("ready_waited_ms")} ms)'
    need_nodes = (p.get('min_nodes') or {}).get(pg)
    if need_nodes and len(view.get('nodes') or []) < need_nodes:
        return f'only {len(view.get("nodes") or [])} nodes (< {need_nodes})'
    sample = str(view.get('text_sample') or '')
    for bad in p.get('forbidden_text') or []:
        if bad in sample:
            return f'page text contains "{bad}"'
    need = (p.get('min_text_len') or {}).get(pg)
    if need and isinstance(text_len, (int, float)) and text_len < need:
        return f'only {text_len} chars of text (< {need})'
    return None


PROBES = {
    'console_errors': _p_console,
    'horizontal_overflow': _p_overflow,
    'page_height': _p_height,
    'lamp_has_state': _p_lamp,
    'running_is_busy': _p_running_busy,
    'expired_quota_red': _p_expired_quota,
    'page_rendered': _p_page_rendered,
}
ERROR_PROBES = {'page_rendered'}       # probes that also judge a view with an error; the others skip it


def evaluate(rules, facts, now=None):
    """rules (load_rules) x facts (render.js) -> one result per rule.
    Retired rules and design rules (no probe) do not appear. Unknown probe: hit False, detail 'unknown probe', unknown_probe True."""
    all_views = [v for v in (facts or {}).get('views') or [] if isinstance(v, dict)]
    now = now if now is not None else time.time()
    results = []
    for r in rules:
        if r.get('status') == 'retired' or r.get('kind') != 'render':
            continue
        res = {'id': r['id'], 'status': r['status'], 'hit': False, 'detail': '', 'where': ''}
        fn = PROBES.get(r.get('probe'))
        if fn is None:
            res.update(detail='unknown probe', unknown_probe=True)
            results.append(res)
            continue
        pages, vps = r.get('pages'), r.get('viewports')
        hits = []
        for v in all_views:
            if v.get('error') and r.get('probe') not in ERROR_PROBES:
                continue
            if (pages and v.get('page') not in pages) or (vps and v.get('viewport') not in vps):
                continue
            try:
                msg = fn(v, r.get('params') or {}, facts, now)
            except Exception as e:      # one broken rule must not spoil the run
                msg = None
                res['detail'] = f'probe error: {type(e).__name__}: {e}'[:240]
            if msg:
                hits.append((f'{v.get("page")}@{v.get("viewport")}', msg))
        if hits:
            # where = the first view that is wrong; with several, detail names each of them, cut to length
            if len(hits) == 1:
                detail = hits[0][1]
            else:
                detail = ' | '.join(f'{w}: {m[:90]}' for w, m in hits[:4]) + (f' | +{len(hits) - 4} more' if len(hits) > 4 else '')
            res.update(hit=True, where=hits[0][0], detail=detail[:300])
            res['where_all'] = [w for w, _ in hits]
        results.append(res)
    return results


def limited_views(rules, facts):
    """A live check is not signed in, so some APIs answer 401 / 403 and only the frame of a page is judged.
    {(page, viewport): [ignored errors]} for each view where ignore_live hid an error."""
    out = {}
    if (facts or {}).get('mode') != 'live':
        return out
    for r in rules:
        if r.get('status') == 'retired' or r.get('kind') != 'render' or r.get('probe') != 'console_errors':
            continue
        p = r.get('params') or {}
        if not p.get('ignore_live'):
            continue
        for v in (facts or {}).get('views') or []:
            if not isinstance(v, dict) or v.get('error'):
                continue
            if (r.get('pages') and v.get('page') not in r['pages']) or (r.get('viewports') and v.get('viewport') not in r['viewports']):
                continue
            _, skipped = _console_errors_split(v, p, facts)
            if skipped:
                out.setdefault((v.get('page'), v.get('viewport')), []).extend(str(x)[:160] for x in skipped)
    return out


def needed_views(rules, default_pages=DEFAULT_PAGES, default_viewports=DEFAULT_VIEWPORTS):
    """Only the pages and viewports that rules in use need (from rules.json), or the defaults for a rule that names none.
    Returns two texts with commas: (pages, viewports)."""
    pages, vps = [], []
    for r in rules:
        if r.get('status') == 'retired' or r.get('kind') != 'render' or r.get('probe') not in PROBES:
            continue
        for x in r.get('pages') or default_pages.split(','):
            if x not in pages:
                pages.append(x)
        for x in r.get('viewports') or default_viewports.split(','):
            if x not in vps:
                vps.append(x)
    order = default_pages.split(',')
    pages.sort(key=lambda x: order.index(x) if x in order else 99)
    return ','.join(pages or default_pages.split(',')), ','.join(vps or default_viewports.split(','))


# -- Collecting --

def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _kill_group(proc, grace=2.0):
    """SIGTERM to the whole process group, SIGKILL after grace seconds; then collect proc."""
    pgid = proc.pid          # its own session: group id = its pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    end = time.monotonic() + grace
    while time.monotonic() < end:
        try:
            proc.poll()                # collect node, or as a zombie it keeps the group alive
        except Exception:
            pass
        if not _group_alive(pgid):
            break
        time.sleep(0.05)
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.communicate(timeout=5)
    except Exception:
        pass


def collect(mode='live', state=None, web=None, me=None, shots=None, pages=None, viewports=None,
            timeout=60, port=None, api_dir=None, settle=DEFAULT_SETTLE_MS, clip_height=None, hard_timeout=None):
    """Run render.js -> facts (with mode), or {'ok': False, 'error': ...}.
    Pages and viewports not given: needed_views. Screenshots (--shots) are outside the time limit."""
    if not pages or not viewports:
        np_, nv_ = needed_views(load_rules())
        pages, viewports = pages or np_, viewports or nv_
    try:
        node = node_bin()
    except RuntimeError as e:
        return {'ok': False, 'error': str(e)}
    cmd = [node, RENDER_JS, '--pages', pages, '--viewports', viewports, '--timeout', str(timeout), '--settle', str(settle)]
    if mode == 'live':
        port_s = str(port or os.environ.get('HUB_WEB_PORT') or '8790')
        # a browser would take '8790@evil.example' as another host
        if not (port_s.isascii() and port_s.isdigit() and 1 <= int(port_s) <= 65535):
            return {'ok': False, 'error': f'invalid HUB_WEB_PORT {port_s[:40]!r}: must be a number 1-65535'}
        cmd += ['--base', f'http://127.0.0.1:{int(port_s)}']
        try:        # the site wants the token; passed in the environment, because ps shows a command line
            live_env = {'AVALON_LOCAL_TOKEN': paths.local_token()}
        except (OSError, ValueError) as e:
            return {'ok': False, 'error': f'cannot read the local website token: {type(e).__name__}'}
    else:
        if not state:
            return {'ok': False, 'error': 'fixture mode needs a state file'}
        cmd += ['--offline', '--web', web or WEB, '--state', state]
        sd = os.path.dirname(os.path.abspath(state))          # default: me.json and api/ beside the state file, if there
        if not me and os.path.isfile(os.path.join(sd, 'me.json')):
            me = os.path.join(sd, 'me.json')
        if not api_dir and os.path.isdir(os.path.join(sd, 'api')):
            api_dir = os.path.join(sd, 'api')
        if me:
            cmd += ['--me', me]
        if api_dir:
            cmd += ['--api-dir', api_dir]
    hard = hard_timeout or (timeout + 30 + (n_views(pages, viewports) * 25 if shots else 0))       # even with screenshots there is a last limit
    if shots:
        cmd += ['--shots', shots]
        if clip_height:
            cmd += ['--clip-height', str(int(clip_height))]
    env = {**os.environ, **{k: os.environ.get(k) or v for k, v in BROWSER_ENV.items()}, **(live_env if mode == 'live' else {})}
    try:       # its own process group: a timeout must also end the browser, not only node
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    except OSError as e:
        return {'ok': False, 'error': f'cannot start node: {e}'}
    try:
        stdout, stderr = proc.communicate(timeout=hard)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        return {'ok': False, 'error': f'render timed out after {hard} s (process group killed)'}
    except BaseException:
        _kill_group(proc)
        raise
    lines = [l for l in stdout.splitlines() if l.strip().startswith('{')]
    if not lines:
        return {'ok': False, 'error': ('render.js printed nothing: ' + (stderr.strip()[-200:] or f'exit {proc.returncode}'))}
    try:
        facts = json.loads(lines[-1])
    except ValueError as e:
        return {'ok': False, 'error': f'render.js output is not JSON: {e}'}
    if not isinstance(facts, dict):
        return {'ok': False, 'error': 'render.js output is not an object'}
    facts['mode'] = mode
    return facts


def n_views(pages, viewports):
    return len([x for x in str(pages).split(',') if x]) * len([x for x in str(viewports).split(',') if x])


# -- One run --

def summarize(results, facts, ms):
    active = [r for r in results if r['hit'] and r['status'] == 'active']
    soft = [r for r in results if r['hit'] and r['status'] in ('trial', 'demoted')]
    views = (facts or {}).get('views') or []
    return {
        'active_hits': len(active), 'active_hit_rules': active,
        'trial_hits': len(soft), 'trial_hit_ids': [r['id'] for r in soft],
        'active_rules': sum(1 for r in results if r['status'] == 'active'),
        'trial_rules': sum(1 for r in results if r['status'] in ('trial', 'demoted')),
        'unknown_probes': [r['id'] for r in results if r.get('unknown_probe')],
        'view_errors': [f'{v.get("page")}@{v.get("viewport")}: {v["error"]}' for v in views if v.get('error')],
        'pages': len({v.get('page') for v in views}), 'widths': len({v.get('viewport') for v in views}),
        'limited': sum(1 for v in views if v.get('limited')),
        'limited_views': [f'{v.get("page")}@{v.get("viewport")}' for v in views if v.get('limited')],
        'ms': ms,
    }


def _head(v, key, n=5, width=400):
    return [str(x)[:width] for x in (v.get(key) or [])[:n]]


@contextlib.contextmanager
def patrol_lock():
    """Lock <FQ>/patrol.lock without waiting: yields True, or False when another check runs.
    Two browsers at once are too much for a small machine. The lock ends with the process."""
    fd = os.open(os.path.join(fq_dir(), 'patrol.lock'), os.O_RDWR | os.O_CREAT, 0o600)
    got = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
        except OSError:
            pass
        yield got
    finally:
        if got:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def patrol_max_failures():
    n = (_read_json(RULES_FILE, {}).get('patrol') or {}).get('max_consecutive_failures')
    return n if isinstance(n, int) and n >= 1 else PATROL_MAX_FAILURES


def last_summary():
    """The summary in last.json, for c_frontend when a check was skipped; '' without one."""
    last = _read_json(os.path.join(fq_dir(), 'last.json'), {})
    s = last.get('summary') if isinstance(last, dict) else None
    if not isinstance(s, dict):
        return ''
    age = int(time.time() - last['ts']) // 60 if isinstance(last.get('ts'), (int, float)) else '?'
    return f'last run {age} min ago: {s.get("active_hits", "?")} active hit(s), {s.get("trial_hits", "?")} trial hit(s)'


def _note_patrol_failure(error):
    """The check itself could not run: count that in last.json only, not in runs.jsonl, where it would spoil the statistics. Returns the count."""
    path = os.path.join(fq_dir(), 'last.json')
    last = _read_json(path, {})
    if not isinstance(last, dict):
        last = {}
    n = int(last.get('patrol_failures') or 0) + 1
    last.update(patrol_failures=n, patrol_last_error=str(error)[:300], patrol_last_ts=int(time.time()))
    try:
        _atomic_write(path, json.dumps(last, ensure_ascii=False))
    except OSError:
        pass
    return n


def _record(mode, results, facts, summary, locked=False):
    """Write last.json (failures back to 0) and add to runs.jsonl. locked=True: the caller holds patrol_lock."""
    if not locked:
        with patrol_lock():          # fixture --record: try for the lock, but write anyway
            return _record(mode, results, facts, summary, locked=True)
    d = fq_dir()
    ts = int(time.time())
    last = {'ts': ts, 'mode': mode, 'summary': summary, 'results': results, 'patrol_failures': 0,
            'views': [{k: v.get(k) for k in ('page', 'viewport', 'height', 'scroll_width', 'min_font_px', 'error', 'limited')}
                      | {'nodes': len(v.get('nodes') or []), 'text_len': v.get('text_len'),
                         'pageerrors': _head(v, 'pageerrors'), 'console_errors': _head(v, 'console_errors'),
                         'failed_requests': _head(v, 'failed_requests')}
                      for v in (facts.get('views') or [])]}
    _atomic_write(os.path.join(d, 'last.json'), json.dumps(last, ensure_ascii=False))
    row = json.dumps({'ts': ts, 'mode': mode, 'results': [{k: r.get(k) for k in ('id', 'status', 'hit', 'detail', 'where')} for r in results]}, ensure_ascii=False)
    path = os.path.join(d, 'runs.jsonl')
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    lines = (lines + [row])[-RUNS_KEEP:]
    _atomic_write(path, '\n'.join(lines) + '\n')


def run(mode='live', record=None, now=None, **kw):
    """collect, then evaluate. live writes last.json and runs.jsonl; fixture only with record=True, so that tests leave the real state alone.
    After a live run frontend_rules.tick() is called; its errors change nothing here.
    live takes patrol.lock first; if another check runs: {'ok': True, 'skipped': ...}.
    "The check could not run" (no browser, no node, timeout, no view) is not "the page is wrong": it gives
    {'ok': False, 'patrol_failure': True, 'patrol_failures': how often in a row, ...} and goes to last.json only.
    Returns {'ok', 'error', 'results', 'summary', 'facts'}."""
    if mode != 'live':
        return _run(mode, record, now, False, **kw)
    with patrol_lock() as got:
        if not got:
            return {'ok': True, 'error': '', 'skipped': 'another patrol is running', 'results': [], 'summary': None, 'facts': None}
        return _run(mode, record, now, True, **kw)


def _run(mode, record, now, locked, **kw):
    t0 = time.time()
    if record is None:
        record = (mode == 'live')
    facts = collect(mode, **kw)
    if mode == 'live' and (not facts.get('ok') or not facts.get('views')):
        err = facts.get('error') or 'render.js returned no views'
        out = {'ok': False, 'error': err, 'results': [], 'summary': None, 'facts': facts, 'patrol_failure': True,
               'patrol_max': patrol_max_failures()}
        out['patrol_failures'] = _note_patrol_failure(err) if record else 1
        return out
    if not facts.get('ok'):
        return {'ok': False, 'error': facts.get('error') or 'render failed', 'results': [], 'summary': None, 'facts': facts}
    st = facts.get('state')
    t = now if now is not None else ((st or {}).get('now') if isinstance(st, dict) else None) or time.time()
    rules = load_rules()
    for v in facts.get('views') or []:
        v.pop('limited', None)
    for (pg, vp), why in limited_views(rules, facts).items():
        for v in facts.get('views') or []:
            if v.get('page') == pg and v.get('viewport') == vp:
                v['limited'] = True
                v['limited_why'] = why[:3]
    results = evaluate(rules, facts, t)
    summary = summarize(results, facts, round(time.time() - t0, 1))
    if record:
        try:
            _record(mode, results, facts, summary, locked=locked)
        except OSError as e:
            summary['record_error'] = str(e)[:120]
        if mode == 'live':
            try:
                import frontend_rules
                note = frontend_rules.tick(time.time() if now is None else now)
                if note:
                    summary['rules_note'] = str(note)[:300]
            except BaseException as e:     # missing or broken: the result of the check stays
                if isinstance(e, KeyboardInterrupt):
                    raise
                if not isinstance(e, ImportError):
                    summary['rules_note'] = f'rules tick failed: {type(e).__name__}'[:120]
    return {'ok': True, 'error': '', 'results': results, 'summary': summary, 'facts': facts}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('mode', choices=['live', 'fixture'])
    ap.add_argument('--state'); ap.add_argument('--web'); ap.add_argument('--me'); ap.add_argument('--api-dir')
    ap.add_argument('--shots'); ap.add_argument('--json', action='store_true')
    ap.add_argument('--pages'); ap.add_argument('--viewports')       # default: from the rules
    ap.add_argument('--timeout', type=int, default=60); ap.add_argument('--settle', type=int, default=DEFAULT_SETTLE_MS)
    ap.add_argument('--no-record', action='store_true', help='live 也不寫狀態檔')
    ap.add_argument('--record', action='store_true', help='fixture 也寫狀態檔(預設不寫)')
    a = ap.parse_args(argv)
    record = False if a.no_record else (True if a.record else None)
    out = run(a.mode, record=record, state=a.state, web=a.web, me=a.me, shots=a.shots, api_dir=a.api_dir,
              pages=a.pages, viewports=a.viewports, timeout=a.timeout, settle=a.settle)
    if a.json:
        slim = {k: v for k, v in out.items() if k != 'facts'}
        print(json.dumps(slim, ensure_ascii=False, indent=1))
    elif out.get('skipped'):
        pass
    elif out['ok']:
        s = out['summary']
        print(f'{s["pages"]} pages x {s["widths"]} widths, {s["active_hits"]} active hit(s), {s["trial_hits"]} trial hit(s), '
              f'{s["limited"]} limited view(s), {s["ms"]} s' + (f'; {s["rules_note"]}' if s.get('rules_note') else ''))
        for r in out['results']:
            if r['hit']:
                print(f'  [{r["status"]}] {r["id"]} @ {r["where"]}: {r["detail"]}')
    else:
        print('render failed:', out['error'])
    if out.get('skipped'):
        print('skipped:', out['skipped'])
        return 0
    if not out['ok']:
        return 3
    return 1 if out['summary']['active_hits'] or out['summary']['view_errors'] else 0


if __name__ == '__main__':
    sys.exit(main())

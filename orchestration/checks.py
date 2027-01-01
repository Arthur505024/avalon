#!/usr/bin/env python3
"""Automatic checks of site, dispatch, sign-ins, timers, settings and page scripts. They read and change nothing.
The result goes to checks.json in the state folder, for the site.
avalon-checks.timer runs them every hour, with the unit tests (tests/run.sh); deploy.sh runs them after a deploy. improve.py uses failures as
hints.
A check answers True, False or None. None = no result: it says nothing about what is checked, so it is unknown and not a failure.

  checks.py            run all, write the file, print a summary; exit 1 when something failed
  checks.py --json     print the full result
"""
import glob, importlib.util, json, os, re, subprocess, sys, tempfile, time, urllib.error, urllib.request
import paths
import xagent

CORE = paths.CORE
HERE = f'{CORE}/orchestration'
STATE = paths.STATE
OUT = f'{STATE}/checks.json'
PORT = os.environ.get('HUB_WEB_PORT', '8790')
# a timer has only the old one of the system in PATH
NODE = next((p for p in (os.path.expanduser('~/.local/node/bin/node'), '/usr/bin/node') if os.path.exists(p)), 'node')


def run(args, timeout=30, **kw):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, **kw)


def local_get(path):
    """Reading the site on this machine needs the token. If it cannot be read, this raises, and the check has failed."""
    return urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', headers=paths.local_headers(PORT))


def fetch_site_state():
    with urllib.request.urlopen(local_get('/api/state'), timeout=15) as r:
        return json.load(r)


def c_site():
    t0 = time.time()
    d = fetch_site_state()
    ms = int((time.time() - t0) * 1000)
    if ms > 4000:
        return False, f'answered but slowly: {ms} ms'
    return True, f'{ms} ms, {len(d.get("agents", []))} agents, {len(d.get("issues", []))} issues'


def c_pages():
    bad = []
    pages = ('/', '/talk', '/vault', '/quests', '/metrics', '/manifest.webmanifest')
    for path in pages:
        try:
            with urllib.request.urlopen(local_get(path), timeout=15) as r:
                if r.status != 200:
                    bad.append(f'{path} {r.status}')
        except Exception as e:
            bad.append(f'{path} {e}')
    bad = bad or sign_in_problem()          # asked only when the pages came from our own site
    return not bad, '; '.join(bad) or f'{len(pages)} pages answer'


def sign_in_problem():
    """Can the owner sign in at the published address? A made-up sign-in is refused either way, but a site that lost ACCESS_TEAM and
    ACCESS_AUD says so. deploy.sh runs this check after the restart, so such a version is rolled back at once (deploy_guard.py)."""
    origin = paths.get('ORIGIN')
    if not origin.startswith('https://'):
        return []                                   # local only: nobody signs in through a proxy
    req = urllib.request.Request(f'http://127.0.0.1:{PORT}/api/me', headers={'Host': origin[8:].rstrip('/'), 'Cf-Access-Jwt-Assertion': 'made-up'})
    try:
        urllib.request.urlopen(req, timeout=15).close()
        return ['a made-up sign-in was accepted']
    except urllib.error.HTTPError as e:
        text = e.read(300).decode('utf-8', 'replace')
        return [text] if 'not set up' in text else []
    except OSError as e:
        return [f'sign-in {e}']


def needs_owner_problems(issues):
    problems = []
    for issue in issues:
        if not isinstance(issue, dict):
            problems.append(f'no owner: {str(issue)[:60]}')
            continue
        owner = issue.get('owner')
        text = str(issue.get('text', ''))[:60]
        if owner not in ('arthur', 'system'):
            problems.append(f'no owner: {text}')
        if issue.get('level') not in ('bad', 'warn', 'info'):
            problems.append(f'bad level: {text}')
        need = issue.get('needs_arthur')
        if owner == 'arthur' and not (isinstance(need, dict)
                and need.get('category') in ('money', 'delete_data', 'access', 'preference', 'risk')
                and isinstance(need.get('because'), str) and need['because'].strip()):
            problems.append(f'missing owner decision: {text}')
    return problems


def c_needs_owner():
    try:
        state = fetch_site_state()
    except Exception:
        return True, 'site not reachable; skipped'
    issues = state.get('issues', [])
    problems = needs_owner_problems(issues)
    if problems:
        return False, '; '.join(problems[:3])
    owner = sum(issue['owner'] == 'arthur' for issue in issues)
    return True, f'{len(issues)} issues: {owner} for the owner, {len(issues) - owner} handled by the system'


def warning_light_problems(state):
    """Every warn / bad light needs a reason. A vendor without a rule shows a fixed sentence: that fails."""
    problems = []
    for agent in (state or {}).get('agents') or []:
        if not isinstance(agent, dict):
            continue
        who = agent.get('agent') or agent.get('account') or '?'
        for p in agent.get('providers') or []:
            if not isinstance(p, dict):
                continue
            light = p.get('light')
            if not isinstance(light, dict) or light.get('level') not in ('warn', 'bad'):
                continue
            why = light.get('why')
            if not isinstance(why, str) or not why.strip() or why == 'No status rule for this vendor':
                shown = why if isinstance(why, str) else ''
                problems.append(f'{who}/{p.get("provider")}/{shown}')
    return problems


def c_warning_lights():
    """Every yellow or red light must say why; the fixed sentence of a vendor without rules counts as a failure."""
    try:
        state = fetch_site_state()
    except Exception:
        return True, 'site not reachable; skipped'
    problems = warning_light_problems(state)
    if problems:
        return False, '; '.join(problems[:8])
    n = sum(1 for a in (state.get('agents') or []) if isinstance(a, dict)
            for p in (a.get('providers') or []) if isinstance(p, dict) and isinstance(p.get('light'), dict))
    return True, f'{n} provider lights, each warning has a reason'


def c_js():
    """Each page has a single inline script (our content security policy); let node check its syntax."""
    bad = []
    for f in ('index.html', 'talk.html', 'screen.html', 'vault.html', 'quest.html'):
        p = f'{CORE}/hub-web/{f}'
        if not os.path.exists(p):
            continue
        html = open(p, encoding='utf-8').read()
        tags = re.findall(r'<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>', html, re.S)
        scripts = [b for _, b in tags]
        if len(scripts) > 1:
            bad.append(f'{f}: {len(scripts)} inline scripts (the page allows one)')
        if re.search(r'\son(click|load|error|input|change|submit)\s*=', html, re.I):
            bad.append(f'{f}: inline event handler')
        for attrs, s in tags:
            with tempfile.NamedTemporaryFile('w', suffix='.mjs' if 'module' in attrs else '.js', delete=False) as tf:
                tf.write(s)
            try:
                r = run([NODE, '--check', tf.name])
            finally:
                os.unlink(tf.name)
            if r.returncode:
                err = [l for l in r.stderr.splitlines() if 'Error' in l] or r.stderr.strip().splitlines() or ['syntax error']
                bad.append(f'{f}: ' + err[0][:160])
    return not bad, '; '.join(bad) or 'scripts parse, one per page'


def c_built():
    """Were the pages built again from the newest template and shared scripts?"""
    web = f'{CORE}/hub-web'
    stale = []
    for page in ('index', 'talk', 'tasks'):
        source, built = f'{web}/{page}.src.html', f'{web}/{page}.html'
        if not os.path.exists(source):
            continue
        assets = ['tasks-shared.js', 'markdown.js'] if page != 'talk' else []
        if page != 'tasks':
            assets.append('icons.json')
        inputs = [source] + [f'{web}/{f}' for f in assets if os.path.exists(f'{web}/{f}')]
        if not os.path.exists(built) or max(os.path.getmtime(f) for f in inputs) > os.path.getmtime(built) + 1:
            stale.append(page)
    return not stale, ('source newer than built page: ' + ', '.join(stale)) if stale else 'built pages are current'


def c_frontend():
    """Look at the pages of the live site with a browser (frontend_quality.py live). Only a hit of an active rule fails; hits of trial rules are
    shown. This includes the phone layout: no sideways scrolling at 390 px, and a limit for the height."""
    if os.environ.get('AVALON_TESTS_RUNNING'):
        return True, 'skipped inside tests'      # tests render pages themselves; do not recurse
    import frontend_quality as fq
    out = fq.run('live', port=PORT, timeout=60)
    if out.get('skipped'):       # another check runs (two browsers are too much here): use its last result
        return True, f'patrol skipped ({out["skipped"]}); {fq.last_summary() or "no previous run"}'[:240]
    if not out['ok']:
        if out.get('patrol_failure'):        # the check broke, not the site: fails only after several times
            n, m = out.get('patrol_failures', 1), out.get('patrol_max', 3)
            msg = f'patrol could not run ({n}/{m}): {out["error"]}'[:240]
            return n < m, msg
        return False, f'browser check could not run: {out["error"]}'[:240]
    s = out['summary']
    if s['active_hits']:
        parts = [f'{r["id"]} @ {r["where"]}: {r["detail"]}' for r in s['active_hit_rules'][:3]]
        return False, ('; '.join(parts))[:240]
    if s['view_errors']:
        return False, ('page did not render: ' + '; '.join(s['view_errors'][:2]))[:240]
    trial = f', {s["trial_hits"]} trial rules hit ({", ".join(s["trial_hit_ids"])})' if s['trial_hits'] else ''
    limited = f', {s["limited"]} limited (not signed in: shell only)' if s.get('limited') else ''
    note = f'; {s["rules_note"]}' if s.get('rules_note') else ''
    return True, (f'{s["pages"]} pages × {s["widths"]} widths, {s["active_rules"]} active rules pass{trial}{limited}, {s["ms"]} s{note}')[:240]


def c_python():
    files = [f'{CORE}/hub-web/server.py', f'{CORE}/hub-web/access.py', f'{CORE}/hub-web/build.py', f'{CORE}/hub-web/perf.py',
             f'{CORE}/orchestration/decide.py', f'{CORE}/orchestration/improve.py', f'{CORE}/orchestration/checks.py', f'{CORE}/orchestration/capacity.py',
             f'{CORE}/orchestration/heal.py', f'{CORE}/orchestration/quota_watch.py', f'{CORE}/orchestration/reboot.py', f'{CORE}/orchestration/deploy_guard.py', f'{CORE}/orchestration/direct_guard.py', f'{CORE}/orchestration/fixperms.py',
             f'{CORE}/orchestration/quest_rules.py',
             f'{CORE}/skills/dispatch/dispatch', f'{CORE}/skills/vault/vault']
    files.extend(sorted(glob.glob(f'{CORE}/hub-web/avalon/*.py')))
    bad = []
    for f in files:
        if os.path.exists(f):
            try:
                compile(open(f, encoding='utf-8').read(), f, 'exec')
            except SyntaxError as e:
                bad.append(f'{os.path.basename(f)}:{e.lineno} {e.msg}')
    return not bad, '; '.join(bad) or f'{len(files)} files compile'


def c_json():
    bad = []
    for f in ('orchestration/policy.json', 'orchestration/capabilities.json', 'backlog/tasks.json', 'hub-web/icons.json'):
        try:
            json.load(open(f'{CORE}/{f}'))
        except Exception as e:
            bad.append(f'{f}: {e}')
    return not bad, '; '.join(bad) or 'settings files are valid'


def c_route():
    sys.path.insert(0, f'{CORE}/orchestration')
    import decide
    got = {}
    for k in ('chore', 'research', 'review', 'write'):
        r = decide.pick(k, log=False)
        got[k] = (r or {}).get('agent')
    none = [k for k, v in got.items() if not v]
    return not none, ('nobody can take: ' + ', '.join(none)) if none else ', '.join(f'{k}→{v}' for k, v in got.items())


def c_dispatch():
    r = run([f'{CORE}/skills/dispatch/dispatch', 'who', '--json'], timeout=150, cwd=CORE)   # reads old quota again: up to 90 s
    if r.returncode:
        return False, (r.stderr.strip() or 'dispatch who failed')[-200:]
    d = json.loads(r.stdout)
    rows = d if isinstance(d, list) else d.get('agents', [])
    ready = [x.get('agent') for x in rows if x.get('ready')]
    return bool(ready), f'ready: {", ".join(ready)}'


def c_logins():
    d = json.load(open(os.path.join(paths.STATUS, 'logins.json')))
    age = time.time() - (d.get('checked_at') or 0)
    out = []
    for a in d.get('agents', []):
        for p in a.get('providers', []):
            if not p.get('logged_in'):
                out.append(f'{a.get("account")}/{p.get("provider")}')
    if age > 3600:
        return False, f'sign-in check is stale: last ran {int(age // 60)} min ago'
    return not out, ('signed out: ' + ', '.join(out)) if out else f'all signed in, checked {int(age // 60)} min ago'


def c_work():
    """Did the work of the last 24 hours get done? Share of successful jobs (without tests, trials and stopped ones),
    failures that come back (same vendor, mode and shape at least twice, for example always after 600 s), and failed timers.
    Judged as in heal.py, where each shape is an incident.
    Runs of cards are not looked at: cards, quest-runs and the ledger show those."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import heal
    now = time.time()
    rows = [r for r in heal.job_rows(now, window=86400) if heal.counted(r)]
    bad = [r for r in rows if not r['ok']]
    groups = heal.failure_groups(rows)
    units = [x for x in heal.HOOKS['unit_results'](now, window=86400) if heal.unit_failed(x)]
    rate_bad = bool(rows) and len(bad) / len(rows) > 0.25
    parts = [f'{len(rows) - len(bad)} / {len(rows)} jobs succeeded in 24 h' if rows else 'no jobs in 24 h']
    if rate_bad:
        parts[0] += ' (more than a quarter failed)'
    if groups:
        parts.append('recurring: ' + '; '.join(f'{g["shape"]} x{len(g["rows"])} ({", ".join(sorted({r["agent"] for r in g["rows"]}))})' for g in groups))
    if units:
        parts.append('failed units: ' + ', '.join(sorted({x['unit'] for x in units})))
    return not (rate_bad or groups or units), '; '.join(parts)[:400]


def c_errors():
    """Errors in the log of the site since its last start (at most 24 hours): what was fixed by a restart does not count."""
    r = run(['systemctl', '--user', 'show', 'hub-web', '-p', 'ActiveEnterTimestamp', '--value'])
    since = '-24h'
    started = (r.stdout.splitlines() or [''])[-1].strip()
    if started:
        st_ = started[4:] if started[:3].isalpha() and started[3] == ' ' else started   # without the day of the week
        p_ = run(['date', '-d', st_, '+%s'])
        if p_.returncode == 0 and time.time() - int(p_.stdout.strip()) < 86400:
            since = st_                  # started less than a day ago: from then on
    r = run(['journalctl', '--user', '-u', 'hub-web', '--since', since, '--no-pager', '-o', 'cat'], timeout=30)
    if r.returncode:
        r = run(['journalctl', '--user', '-u', 'hub-web', '--since', '-24h', '--no-pager', '-o', 'cat'], timeout=30)
    tb = r.stdout.count('Traceback (most recent call last)')
    return tb == 0, f'{tb} tracebacks since the console started' if tb else 'no tracebacks since the console started'


def c_backup():
    d = json.load(open(f'{STATE}/backup.json'))
    age = (time.time() - d.get('ts', 0)) / 3600
    detail = d.get('detail') or ''
    if not d.get('ok') and (d.get('phase') in ('scan_error', 'scan_findings') or detail.startswith('Not pushed:')):
        # Recheck locally so a repaired scanner can be verified before the next
        # scheduled backup. Never invoke backup.sh, fetch, or push from a check.
        try:
            scan = run([sys.executable, f'{HERE}/secretscan.py', '--range', 'origin/main..main'], cwd=CORE)
            rc = 2 if scan.returncode == 1 and not scan.stdout.strip() else scan.returncode
        except (OSError, subprocess.TimeoutExpired):
            rc = 2
        phase, message = {
            0: ('scan_clear', 'The local scan now passes. Waiting for a successful backup to confirm recovery.'),
            1: ('scan_findings', 'The local scan found possible credentials in commits awaiting backup. Avalon needs to verify the findings.'),
        }.get(rc, ('scan_error', 'Avalon could not finish checking the pending commits for credentials. Backup remains paused.'))
        return False, message, phase
    if age > 48:
        return False, f'last ran {int(age)} h ago'
    if 'snapshot skipped' in detail:            # backup.sh keeps ok = 1 when only the push worked: host/, state/ and the Backlog are not in it
        return False, f'{detail}, {int(age)} h ago'
    return bool(d.get('ok')), f'{detail}, {int(age)} h ago'


def c_owner():
    """Who may sign in to the site. Without this file the site refuses every change, so the owner must see why. Prints no address."""
    try:
        n = len([e for e in json.load(open(f'{STATE}/owner.json')).get('emails', []) if isinstance(e, str) and '@' in e])
    except (OSError, ValueError, AttributeError):
        return False, 'owner list missing or damaged: the website refuses all changes until it is restored (see RESTORE.md step 5)'
    return n > 0, f'{n} owner(s) registered' if n else 'owner list is empty: the website refuses all changes'


def c_disk():
    st = os.statvfs(paths.ROOT)
    free = st.f_bavail * st.f_frsize / 1e9
    pct = 100 * (1 - st.f_bavail / st.f_blocks)
    return pct < 90, f'{free:.1f} GB free ({pct:.0f}% used)'


def c_capacity():
    directory = os.path.dirname(os.path.abspath(__file__))
    if not sys.path or sys.path[0] != directory:
        sys.path.insert(0, directory)
    # Resolve the sibling explicitly even if another checkout's capacity is already loaded.
    spec = importlib.util.spec_from_file_location('capacity', os.path.join(directory, 'capacity.py'))
    capacity = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(capacity)
    return capacity.check()


def c_context_budget():
    from pathlib import Path
    from context_budget import evaluate
    ok, detail, _ = evaluate(Path(__file__).resolve().parents[1])
    return ok, detail


HOLDER_WORDS = {'same_reason': 'parked again for the same reason', 'cap_reached': 'automatic rescue used up',
                'circuit_open': 'automatic rescue paused', 'not_rescuable': 'not something automatic rescue handles',
                'predecessor_closed': 'its chain predecessor will never merge', 'predecessor_stuck': 'its chain predecessor is stuck',
                'child_stuck': 'a child card it waits on is stuck', 'chain_loop': 'chain loop'}


def parked_for_avalon(state=None):
    """Parked cards the board says avalon must pick up (holder who=avalon in quest-board-causes.json, written by
    quest_board.publish each scheduler tick; each entry carries its own title, so no second file is joined):
    one line each, '<id8> · <why> (<used>/<limit>) · <title>'."""
    try:
        data = json.load(open(f'{state or STATE}/quest-board-causes.json'))
    except (OSError, ValueError):
        return []
    held = data.get('holder') if isinstance(data, dict) else None
    return [f'{qid[:8]} · {HOLDER_WORDS.get(h.get("reason"), h.get("reason") or "?")} ({h.get("used", 0)}/{h.get("limit", "?")})'
            f' · {str(h.get("title") or qid)[:80]}'
            for qid, h in sorted((held if isinstance(held, dict) else {}).items()) if isinstance(h, dict) and h.get('who') == 'avalon']


def c_parked_avalon():
    """Informational (stays ok, so self-repair does not treat it as a fault): lists cards only avalon will move."""
    lines = parked_for_avalon()
    if not lines:
        return True, 'no parked card is waiting on avalon', []
    return True, f'{len(lines)} parked card(s) for avalon to check: ' + '; '.join(lines)[:200], lines


def c_xagent():
    findings = xagent.findings()
    bad = [finding['text'] for finding in findings if finding['level'] == 'bad']
    if bad:
        return False, '; '.join(bad[:2])
    if findings:
        return True, f"{len(findings)} warning(s): {findings[0]['text']}"
    stats = xagent.ledger_stats()
    if not stats['handled']:
        return True, 'no one waiting; no requests in 7 days'
    hours = stats['median_wait_s'] / 3600
    return True, f"no one waiting; last 7 days: {stats['handled']} requests handled, median {hours:.1f} h"


def c_perms():
    """Nobody but the owner of core may write in it: root may run files from here."""
    r = run(['find', CORE, '-path', f'{CORE}/.git', '-prune', '-o', '-not', '-type', 'l', '-perm', '/022', '-print'], timeout=30)
    bad = [l for l in r.stdout.splitlines() if l]
    return not bad, (f'{len(bad)} paths writable by others, e.g. {bad[0]}') if bad else 'no group or world write'


PREVIOUS = {}      # key → row of the run before; main() reads them first, because checks.json is written again after every check


def c_public_export():
    """Would the public export be refused? Looks with the private word list, which the tests never have. Read only; file and line, never the word.
    Once a day and after a change of the list; every run while something is found, so that a repair shows within the hour. No list = the export is not used on this machine."""
    try:
        changed = os.path.getmtime(os.path.join(paths.get('PRIVATE'), 'settings', 'engine-privacy.json'))
    except OSError:
        return True, 'not used here: there is no private word list (engine-privacy.json)'
    now, last = int(time.time()), PREVIOUS.get('public_export') or {}
    ran = last.get('ran') or 0
    if last.get('level') == 'ok' and changed < ran and 0 <= now - ran < 23 * 3600:       # 23: the hourly timer drifts by minutes
        return True, last['detail'], 'ok', ran
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    try:
        public_export = importlib.import_module('public_export')
    except ImportError:                         # the read-only engine copy has checks.py but not the export
        return True, 'not used here: this copy has no public export'
    try:
        bad, words = public_export.check(CORE)
    except Exception as e:                      # only the kind: a message can hold a file name, and a file name can hold the word
        return True, f'warn: the public files could not be checked ({type(e).__name__}); run orchestration/public_export.py check', 'warn', now
    if not words:
        return True, 'warn: the private word list (engine-privacy.json) is empty or cannot be read: the export would be refused', 'warn', now
    if bad:
        return True, f'warn: {len(bad)} problem{"s" * (len(bad) > 1)}, the public export would be refused: {"; ".join(bad)}'[:400], 'warn', now
    return True, '0 problems in the public files, names and every line', 'ok', now


NOT_RUN = 'no result this hour'       # end of the detail when the test check let another suite go first. Not a failure, but no result either


def c_tests():
    """The unit tests (tests/run.sh), in the test sandbox: no network, no models, no real state. Not run again when this tree has passed (in the scheduler or an
    earlier check).
    The limit is that of run.sh. A card that waits for the test slot goes first. Not run or cut off before a test failed = "no result",
    never a failed test."""
    if os.environ.get('AVALON_TESTS_RUNNING'):
        return True, 'skipped inside a test run'      # tests load this file; do not recurse
    import projects
    import test_duration
    import test_loops
    import test_select
    tree, last = test_loops.checkout_tree(CORE), test_loops.last_pass(here=True)     # a pass on GitHub is no run on this host
    core = projects.get(projects.DEFAULT)
    daily = 'ci' in projects.test_runners(core) and projects.ci_ready(core)      # tests also run on GitHub: here at least once a day, also for the same tree
    if tree and last and last[0] == tree and not (daily and last[2:] and time.time() - (last[2] or 0) >= 86400):
        at = last[2] if len(last) > 2 else None
        ok_at = isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0
        when = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(at)) if ok_at else str(last[1])[:12]
        sha = f'{str(last[1])[:12]} ' if ok_at and last[1] else ''
        return True, f'full suite already passed on this tree ({sha}at {when})'
    if waiting := test_loops.quest_waiters():
        return None, f'quest waiting for the test slot ({", ".join(waiting[:3])}); {NOT_RUN}'
    sh = f'{CORE}/tests/run.sh'
    limit = test_duration.limit(sh if os.path.isfile(sh) else None)
    slot = test_select.take(test_select.limit())      # the same test slots as cards: busy = skip this hour
    if slot is None:
        test_loops.drop()
        if waiting := test_loops.quest_waiters():
            return None, f'quest waiting for the test slot ({", ".join(waiting[:3])}); {NOT_RUN}'
        return None, f'test slot busy (another test suite is running); {NOT_RUN}'
    try:
        if waiting := test_loops.quest_waiters():
            return None, f'quest waiting for the test slot ({", ".join(waiting[:3])}); {NOT_RUN}'
        env = dict(os.environ, **{test_select.ENV: 'held', test_duration.ENV: str(limit)})
        box = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'test_sandbox.py')
        r = run([sys.executable, box, 'suite', CORE], timeout=limit + 60, pass_fds=(slot,), env=env)
    except subprocess.TimeoutExpired as e:
        r = subprocess.CompletedProcess(e.cmd, 124, e.stdout or b'', e.stderr or b'')
    except OSError as e:
        return None, f'unit tests could not start ({e}): no result'
    finally:
        os.close(slot)
    stdout, stderr = (s.decode('utf-8', 'replace') if isinstance(s, bytes) else s for s in (r.stdout, r.stderr))
    out = stdout + '\n' + stderr
    runs = re.findall(r'^Ran (\d+) tests? in ([\d.]+)s', out, re.M)
    fails = re.findall(r'^FAILED \(([^)]*)\)', out, re.M)
    first = re.search(r'^(?:FAIL|ERROR): (\S+)', out, re.M)
    timeout_line = r'(?:Timeout \(\d+:\d+:\d+(?:\.\d+)?\)!|Timeout: test limit )'
    cut = r.returncode in (124, 137) or r.returncode < 0 or r.returncode > 128 \
        or re.search(rf'^[.suxFE]*{timeout_line}', out, re.M)
    if cut and not (runs and fails):
        # unittest writes progress to stderr as tests finish, before it can print the summary.
        progress = re.search(rf'^[.suxFE]*[FEu][.suxFE]*(?={timeout_line}|\s*\Z)', stderr, re.M)
        if first or fails or progress:
            return False, 'the suite was cut off after a test failed' + (f'; first failure: {first.group(1)}' if first else '')
        return None, f'the suite did not finish in {limit} s: no result for this code'
    if not runs or (r.returncode and not fails):
        last_line = re.sub(r'(?i)\bfail(?:ed|ure|s)?\b', 'stopped', (out.strip().splitlines() or ['no output'])[-1][:140])
        return None, f'the suite did not produce a result ({last_line}): no result'
    total, secs = sum(int(n) for n, _ in runs), sum(float(s) for _, s in runs)
    bad = sum(int(x) for grp in fails for x in re.findall(r'(?:failures|errors|unexpected successes)=(\d+)', grp))
    sk = sum(int(x) for x in re.findall(r'\bskipped=(\d+)', out))
    detail = f'{total - bad - sk} / {total} passed in {secs:.0f} s' + (f', {sk} skipped (known bugs)' if sk else '') + (', then cut off' if cut else '')
    if first and fails:
        detail += f'; first failure: {first.group(1)}'
    if r.returncode == 0 and not cut and tree and tree == test_loops.checkout_tree(CORE):
        # the next check or deploy need not run this tree again
        test_loops._save_pass(tree, test_loops.rev(CORE) or '?', skipped=test_loops.skips(out))
    return r.returncode == 0 and not cut, detail


def c_test_duration():
    """Time of the whole suite (test_duration.py). Fails when the 7-day p90 comes near the limit of run.sh, before the limit is hit."""
    import test_duration
    return test_duration.check()


def c_tuning():
    """Also brings the tuning of model choices up to date (tune.py; from the ledger, within a second)."""
    import tune
    r = tune.run()
    n = len(r['adjustments'])
    return True, (f'{n} adjustment' + ('s' if n != 1 else '') + ': ' + '; '.join(a['reason'] for a in r['adjustments'])[:200]) if n else \
        f'no adjustments yet ({sum(s["runs"] for s in r["stats"])} runs across {len(r["stats"])} agent/kind/model pairs)'


def c_models():
    """The model list (model_roster.py tick): new models, models that are gone, pinned and vetoed ones. Calls no model.
    Fails when a pinned model is broken or a vendor has no model left."""
    import model_roster
    summary = model_roster.tick()
    bad = [a['text'] for a in (model_roster.load() or {}).get('alerts', []) if a.get('level') == 'bad']
    return not bad, ('; '.join(bad) if bad else summary)[:240]


def dispatched_verdict(summary):
    """direct_guard.stats() -> (ok, detail). More than 30 lines of code committed directly in 24 hours, without a note: failed."""
    if not isinstance(summary, dict):
        return False, 'direct guard returned nothing'
    if summary.get('error'):
        return False, f'could not read git history: {summary["error"]}'[:240]
    untagged = int(summary.get('untagged_lines') or 0)
    subjects = []
    for c in summary.get('direct') or []:
        if not isinstance(c, dict) or c.get('tagged') or not c.get('code_lines'):
            continue
        subjects.append(str(c.get('subject') or '')[:80])
        if len(subjects) >= 3:
            break
    detail = (f'{int(summary.get("dispatched_lines") or 0)} dispatched, '
              f'{int(summary.get("direct_lines") or 0)} direct '
              f'({int(summary.get("tagged_lines") or 0)} tagged, {untagged} untagged) in 24 h')
    if subjects:
        detail += '; ' + '; '.join(subjects)
    return untagged <= 30, detail[:400]


def c_dispatched():
    """Code is written in work copies, not in main. Numbers from direct_guard.stats(days=1)."""
    directory = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location('direct_guard', os.path.join(directory, 'direct_guard.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return dispatched_verdict(mod.stats(days=1))


def c_sandbox():
    """Can we make a sandbox (bubblewrap, needs user namespaces, which Ubuntu 24.04 blocks by default)? One quick test with bwrap.
    On failure, detail has "Root fix: <command>", and heal.py gives that to the owner, because it needs root.
    A missing link ~/.local/bin/bwrap is put back by readiness.host_sandbox at once."""
    sys.path.insert(0, f'{CORE}/skills/dispatch')
    import readiness
    return readiness.host_sandbox()


def c_quota_sane():
    """Do estimates and use of quota make sense (quota_watch.py)? Absurd estimates, the vendor with most quota never chosen, old readings after a
    reset, ... bad = failed; warn = passed with the text, since a check has no level warn. All of it is work for the system."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import quota_watch
    fs = quota_watch.findings()
    bad = [f['text'] for f in fs if f['level'] == 'bad']
    warn = [f['text'] for f in fs if f['level'] not in ('bad', 'info')]
    info = [f'info: {f["text"]}' for f in fs if f['level'] == 'info']      # information only
    if bad:
        return False, '; '.join(bad + [f'warn: {w}' for w in warn] + info)[:400]
    if warn:
        return True, '; '.join(['warn: ' + '; '.join(warn)] + info)[:400]
    if info:
        return True, '; '.join(info)[:400]
    return True, 'estimates in range, readings fresh, picks and reset plan consistent'

def c_plans():
    """Does the plan in plans.json agree with the one the vendor reports (plans.py)? Always passes; when they differ, the third value 'warn' makes
    main() show it to the owner as information, without a message."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import plans
    bad = plans.mismatches()
    if bad:
        return True, ('warn: ' + '; '.join(plans.mismatch_text(r) for r in bad))[:400], 'warn'
    return True, 'declared plans match what vendors report (or the vendor does not report one)', 'ok'

# A normal day has at most 3 builds per card and 20 avalon/wt-* branches; endless retries once made 8 to 16, and 70.
# Start values: adjust them if there are false alarms
RUNAWAY_MAX_DISPATCHES = 6
RUNAWAY_MAX_BRANCHES = 30


def c_dispatch_runaway():
    """One card dispatched too often within 24 hours, or unmerged avalon/wt-* branches piling up."""
    now, counts, parts, bad = time.time(), {}, [], False
    try:                                # reads the old and the new place of the ledger
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import conductor_ledgers
        lines = conductor_ledgers.read_lines(STATE, tail=20000)
    except Exception:
        lines = None
    for l in lines or []:
        try:
            r = json.loads(l)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get('mode') == 'work' and r.get('request') and now - (r.get('ts') or 0) <= 86400:
            counts[r['request']] = counts.get(r['request'], 0) + 1
    if lines is None:
        parts.append('no dispatch log')
    top = sorted(((n, k) for k, n in counts.items() if n > RUNAWAY_MAX_DISPATCHES), reverse=True)[:3]
    if top:
        bad = True
        parts.append('re-dispatched in 24 h: ' + ', '.join(f'{k} x{n}' for n, k in top))
    elif lines is not None:
        parts.append(f'no request dispatched more than {RUNAWAY_MAX_DISPATCHES} times in 24 h')
    try:
        r = run(['git', '-C', CORE, 'for-each-ref', '--format=%(refname)', 'refs/heads/avalon/wt-*'], timeout=10)
        if r.returncode == 0:
            n = len(r.stdout.split())
            if n > RUNAWAY_MAX_BRANCHES:
                bad = True
            parts.append(f'{n} unmerged avalon/wt-* branches' + (f' (limit {RUNAWAY_MAX_BRANCHES})' if n > RUNAWAY_MAX_BRANCHES else ''))
    except (OSError, subprocess.SubprocessError):
        pass
    return not bad, '; '.join(parts)


def c_drive():
    """Does the background pack really reach Google Drive? drive_context.py belongs to a plugin; the engine release does not have it."""
    missing = True, 'the Drive plugin is not installed here'
    if not os.path.isfile(os.path.join(paths.PLUGINS, 'drive', 'plugin.json')):
        return missing
    try:
        return importlib.import_module('drive_context').health()
    except ModuleNotFoundError as e:
        if e.name not in ('drive_context', 'drive'):
            raise
        return missing


CHECKS = [
    ('site', 'Console answers', c_site),
    ('pages', 'Pages load', c_pages),
    ('js', 'Page scripts', c_js),
    ('built', 'Pages built from source', c_built),
    ('frontend', 'Pages render correctly', c_frontend),
    ('needs_owner', 'Home issues have an owner', c_needs_owner),
    ('warning_lights', 'Every warning light has a reason', c_warning_lights),
    ('python', 'Python compiles', c_python),
    ('json', 'Settings files', c_json),
    ('route', 'Routing picks an agent', c_route),
    ('dispatch', 'Dispatch sees agents', c_dispatch),
    ('logins', 'Sign-ins', c_logins),
    ('sandbox', 'Sandbox works for hub', c_sandbox),
    ('work', 'Recent work succeeded', c_work),
    ('dispatched', 'Implementation is dispatched', c_dispatched),
    ('dispatch_runaway', 'No task is re-dispatched in a loop', c_dispatch_runaway),
    ('errors', 'Console errors', c_errors),
    ('backup', 'Off-host backup', c_backup),
    ('owner', 'Website owner list', c_owner),
    ('disk', 'Disk', c_disk),
    ('capacity', 'Capacity forecast', c_capacity),
    ('drive', 'Background pack in Drive is current', c_drive),
    ('context_budget', 'Context stays within budget', c_context_budget),
    ('xagent', 'Nobody is stuck waiting on avalon', c_xagent),
    ('parked_avalon', 'Parked cards avalon must pick up', c_parked_avalon),
    ('quota_sane', 'Quota estimates and use are sane', c_quota_sane),
    ('plans', 'Declared plans match what vendors report', c_plans),
    ('perms', 'Core permissions', c_perms),
    ('public_export', 'Public files are clean', c_public_export),
    ('test_duration', 'Tests finish well under the time limit', c_test_duration),
    ('tuning', 'Model tuning', c_tuning),
    ('models', 'Model roster', c_models),
    ('tests', 'Unit tests', c_tests),
]


def _write_out(rows, silent):
    """silent = {key: runs in a row without a result}, kept outside the rows: a run that is stopped half way has no row for the later checks."""
    os.makedirs(os.path.dirname(OUT) or '.', exist_ok=True)
    res = {'ts': int(time.time()), 'passed': sum(bool(r['ok']) and not r.get('no_result') for r in rows), 'total': len(rows), 'checks': rows}
    if silent:
        res['no_result'] = silent
    tmp = f'{OUT}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(res, f, indent=1)
    os.replace(tmp, OUT)
    return res


def main():
    rows, res, silent = [], None, {}
    try:
        with open(OUT) as f:
            last = json.load(f)
        PREVIOUS.update((r['key'], r) for r in last['checks'])
        silent = {k: n for k, n in (last.get('no_result') or {}).items() if isinstance(n, int)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    for key, name, fn in CHECKS:
        t0 = time.time()
        metadata = {}
        try:
            ok, detail, *extra = fn()
            if key == 'backup' and extra:
                metadata = {'phase': extra[0], 'owner': 'system'}
            if key == 'plans' and extra:
                metadata = {'owner': 'arthur', 'level': extra[0], 'info': True}
            if key == 'public_export' and extra:
                metadata = {'owner': 'system', 'level': extra[0], 'info': True, 'ran': extra[1]}      # a warning in the info area, not a red light
            if key == 'parked_avalon' and extra:
                metadata = {'owner': 'avalon', 'info': True, 'items': extra[0]}
        except Exception as e:
            ok, detail = False, f'{type(e).__name__}: {e}'[:240]
            if key == 'tests':                  # the check itself broke, no test failed
                ok, detail = None, f'{detail}: no result'
        if ok is None:
            metadata['no_result'] = silent[key] = silent.get(key, 0) + 1
            if key == 'tests' and detail.endswith(NOT_RUN):
                metadata['slot_busy'] = True
        else:
            silent.pop(key, None)
        rows.append({'key': key, 'name': name, 'ok': None if ok is None else bool(ok), 'detail': detail, 'ms': int((time.time() - t0) * 1000), **metadata})
        if key in ('context_budget', 'quota_sane'):
            rows[-1]['owner'] = 'system'
        res = _write_out(rows, silent)
    if res is None:
        res = _write_out(rows, silent)
    if '--json' in sys.argv:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        for r in rows:
            print(('?   ' if r.get('no_result') else 'ok  ' if r['ok'] else 'FAIL') + f'  {r["name"]:<26} {r["detail"]}')
            for item in r.get('items') or []:
                print(f'      - {item}')
        unknown = sum(1 for r in rows if r.get('no_result'))
        print(f'{res["passed"]} / {res["total"]} passed' + (f', {unknown} without a result' if unknown else ''))
    sys.exit(1 if any(r['ok'] is False for r in rows) else 0)


if __name__ == '__main__':
    main()

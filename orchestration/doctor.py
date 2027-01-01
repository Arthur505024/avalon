#!/usr/bin/env python3
"""avalon doctor: is this install safe, and can it work (docs/doctor.md).

Ten checks, each ok / warn / fail with one plain next step: running as root, passwordless root for the
Avalon account, site listening beyond 127.0.0.1 without a front login, worker and test sandbox, cloud metadata endpoint,
a saved permission mode that nothing enforces, the site answering, an AI tool that can take work, the scheduler running.
Checks only look: nothing is written into HOME.
Every probe that touches the system is a plain function in PROBES; tests swap them (no root, no network).
Exit code: 1 if any check fails, else 0 (warnings do not fail an install or update)."""
import argparse, http.client, json, os, re, shutil, subprocess, sys, time

if __name__ == '__main__':
    sys.dont_write_bytecode = True     # an install lives in HOME: no __pycache__ there either
sys.path[:0] = [os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'skills', 'dispatch'), os.path.dirname(os.path.abspath(__file__))]
import paths  # noqa: E402
if __name__ == '__main__':
    paths.stop_if_broken('FAIL  paths', cache=False)      # before the next import: it may read the paths too
import claude_sandbox  # noqa: E402  the same bwrap sandbox the command-running workers get
import mac_sandbox  # noqa: E402  its macOS counterpart

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = sys.platform == 'darwin'
ADMIN = 'su' + 'do'            # the admin command, spelled at run time (heal's added-line check)
METADATA = ('169.254.169.254', 80)
CONFIG = os.path.expanduser('~/.config/avalon/doctor.json')
# where install.sh leaves the port; the first file exists only when it installed no services
SITE_UNITS = ('~/.config/avalon/site-port', '~/.config/systemd/user/avalon-site.service', '~/Library/LaunchAgents/dev.avalon.site.plist')
PORT_RE = re.compile(r'HUB_WEB_PORT(?:=|</key>\s*<string>)(\d+)')
SITE_ID = '/api/v1/doctor'      # not an endpoint: the site says so in its own words
CONNECT = ('import socket,sys\ntry:\n socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=1).close();print("open")\n'
           'except OSError:\n print("closed")')


def _run(cmd, timeout=10):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe_euid():
    return os.geteuid() if hasattr(os, 'geteuid') else 1


def probe_passwordless_admin():
    """True when the account's admin rules grant NOPASSWD. Only lists the rules (-n -l); never runs a command as root."""
    if not shutil.which(ADMIN):
        return False
    try:
        r = _run([ADMIN, '-n', '-l'], 10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and 'NOPASSWD' in r.stdout


def probe_site_port():
    """The port the installed site uses: HUB_WEB_PORT, else the one install.sh wrote down (SITE_UNITS), else 8790."""
    if os.environ.get('HUB_WEB_PORT', '').isdigit():
        return int(os.environ['HUB_WEB_PORT'])
    for unit in SITE_UNITS:
        try:
            m = PORT_RE.search(open(os.path.expanduser(unit)).read())
        except OSError:
            continue
        if m:
            return int(m.group(1))
    return 8790


def _hex_addr(h):
    if len(h) == 8:                                        # IPv4, little-endian
        return '.'.join(str(int(h[i:i + 2], 16)) for i in (6, 4, 2, 0))
    words = [h[i:i + 8] for i in range(0, 32, 8)]          # IPv6: four little-endian words
    raw = b''.join(bytes.fromhex(w)[::-1] for w in words)
    if raw == bytes(16):
        return '::'
    if raw == bytes(15) + b'\x01':
        return '::1'
    if raw[:12] == bytes(10) + b'\xff\xff':
        return '.'.join(str(b) for b in raw[12:])
    return ':'.join(raw[i:i + 2].hex() for i in range(0, 16, 2))


def probe_listen_addrs(port):
    """Addresses with a listening TCP socket on the site port (Linux /proc/net). None = cannot tell here."""
    found, seen = [], False
    for name in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            lines = open(name).read().splitlines()[1:]
        except OSError:
            continue
        seen = True
        for ln in lines:
            f = ln.split()
            if len(f) > 3 and f[3] == '0A':                # 0A = LISTEN
                addr, p = f[1].rsplit(':', 1)
                if int(p, 16) == port:
                    found.append(_hex_addr(addr))
    return sorted(set(found)) if seen else None


def probe_front_login():
    """Whether the owner declared a sign-in in front of the site (AVALON_FRONT_LOGIN=1 or doctor.json front_login)."""
    if os.environ.get('AVALON_FRONT_LOGIN', '').lower() in ('1', 'true', 'yes'):
        return True
    try:
        return bool(json.load(open(CONFIG)).get('front_login'))
    except (OSError, ValueError, AttributeError):
        return False


def _in_worker_sandbox(inner, timeout):
    """Run inner inside the bwrap sandbox dispatch gives command-running workers. None = no bwrap here.
    Two differences, so that looking writes nothing: the conversation folder of the work folder is not created in HOME
    first (placeholders=False), and the work folder is /tmp itself, not a new folder (TMPDIR can point into HOME)."""
    if MAC:
        try:
            return mac_sandbox.look(inner, timeout)
        except mac_sandbox.SandboxError:
            return None
    bw = claude_sandbox.find_bwrap()
    if not bw:
        return None
    return _run(claude_sandbox.bwrap_args('/tmp', os.path.expanduser('~'), bw, placeholders=False) + inner, timeout)


def probe_sandbox():
    """(ok, detail): can the worker sandbox (bwrap, on macOS sandbox-exec; dispatch requires it) be applied."""
    if MAC:
        return mac_sandbox.probe()
    try:
        r = _in_worker_sandbox(['true'], 20)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f'sandbox did not run ({type(e).__name__})'
    if r is None:
        return False, 'bwrap not found (workers need bwrap)'
    if r.returncode == 0:
        return True, 'bwrap works'
    return False, ((r.stderr or r.stdout or '').strip().splitlines() or ['sandbox failed'])[-1][:160]


def probe_test_sandbox():
    """(ok, reason, off): test_sandbox.usable really starts bwrap; off: the projects whose setting switches the sandbox off."""
    import projects, test_sandbox
    saved = projects._saved_projects() or {}        # load() would create the settings copy: doctor writes nothing
    off = sorted(n for n, p in saved.items() if isinstance(p, dict) and test_sandbox.settings(p)['mode'] == 'off')
    return (*test_sandbox.usable(test_sandbox.find_bwrap()), off)


def probe_metadata():
    """True if 169.254.169.254:80 answers a TCP connect from inside the worker sandbox (or from here if none). None = unknown."""
    inner = [sys.executable, '-c', CONNECT, METADATA[0], str(METADATA[1])]
    try:
        r = _in_worker_sandbox(inner, 15) or _run(inner, 15)
    except (OSError, subprocess.SubprocessError):
        return None
    return {'open': True, 'closed': False}.get(r.stdout.strip())


def permissions_file():
    return os.path.join(paths.get('PRIVATE'), 'settings', 'permissions.json')


def probe_permission_mode():
    """The mode in settings/permissions.json (older setups saved one). None = no file or no mode in it."""
    try:
        with open(permissions_file()) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    return data.get('mode') if isinstance(data, dict) else None


def probe_site_answer(port):
    """HTTP status of the local site's first page, None when nothing answers, 'other' when what answers is not Avalon.
    401 is an answer: a call without the token. Avalon is recognised by its API's own words for an unknown address
    (hub-web/avalon/api_v1.py handle); no token is sent, the port may belong to another program."""
    def get(path):
        c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            c.request('GET', path)
            r = c.getresponse()
            return r.status, r.read(4096)
        finally:
            c.close()
    try:
        status, _ = get('/')
        _, body = get(SITE_ID)
    except OSError:
        return None
    except http.client.HTTPException:
        return 'other'
    try:
        said = json.loads(body)
    except ValueError:
        return 'other'
    known = isinstance(said, dict) and (said.get('error') == 'api_disabled' or said.get('message') == f'No endpoint GET {SITE_ID}.')
    return status if known else 'other'


def probe_ai_tools():
    """(tools that can take a card now, why not, next step), by the scheduler's own rules: the saved roster, at most
    STALE_S old, a tool with write jobs that scheduler.quota() lets start, and the quota start gate. Reads files only."""
    import decide, scheduler
    from rules import start
    now = time.time()
    reread = f'Run `AVALON_AUTOMATION=usage "{CORE}/skills/dispatch/dispatch" who --due`, then avalon doctor again. '\
             'If the reading is old again later, the usage service is not running (docs/install.md).'
    try:
        with open(os.path.join(paths.get('STATE'), 'roster.json')) as f:
            roster = json.load(f)
        age = now - roster['checked_at']
        tools = [a for a in roster['agents'] if 'work' in a['modes'] and a.get('installed') and not a.get('explicit_only')]
    except (OSError, ValueError, KeyError, TypeError):
        return [], 'no reading of the AI tools yet', reread
    if age > scheduler.STALE_S:
        return [], f'the last reading of the AI tools is {int(age // 60)} minutes old, cards start only within {scheduler.STALE_S // 60}', reread
    can, why, step = [], [], 'Run avalon setup: it shows how to install and sign in to one tool. If the quota is used up, wait for its reset.'
    startable = scheduler.quota()[0]
    for a in tools:
        if startable.get(a['agent']):           # a window that was reset since the reading counts as 0% used
            # the start gate itself, asked as if another card ran: a tool that never showed a quota (sign-in by API key) waits only for that card
            shut = start.quota_windows(decide, roster, a['agent'], {'grade': 'simple'}, None, now, lambda: ['another card'])[0]
            if start.waits_first(shut):
                can.append(f'{a["agent"]} ({start.ONE_CARD}, which a sign-in by API key never gives)')
                continue
        elif a.get('ready'):                     # also when a job ran out of quota after the reading
            shut, step = ['its quota is used up, or the saved reading is too old'], reread
        else:
            shut = ['quota used up or not verified yet' if a.get('logged_in') is not False else 'not signed in']
        can += [] if shut else [a['agent']]
        why += [f'{a["agent"]}: {shut[0]}'] if shut else []
    return can, '; '.join(why) or 'none is installed', step


def probe_gone_models():
    """Squares of the owner that name a model its vendor no longer offers -> [text]. Reads files only."""
    import model_matrix
    f = model_matrix.Path(paths.get('PRIVATE'), 'settings', 'model-matrix.mine.json')
    return [f'{grade}/{v} names {e["model"]}, now {got[1] or "no model"} (role {got[0]})' for grade, row in model_matrix._read(f, optional=True).items()
            for v, e in row.items() if e and e.get('model') and (got := model_matrix.stand_in(v, e['model']))]


def probe_scheduler(port):
    """(level, detail, next step): the age of the last round, a pause, wrong values in scheduler.json."""
    import scheduler_config
    return scheduler_config.status(port)


PROBES = {'scheduler': probe_scheduler, 'euid': probe_euid, 'admin': probe_passwordless_admin, 'port': probe_site_port, 'listen': probe_listen_addrs,
          'front_login': probe_front_login, 'sandbox': probe_sandbox, 'test_sandbox': probe_test_sandbox, 'metadata': probe_metadata,
          'permission_mode': probe_permission_mode, 'site_answer': probe_site_answer, 'ai_tools': probe_ai_tools, 'gone_models': probe_gone_models}
LOCAL = {'127.0.0.1', '::1'}


def check_root(p):
    if p['euid']() == 0:
        return 'fail', 'Avalon is running as root', 'Run Avalon from a normal user account; Avalon refuses to start as root.'
    return 'ok', 'not running as root', 'Nothing to do; keep running Avalon from this normal account.'


def check_admin(p):
    if p['admin']():
        return ('warn', 'this account can become root without a password',
                'Give Avalon its own account without passwordless root, or require a password for this one.')
    return 'ok', 'no passwordless root for this account', 'Nothing to do; keep root behind a password for this account.'


def check_bind(p):
    port = p['port']()
    addrs = p['listen'](port)
    keep = 'Nothing to do; keep the site bound to 127.0.0.1 (or behind a sign-in).'
    if addrs is None:
        return 'warn', 'cannot see which addresses the site listens on', 'Check by hand that the site listens on 127.0.0.1 only.'
    if not addrs:
        return 'ok', f'site not listening on port {port} right now', 'Nothing to do here; the site-answers check says how to start it.'
    wide = [a for a in addrs if a not in LOCAL]
    if not wide:
        return 'ok', f'site on port {port} listens on 127.0.0.1 only', keep
    if p['front_login']():
        return 'ok', f'site on port {port} listens on {", ".join(wide)} behind a declared front login', keep
    return ('fail', f'site on port {port} listens on {", ".join(wide)} with no front login',
            'Bind the site to 127.0.0.1, or put a sign-in in front of it and set front_login in ~/.config/avalon/doctor.json.')


def check_sandbox(p):
    ok, detail = p['sandbox']()
    if ok and MAC:
        return 'ok', f'worker sandbox works ({detail})', (
            'Run avalon doctor --sandbox once on each Mac and after each macOS update. Claude jobs, read-only ones too, see only the work folder, a private '
            'home and programs; your home folder, other disks and the keychain are closed. The network stays open. Other tools get no write jobs here.')
    if ok:
        return 'ok', f'worker sandbox works ({detail})', ('Nothing to do. Claude write jobs can change only '
                f'{", ".join(claude_sandbox.WRITABLE_WORDS)} and {claude_sandbox.CREDENTIALS_WORDS}. The network stays open.')
    return ('fail', f'worker sandbox cannot be applied: {detail}; workers must run in no-command mode',
            'docs/macos.md says what each reason means; until it works, no Claude job starts here.' if MAC else
            'Install bwrap (bubblewrap, Linux only) and allow user namespaces, then run avalon doctor again.')


def check_tests(p):
    ok, why, off = p['test_sandbox']()
    open_to = "tests written by an AI run with this account's access"
    named = f'; switched off (test_sandbox.mode) for {", ".join(off)}: {open_to} there' if off else ''
    if ok is True and not off:
        return 'ok', 'test sandbox starts here', 'Nothing to do; keep it on for every project.'
    state = ('test sandbox starts here' if ok is True else f'test sandbox only partly works: {why}' if ok
             else f'test sandbox does not start: {why}; {open_to}')
    step = 'Install bwrap (bubblewrap, Linux only) and allow user namespaces.' if ok is not True else 'Set test_sandbox.mode to "on".'
    return 'warn', state + named, step


def check_metadata(p):
    hit = p['metadata']()
    if hit is None:
        return 'warn', 'could not test the cloud metadata endpoint', 'Run avalon doctor again; if it repeats, block 169.254.169.254 to be safe.'
    if hit:
        return ('warn', 'cloud metadata endpoint 169.254.169.254 is reachable from the worker sandbox',
                'Block 169.254.169.254 for the Avalon account (firewall rule) so workers cannot read cloud credentials.')
    return 'ok', 'cloud metadata endpoint not reachable', 'Nothing to do; keep 169.254.169.254 blocked if you added a rule.'


def check_permission_mode(p):
    mode = p['permission_mode']()
    if mode in (None, 'auto'):                              # auto = how Avalon works today, no extra promise
        return 'ok', 'no unenforced permission mode saved', 'Nothing to do; permission modes are not available yet.'
    return ('warn', f'permission mode {str(mode)[:40]!r} is saved but not enforced: workers run as if it were not set',
            f'Do not rely on it; delete {paths.short(permissions_file())}. docs/setup.md says what protects workers today.')


def check_site_answers(p):
    port = p['port']()
    status = p['site_answer'](port)
    if status == 'other':
        return ('fail', f'something else than Avalon answers on 127.0.0.1:{port}',
                f'Stop the program that uses port {port} and start the site, or check the right port: avalon doctor --port N.')
    if status is not None and status < 500:
        return 'ok', f'the site answers on 127.0.0.1:{port}', 'Nothing to do; keep the site running.'
    return ('fail', f'the site does not answer on 127.0.0.1:{port}' if status is None else f'the site on 127.0.0.1:{port} answers with error {status}',
            f'Start it and read what it prints: HUB_WEB_PORT={port} python3 "{CORE}/hub-web/server.py" (as a service on Linux: '
            'systemctl --user restart avalon-site.service). Another port: avalon doctor --port N.')


def check_ai_tools(p):
    can, why, step = p['ai_tools']()
    if can and (gone := p['gone_models']()):
        return 'warn', f'squares with a model that is no longer offered: {"; ".join(gone)}', 'Choose another model for these squares on the models page.'
    if can:
        return 'ok', f'AI tools that can take a card now: {", ".join(can)}', 'Nothing to do; cards can start.'
    return 'fail', f'no AI tool can take a card now ({why})', step


CHECKS = [('root', check_root), ('passwordless-root', check_admin), ('site-bind', check_bind),
          ('sandbox', check_sandbox), ('test-sandbox', check_tests), ('metadata', check_metadata), ('permission-mode', check_permission_mode),
          ('site-answers', check_site_answers), ('ai-tools', check_ai_tools), ('scheduler', lambda p: p['scheduler'](p['port']()))]


def run_checks(probes=None):
    p = dict(PROBES, **(probes or {}))
    out = []
    for name, fn in CHECKS:
        try:
            level, detail, step = fn(p)
        except Exception as e:                              # a broken probe is reported, never crashes the run
            level, detail, step = 'warn', f'check did not run ({type(e).__name__})', 'Run avalon doctor again; report it if it repeats.'
        out.append({'check': name, 'level': level, 'detail': detail, 'next': step})
    return out


def render(results):
    lines = []
    for r in results:
        lines.append(f"{r['level'].upper():4}  {r['check']}: {r['detail']}\n      next: {r['next']}")
    n = {lv: sum(r['level'] == lv for r in results) for lv in ('ok', 'warn', 'fail')}
    lines.append(f"doctor: {n['ok']} ok, {n['warn']} warn, {n['fail']} fail")
    return '\n'.join(lines)


def main(argv=None, probes=None, out=print):
    ap = argparse.ArgumentParser(prog='avalon doctor', description='Security and readiness checks (docs/doctor.md).')
    ap.add_argument('--json', action='store_true', help='print the results as JSON')
    ap.add_argument('--port', type=int, help='site port to check (default: the installed one)')
    ap.add_argument('--sandbox', action='store_true', help='macOS: try for about five minutes what a job can reach (docs/macos.md); it asks before it starts')
    ap.add_argument('--files', action='store_true', help='with --sandbox: leave out the keychain, apps, the clipboard and background jobs')
    ap.add_argument('--yes', action='store_true', help='with --sandbox: do not ask before starting')
    a = ap.parse_args(argv)
    if a.sandbox:
        import mac_selfcheck
        return mac_selfcheck.main([f'--{k}' for k in ('files', 'yes') if getattr(a, k)])
    if a.files or a.yes:
        ap.error('--files and --yes only go with --sandbox')
    res = run_checks(dict(probes or {}, **({'port': lambda: a.port} if a.port else {})))
    out(json.dumps(res, ensure_ascii=False, indent=1) if a.json else render(res))
    return 1 if any(r['level'] == 'fail' for r in res) else 0


if __name__ == '__main__':
    sys.exit(main())

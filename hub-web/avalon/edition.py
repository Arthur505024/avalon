"""Site edition: private (default, everything as today) or public (open-source build).
Public serves a route only when the file behind it is classed core, docs-public or an enabled official
plugin in orchestration/file-owners.json; everything else answers 404 and its links leave the menus.
Setting: EDITION in orchestration/paths.py (AVALON_EDITION or ~/.config/avalon/paths.json). docs/public-edition.md.
"""
import json
import os
import re
import shutil
import sys

import paths
import plugins

SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EDITION = 'public' if paths.get('EDITION') == 'public' else 'private'
PUBLIC = EDITION == 'public'
DEMO = bool(paths.get('DEMO'))      # demo mode (docs/demo-mode.md): public edition over the neutral data orchestration/demo.py wrote
OWNER_DATA = {'backlog/tasks.json', 'reference/agents.json'}     # private on this host, but in demo mode read from the demo folder
DEMO_BADGE = ('<div id="demo-badge" style="position:fixed;bottom:8px;right:8px;z-index:9999;padding:2px 8px;'
              'border-radius:6px;background:#b45309;color:#fff;font:600 12px sans-serif">demo · sample data</div>')
SITE_PLUGIN = 'web-ui'      # the site itself; serving it at all means it is enabled

# The file that serves each route (exact path, or prefix ending in *). Routes not listed are served by server.py.
ROUTES = [('/#map', 'hub-web/index.html'),      # the hand-drawn host Map on the home page
          ('/vault*', 'hub-web/vault.html'), ('/api/vault', 'hub-web/avalon/vault_glue.py'), ('/screen*', 'hub-web/screen.html'),
          ('/design*', 'design/preview'),       # prototypes are read straight from design/
          ('/talk*', 'hub-web/talk.html'), ('/grail*', 'hub-web/goals.html'), ('/quests*', 'hub-web/quest.html'), ('/api/v1/*', 'hub-web/avalon/api_v1.py'),
          ('/next/*', 'hub-web/avalon/ui_routes.py')] + [
          (r, 'backlog/tasks.json') for r in ('/api/quest-board', '/api/quest/*', '/api/quest-sky', '/api/quest-request/*', '/api/rule-engine', '/api/ui/*')]
ACTION_FILES = {'vault': 'hub-web/avalon/vault_glue.py', 'screen': 'hub-web/screen.html', 'improve': 'orchestration/improve.py'}
OPTIONAL_STATE = {'improve': 'orchestration/improve.py', 'reboot': 'orchestration/reboot.py'}     # /api/state part → module; left out when the tree has no such file
# Home page parts that are private: placeholders shown instead in the public edition (others are just removed)
PLACEHOLDERS = {
    'map': '<div class="sech" id="map"><h2 class="sec">Map</h2><p>This edition has no host map. '
           'A map drawn from your own settings is planned.</p></div>',
    'nodes': 'const AGENT_OF = {}, ZONES = [], NODES = {}, AG = [], EDGES = [];',
    'drawer': "function drawerBody(){ return ''; }",
}


def _glob_re(pat):
    out, i = [], 0
    while i < len(pat):
        if pat.startswith('**', i):
            out.append('.*'); i += 2; continue
        c = pat[i]
        if c == '[':
            j = pat.index(']', i + 1)
            body = pat[i + 1:j]
            out.append('[' + ('^' + body[1:] if body.startswith('!') else body) + ']'); i = j + 1; continue
        out.append({'*': '[^/]*', '?': '[^/]'}.get(c, re.escape(c))); i += 1
    return re.compile(''.join(out) + r'\Z')


def present(rel):
    """Is this repo file in the tree the site runs from? The public repository leaves the private ones out (docs/public-edition.md)."""
    return os.path.exists(os.path.join(SRC, rel))


HAS_VAULT = present('hub-web/avalon/vault_glue.py')
HAS_NOTIFY = present('skills/notify/notify')
# Running from the public repository's files (its tree has no home page): the task list and roster next to them were made by the
# person who installed it, not exported from this host. install.sh creates backlog/tasks.json, so that file cannot be the sign.
INSTALLED = PUBLIC and not present('hub-web/index.html')


def runs_background(port, test_mode):
    """Only the real site sweeps in the background (log rotation, idle goal talks, alerts), never a second copy started for a test or the demo.
    The maintainer's own site is on 8790; an installed copy may use any port (install.sh --port)."""
    return not test_mode and not DEMO and (port == 8790 or INSTALLED)


def board_hidden(user):
    """The board needs a sign-in (`avalon open`). At an installed public site the holder of the local token (a file only the installer can read)
    may read it too, without one; every write stays refused."""
    return user == 'local' and not INSTALLED


def empty_board(tasks, cfg, now):
    """Return the empty snapshot of a new install, if its task list is empty."""
    if tasks:
        return None
    from quest_board import LANES

    wip = cfg.get('wip_live', cfg.get('wip', 2))
    return {
        'updated_at': now,
        'lanes': {lane: [] for lane in LANES},
        'slots': {'capacity': wip, 'used': 0, 'occupants': [], 'model': {'used': 0, 'limit': wip},
                  'deploy': {'busy': False, 'waiting': 0}},
        'drain': {'active': False, 'unmerged': 0, 'threshold': cfg.get('drain_at', 3), 'reason': None},
        'sky': {'working': 0, 'needs_owner': 0, 'repairing': False, 'broken': False, 'incident_id': None,
                'health': {'site': {}, 'quota': {}}},
    }


def vault_api():
    """(vault_status, put, rollback, meta, remove) from the private vault module, or stand-ins that refuse when the tree has none."""
    if HAS_VAULT:
        from avalon import vault_glue as v
        return v.vault_status, v.act_vault_put, v.act_vault_rollback, v.act_vault_meta, v.act_vault_remove
    from avalon.util import Bad

    def refuse(who, b):
        raise Bad('Not available in this edition')
    return (lambda access=True: {'backend': 'unavailable', 'keys': [], 'access': []}, *[refuse] * 4)


def reboot_module():
    """The host reboot module, or None when the tree has none."""
    if not present('orchestration/reboot.py'):
        return None
    import reboot
    return reboot


def touches_forbidden(load):
    """improve.py's protected-area check (load() gives the module); without it every proposal counts as protected, so none is accepted automatically."""
    return load().touches_forbidden if present('orchestration/improve.py') else lambda _: ('improve',)


def security(sec):
    """Without the permission scanner in this tree, "did not finish" is not a finding."""
    if present('orchestration/fixperms.py'):
        return sec
    return dict(sec, perms=[p for p in sec['perms'] if p != 'Permission scan did not finish'])


def host_stats():
    """Report host stats, with missing values when procfs is unavailable."""
    try:
        with open('/proc/loadavg') as f:
            load1 = float(f.read().split()[0])
    except OSError:
        try:
            load1 = round(os.getloadavg()[0], 2)
        except OSError:
            load1 = None
    mem = {}
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                k, v = line.split(':')
                mem[k] = int(v.split()[0]) * 1024
    except OSError:
        pass
    try:
        with open('/proc/uptime') as f:
            uptime_days = round(float(f.read().split()[0]) / 86400, 1)
    except OSError:
        uptime_days = None
    du = shutil.disk_usage('/')
    return {
        'cpus': os.cpu_count(), 'load1': load1,
        'mem_total': mem.get('MemTotal'), 'mem_avail': mem.get('MemAvailable'),
        'disk_total': du.total, 'disk_used': du.used,
        'uptime_days': uptime_days,
    }


def demo_host(clock):
    """Demo mode: what every reader of this machine in hub-web/server.py (by name there) answers instead. Fixed values; nothing is asked."""
    def jobs():
        now = int(clock())
        row = lambda kind, unit, name, about, **k: {'kind': kind, 'unit': unit, 'owner': 'demo', 'name': name, 'about': about, 'active': 'active', 'ok': True, **k}  # noqa: E731
        return [row('timer', 'avalon-scheduler.timer', 'Scheduler', 'Starts and moves cards, every minute', next=now + 40, last=now - 20),
                row('timer', 'avalon-usage.timer', 'Quota reading', 'Reads the quotas of your AI tools, every 10 minutes', next=now + 300, last=now - 300),
                row('service', 'avalon-site.service', 'Site', 'This website')]
    fixed = {
        'host_stats': {'cpus': 4, 'load1': 0.6, 'mem_total': 16 << 30, 'mem_avail': 9 << 30, 'disk_total': 200 << 30, 'disk_used': 80 << 30, 'uptime_days': 12.0},
        'check_service': {'ok': True, 'detail': 'Running'},
        'local_llm': ['sample-model:4b'], 'llm_models': [{'name': 'sample-model:4b', 'gb': 2.5}],
        'remote_control_accounts': {'demo'}, 'antigravity_daemon_accounts': {'demo'}, 'gemini_busy_accounts': set(),
        'working_now': [], 'worktrees': [], 'screen_browser_pids': [], 'settings_changes': [],
        'security': {'changed': [], 'reviewed_at': None, 'watched': 0, 'root': {}, 'perms': []},
        'direct_code_summary': None, '_plan_labels': {k: {'account': k, 'plan': 'Sample plan'} for k in ('claude', 'gemini')},
    }
    return {'VNC_SOCK': '', 'schedules': jobs, **{name: lambda *a, _v=v, **k: json.loads(json.dumps(_v)) if isinstance(_v, (dict, list)) else _v
                                                  for name, v in fixed.items()}}


def demo_guard():
    """Demo mode, second layer: a command, an outgoing connection or a read under /proc fails as if it were not there, also in code added later."""
    def refuse(event, args):
        if event in ('subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.exec', 'socket.connect') or (
                event in ('open', 'os.listdir', 'os.scandir') and isinstance(args[0], str) and f'{args[0]}/'.startswith('/proc/')):
            raise FileNotFoundError(2, 'demo mode asks this machine nothing', event)
    os.environ['PATH'] = '/nonexistent'         # settings then stay plain files instead of a git repository (config_store.settings_dir)
    sys.addaudithook(refuse)


def demo_body(body):
    """Demo mode: an answer without the folders this copy runs from."""
    for path, shown in ((paths.get('DEMO'), '~/avalon'), (SRC, '~/avalon/core'), (os.path.expanduser('~'), '~')):
        body = body.replace(path.encode(), shown.encode()) if len(path) > 1 else body
    return body


_groups = None  # (is default, class, compiled patterns) per group of file-owners.json


def file_class(rel):
    """Class of a repo path: explicit groups first, then defaults. A path that is not in this tree is private: the list in the public
    repository has only the public groups, so the path of a file that was left out can match a default one."""
    global _groups
    if not present(rel):
        return 'private'
    if _groups is None:
        with open(os.path.join(SRC, 'orchestration', 'file-owners.json'), encoding='utf-8') as f:
            _groups = [(bool(g.get('default')), g['class'], [_glob_re(p) for p in g['patterns']]) for g in json.load(f)['groups']]
    for want_default in (False, True):
        got = [cls for dflt, cls, pats in _groups if dflt == want_default and any(r.match(rel) for r in pats)]
        if got:
            return got[0]
    return 'private'        # unclassified counts as private


def enabled_plugins():
    return {SITE_PLUGIN} | {p['name'] for p in plugins.load() if not p['error']}


def public_file(rel):
    if (DEMO or INSTALLED) and rel in OWNER_DATA:
        return True
    cls = file_class(rel)
    return cls in ('core', 'docs-public') or (cls.startswith('plugin:') and cls[7:] in enabled_plugins())


# /api/state part → where its data comes from ("host:" = outside the repo, this host only); parts that are not public are emptied
STATE_SOURCES = {
    'backlog': 'backlog/tasks.json',
    'reboot': 'orchestration/reboot.py',
    'security.root': 'host:root-activity',
    'brain.policy.antigravity_envs': 'host:accounts',       # this host's account names (policy.json itself is core)
}


def state(st):
    """/api/state without the parts whose module is missing; public edition: a copy, parts whose source is not public emptied."""
    st = {k: v for k, v in st.items() if k not in OPTIONAL_STATE or present(OPTIONAL_STATE[k])}
    if not PUBLIC:
        return st
    st = json.loads(json.dumps(st))
    for key, rel in STATE_SOURCES.items():
        *parents, last = key.split('.')
        d = st
        for k in parents:
            d = d.get(k) if isinstance(d, dict) else None
        if isinstance(d, dict) and last in d and not public_file(rel):
            d[last] = type(d[last])() if isinstance(d[last], (dict, list)) else None
    return st


def roster(agents):
    """The agent roster (reference/agents.json) names this host's accounts and projects: empty unless that file is public."""
    return agents if served_source('reference/agents.json') else []


def route_file(route):
    for pat, rel in ROUTES:
        if route == pat or (pat.endswith('*') and route.startswith(pat[:-1])):
            return rel
    return 'hub-web/server.py'


def served(route):
    """False when the page or module behind the route is not in this tree, or (public edition) not public.
    The home page is always answered: stripped, or a redirect to the board when the tree has none."""
    if route in ('/', '/index.html'):
        return True
    rel = route_file(route)
    if (rel.startswith('hub-web/') and not present(rel)) or (route.startswith('/#') and not present('hub-web/index.html')):
        return False
    return not PUBLIC or public_file(rel)


def served_source(rel):
    return not PUBLIC or public_file(rel)


def action_ok(name):
    rel = ACTION_FILES.get(str(name).split('.', 1)[0])
    return rel is None or (present(rel) and (not PUBLIC or public_file(rel)))


def doc_ok(doc_id):
    return not PUBLIC or (not doc_id.startswith('nightly/') and public_file(doc_id))


_MARK = re.compile(r'(?:<!--|/\*)private:(\w*)(?:-->|\*/).*?(?:<!--|/\*)/private:\1(?:-->|\*/)', re.S)
_LINK = re.compile(r'<a\b[^>]*\bhref="(/[^"?]*|#(?!goal/)[^"?]+)"[^>]*>.*?</a>', re.S)      # "#" and "#goal/…" stay: places on the Grail page itself


def page(body):
    """Public edition: private blocks become placeholders and links to routes that are not served go away."""
    if not PUBLIC:
        return body
    html = _MARK.sub(lambda m: PLACEHOLDERS.get(m.group(1), ''), body.decode())
    html = _LINK.sub(lambda m: m.group(0) if served(('/' if m.group(1).startswith('#') else '') + m.group(1)) else '', html)
    if DEMO:
        html = re.sub(r'(<body[^>]*>)', lambda m: m.group(1) + DEMO_BADGE, html, count=1)
    return html.encode()

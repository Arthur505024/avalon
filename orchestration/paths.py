"""Where things are on this machine. Other modules take every path from here and write none themselves.
Order: the environment variable AVALON_<NAME>, then ~/.config/avalon/paths.json (an object; may be missing), then the default.
A file that is there but cannot be used raises PathsError: with the defaults Avalon would go on in another, empty state folder.
Defaults are NEUTRAL, with HOST_DEFAULTS of paths_host.py on top when that private file exists.
Every call reads again and expands ~, because tests change HOME and the environment. Use paths.STATE or paths.get('STATE').
CORE is the live folder and is not derived from __file__: work copies and tests run from other folders."""
import fcntl, json, os, re, subprocess, sys

NEUTRAL = {
    'CORE': '',                             # live checkout: branches, merges and deploys start from it; empty = <ROOT>/core
    'ROOT': '~/avalon',                     # the install folder
    'STATUS': '',                           # status files of the agents, and logins.json; empty = <ROOT>/status
    'STATE': '~/.avalon/state',             # run records, roster, logs, readings
    'WORKTREES': '~/.avalon/worktrees',
    'OWNER_HOME': '~',                      # home of the account that owns the AI tools (for PATH)
    'ORIGIN': '',                           # public address of the site; empty = http://127.0.0.1:<port>
    'TRADING_BOT': '',                      # name of a trading bot on this machine that cards must not touch; empty = none
    'LOCAL_MODEL': '',                      # name of the local model (ollama); empty = local.model in providers.json
    'ENGINE': '',                           # read-only copy of the engine (engine_release.py); empty = <ROOT>/engine
    'QUEUE': '',                            # queue folder; empty = <ROOT>/queue
    'NODE_CONFIG': '~/.config/avalon/node.json',   # settings of a node: environment, repositories, commands (node.py)
    'PRIVATE': '~/.config/avalon/private', # the settings repository; config_store.py reads and writes <PRIVATE>/settings/
    'GOAL_DATA': '~/.local/share/avalon/goal-files',  # files uploaded to a goal, named by sha256, outside every git repository
    'ACCESS_TEAM': '',                      # sign-in through Cloudflare Access: the team address (<team>.cloudflareaccess.com); empty = not set up, nobody signs in that way
    'ACCESS_AUD': '',                       # and the application id (AUD tag) of the site; hub-web/access.py needs both
    'EDITION': 'private',                   # private = the whole site, public = only pages of the public classes
    'PLUGINS': '',                          # plugin folder; empty = plugins/ next to this code
    'DEMO': '',                             # demo folder; set by the environment variable AVALON_DEMO only
}
try:
    from paths_host import HOST_DEFAULTS as _HOST     # values of one machine; not in the public tree
except ImportError:
    _HOST = {}
DEFAULTS = {**NEUTRAL, **{k: v for k, v in _HOST.items() if k in NEUTRAL}}
CONFIG = '~/.config/avalon/paths.json'
# Demo: every path lies in the demo folder, other AVALON_* variables and the settings file are ignored, and the site is the public edition
DEMO_LAYOUT = {'CORE': 'root/core', 'ROOT': 'root', 'STATUS': 'root/status', 'STATE': 'state', 'WORKTREES': 'worktrees',
               'OWNER_HOME': 'home', 'ENGINE': 'root/engine', 'QUEUE': 'root/queue', 'NODE_CONFIG': 'node.json',
               'PRIVATE': 'private', 'GOAL_DATA': 'goal-files'}


class PathsError(RuntimeError):
    """paths.json is there but cannot be used. Not a ValueError or OSError: many callers read those as "no value"."""


def _one_line(kind, e, tb, before=sys.excepthook):
    """A PathsError that no program caught (avalon setup, the site) ends it with the one line, not a traceback. The exit code stays 1."""
    print(f'avalon: {e}', file=sys.stderr) if issubclass(kind, PathsError) else before(kind, e, tb)


sys.excepthook = _one_line


def _config():
    p = os.path.expanduser(CONFIG)
    try:
        with open(p, encoding='utf-8') as f:
            d = json.load(f)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except (OSError, ValueError, RecursionError) as e:
        why = e.strerror if isinstance(e, OSError) else e
        raise PathsError(f'{p} cannot be read ({why}). Correct that file; until then Avalon does not know where your cards and settings are.') from None
    if not isinstance(d, dict):
        raise PathsError(f'{p} must hold a JSON object like {{"ROOT": "...", "STATE": "..."}}, but its top level (from line 1) is a {type(d).__name__}. Correct that file.')
    return d


def stop_if_broken(prefix, cache=True):
    """For the start of a command: end with 1 and one line when paths.json cannot be used, also when AVALON_* variables name some of the paths.
    A command sets sys.dont_write_bytecode before it imports this module, so that a stop leaves no __pycache__; cache=True allows it again."""
    try:
        os.environ.get('AVALON_DEMO') or _config()          # the demo does not use the file
    except PathsError as e:
        sys.exit(f'{prefix}: {e}')
    if cache:
        sys.dont_write_bytecode = bool(sys.flags.dont_write_bytecode)


def get(name):
    if name not in DEFAULTS:
        raise KeyError(name)
    demo = os.environ.get('AVALON_DEMO') or ''
    if name == 'DEMO':
        return os.path.abspath(os.path.expanduser(demo)) if demo else ''
    if demo and name in DEMO_LAYOUT:
        return os.path.join(get('DEMO'), DEMO_LAYOUT[name])
    if demo and name == 'EDITION':
        return 'public'
    v = os.environ.get(f'AVALON_{name}') or (not demo and _config().get(name)) or (NEUTRAL if demo else DEFAULTS)[name]     # demo: no settings file
    if name in ('CORE', 'STATUS') and not v:
        v = os.path.join(get('ROOT'), name.lower())
    if name == 'ENGINE' and not v:
        v = os.path.join(get('ROOT'), 'engine')
    if name == 'QUEUE' and not v:
        v = os.path.join(get('ROOT'), 'queue')
    if name == 'PLUGINS' and not v:
        v = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'plugins')
    return os.path.expanduser(str(v))


def short(p):
    """A path to show: the home folder is written as ~."""
    home = os.path.expanduser('~')
    p = str(p)
    return '~' + p[len(home):] if home not in ('', '/') and (p == home or p.startswith(home + '/')) else p


def on_mac():
    return os.uname().sysname == 'Darwin'


def true_folder(p):
    """The path of an existing folder with the letters of the disk. macOS also opens ~/Code/app when the folder is ~/code/app; Python keeps the
    letters as typed and git writes those of the disk, so the two would not match. Other systems, an error, no such folder: p as given."""
    if not on_mac():
        return p
    try:
        fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b'\0')[0]) or p
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, AttributeError):       # AttributeError: a Python without F_GETPATH
        return p


LOCAL_TOKEN_HEADER = 'X-Avalon-Local'     # header for direct reads of the site; other accounts cannot read the token file


def _read_local_token(create=False):
    """<STATE>/local-token: 32 random bytes as hex, mode 600. create=True (the site at its start) makes it when missing. Does not ask who listens."""
    p = os.path.join(get('STATE'), 'local-token')
    if create and not os.path.lexists(p):     # read only when it exists: the rehearsal blocks all writes in the state folder
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(__import__('secrets').token_hex(32) + '\n')
        except FileExistsError:
            pass
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as f:
        if create and os.fstat(f.fileno()).st_mode & 0o077:
            os.fchmod(f.fileno(), 0o600)
        t = f.read().strip()
    if len(t) != 64 or not all(c in '0123456789abcdef' for c in t):
        raise ValueError(f'{short(p)} is not a 64-character hex token')
    return t


def _site_port(port):
    if port is None:
        port = os.environ.get('HUB_WEB_PORT', '8790')
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _loopback(addr, v6):
    a = addr.upper()
    if not v6:
        return a in ('0100007F', '00000000')          # 127.0.0.1 and 0.0.0.0
    return a in ('0' * 32, '0' * 24 + '01000000', '0' * 16 + 'FFFF00000100007F')


def _proc_uids(text, port, v6):
    want, out = f'{port:04X}', set()
    for line in text.splitlines()[1:]:
        p = line.split()
        if len(p) < 8 or p[3] != '0A':                # 0A = LISTEN
            continue
        addr, _, phex = p[1].rpartition(':')
        if phex.upper() != want or not _loopback(addr, v6):
            continue
        try:
            out.add(int(p[7]))
        except ValueError:
            out.add(-1)
    return out


def _ss_uids(port):
    try:
        r = subprocess.run(['ss', '-H', '-ltne', f'( sport = :{port} )'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return set()
    out = set()
    for line in r.stdout.splitlines():
        if not re.search(rf'(?:127\.0\.0\.1|0\.0\.0\.0|\*|\[::\]|\[::1\]|\[::ffff:127\.0\.0\.1\]):{port}\b', line, re.I):
            continue
        m = re.search(r'uid:(\d+)', line)
        out.add(int(m.group(1)) if m else -1)
    return out


def _lsof_uids(port):
    try:
        r = subprocess.run(['lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-F', 'u'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return set()
    return {int(line[1:]) if line[1:].isascii() and line[1:].isdigit() else -1 for line in r.stdout.splitlines() if line.startswith('u') and len(line) > 1}


def _listen_uids(port):
    """Accounts (uid) that listen on this TCP port: on Linux from /proc/net/tcp, or else ss; on macOS from lsof. Empty = nobody listens."""
    if on_mac():
        return _lsof_uids(port)
    found, saw = set(), False
    for path, v6 in (('/proc/net/tcp', False), ('/proc/net/tcp6', True)):
        try:
            with open(path) as f:
                text = f.read()
        except OSError:
            continue
        saw = True
        found |= _proc_uids(text, port, v6)
    return found if saw else _ss_uids(port)


class SiteDown(OSError):
    """Nobody listens on this port. The name of the class says it, because some callers print only that."""


class ForeignListener(OSError):
    """Another account listens on this port."""


def listener_state(port=None):
    """'ours' = this account listens, 'foreign' = another one, 'down' = nobody."""
    port = _site_port(port)
    uids = _listen_uids(port) if port is not None else set()
    return 'down' if not uids else ('ours' if uids <= {os.getuid()} else 'foreign')


def _must_check(create, check):
    if create or check is False:
        return False
    return True if check is True else not (os.environ.get('AVALON_TESTS_RUNNING') == '1' and not os.environ.get('AVALON_CHECK_LISTENER'))


def local_token(create=False, *, check=None, port=None):
    """Read the token. By default only if this account listens on the port, so that the token is never sent to somebody else's server. Not checked
    with create=True (the site does not listen yet) and check=False (the site compares a token it got). Otherwise OSError and no token."""
    token = _read_local_token(create)
    if _must_check(create, check):
        state = listener_state(port)
        if state == 'down':
            raise SiteDown('the site is down')
        if state != 'ours':
            raise ForeignListener('the process listening on the port belongs to another account')
    return token


def local_headers(port=None):
    """{'X-Avalon-Local': token}. OSError, and no token, when another account listens on the port or nobody does."""
    return {LOCAL_TOKEN_HEADER: local_token(port=port)}


def __getattr__(name):
    if name in DEFAULTS:
        return get(name)
    raise AttributeError(name)


if __name__ == '__main__':          # for shell scripts
    if sys.argv[1:] not in (['local-token'], ['local-token', 'create']):
        raise SystemExit('usage: paths.py local-token [create]')
    try:
        if sys.argv[2:]:
            local_token(create=True)          # makes the file when it is missing and prints nothing
        else:
            print(local_token(check=True))
    except (OSError, ValueError) as e:
        print(e, file=sys.stderr)
        raise SystemExit(1)

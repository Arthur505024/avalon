#!/usr/bin/env python3
"""The checklist for "add a new vendor", as a check that can run: when it passes, only the owner's sign-in is missing.

  check-vendors.py          for each vendor, list what is connected; exit 1 if something is missing
  check-vendors.py --json

Every vendor in providers.json (local models excepted) needs:
  a capability card (capabilities.json) · a limit on parallel jobs (policy.json max_parallel) · a quota reader (QUOTA in dispatch, or null) ·
  a sign-in check (PROVIDERS in check-logins.py) · a way to sign in on the site (SIGNIN_KINDS in signin_kinds.py) ·
  a display name (PNAME in index.src.html) · a status light on the map (its sign-in name in LIGHT_RULES of server.py) ·
  an entry in reference/agents.json · tests (named somewhere in tests/) · a read mode without an "approve everything" flag ·
  error patterns, if it has its own output parser (errors: unauthorized / quota_exhausted / not_found) ·
  a sandbox that works on this host (if read uses --sandbox: verify.preflight, and the last preflight did not fail) ·
  an end-to-end check (a sandboxed vendor needs `verify`, and must be ready in readiness.py if it gets jobs; others need tested = true).
Reads files only: calls no CLI and no network. The steps are in README.md of this folder, "Adding a vendor".
"""
import ast, glob, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(os.path.dirname(HERE))
SIGNIN_OF = {'claude': 'claude-full', 'antigravity': 'gemini'}       # sign-in name → sign-in kind on the site (the same for all other vendors)
UNSAFE_READ = ('--yolo', '--dangerously', 'bypassPermissions', 'danger-full-access', 'acceptEdits', 'accept-edits')


def _text(path):
    try:
        return open(path, encoding='utf-8').read()
    except OSError:
        return ''


def _block(text, name):
    """The body of `NAME = {…}`, up to the first } that closes at the start of a line."""
    m = re.search(rf'^{name} = \{{(.*?)\}}\s*$', text, re.S | re.M)
    return m.group(1) if m else ''


def _json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return None


def light_rules(core):
    """The keys of LIGHT_RULES in server.py, read as a literal without importing the site."""
    try:
        tree = ast.parse(_text(f'{core}/hub-web/server.py'))
    except SyntaxError:
        return set()
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == 'LIGHT_RULES' for t in node.targets):
            continue
        try:
            val = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            return set()
        if isinstance(val, dict):
            return {k for k in val if isinstance(k, str)}
        if isinstance(val, (set, frozenset, list, tuple)):
            return {k for k in val if isinstance(k, str)}
        return set()
    return set()


def signin_kinds(core):
    """The sign-in kinds of the site, parsed without running the file. It may contain only a docstring and one assignment of data."""
    try:
        tree = ast.parse(_text(f'{core}/hub-web/avalon/signin_kinds.py'))
        body = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
        if len(body) != 1 or not isinstance(body[0], ast.Assign):
            return set()
        assignment = body[0]
        if len(assignment.targets) != 1:
            return set()
        target = assignment.targets[0]
        if not isinstance(target, ast.Name) or target.id != 'SIGNIN_KINDS':
            return set()
        kinds = ast.literal_eval(assignment.value)
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return set()
    return set(kinds.keys()) if isinstance(kinds, dict) else set()


def read_mode_is_read_only(args, preflight, known_preflights):
    if not args or any(flag in ' '.join(args) for flag in UNSAFE_READ):
        return False
    if any(arg == '--always-approve' or arg.startswith('--always-approve=') for arg in args):
        return preflight in known_preflights and args.count('--sandbox') == 1 and [
            value for flag, value in zip(args, args[1:]) if flag == '--sandbox'
        ] == ['read-only'] and not any(arg.startswith('--sandbox=') for arg in args)
    return True


def check(core=CORE, state_dir=None):
    provs = {k: v for k, v in json.load(open(f'{core}/skills/dispatch/providers.json')).items() if not k.startswith('_')}
    caps = json.load(open(f'{core}/orchestration/capabilities.json'))
    pol = json.load(open(f'{core}/orchestration/policy.json'))
    roster = json.load(open(f'{core}/reference/agents.json'))
    hub = next((a for a in roster.get('agents', []) if a.get('account') == 'hub'), {})
    quota_keys = set(re.findall(r"'([a-z_]+)':", _block(_text(f'{core}/skills/dispatch/dispatch'), 'QUOTA')))
    login_keys = set(re.findall(r"'([a-z_]+)':", _block(_text(f'{core}/skills/agent-logins/check-logins.py'), 'PROVIDERS')))
    signin_keys = signin_kinds(core)
    pname = set(re.findall(r'([a-z]+):', (re.search(r'const PNAME = \{(.*?)\};', _text(f'{core}/hub-web/index.src.html')) or [None, ''])[1]))
    tests = ''.join(_text(p) for p in glob.glob(f'{core}/tests/test_*.py'))
    lights = light_rules(core)
    sys.path.insert(0, f'{core}/skills/dispatch')
    import readiness
    sd = state_dir or readiness.STATE
    rd = (readiness.load(f'{sd}/readiness.json') or {}).get('agents', {})
    routed = {a.get('agent') for a in (_json(f'{sd}/roster.json') or {}).get('agents', []) if a.get('ready')}
    out = {}
    for name, p in provs.items():
        if p.get('kind') in ('ollama', 'aistudio'):     # plain HTTP, no CLI sign-in (local models, AI Studio)
            continue
        login = p.get('login')
        read = p.get('run', {}).get('read', [])
        sandboxed = '--sandbox' in read
        spec, st = p.get('verify'), rd.get(name) or {}
        items = {
            'capability card': name in caps,
            'max_parallel': name in (pol.get('max_parallel') or {}),
            'quota reader': p.get('quota') is None and 'quota' in p or p.get('quota') in quota_keys,
            'login check': login in login_keys,
            'website sign-in': SIGNIN_OF.get(login, login) in signin_keys,
            'website name': name in pname or login in pname,
            'map status light': login in lights,
            'listed for hub': login in (hub.get('providers') or []),
            'tests': re.search(rf"['\"]{re.escape(name)}['\"]", tests) is not None,
            'read mode is read-only': read_mode_is_read_only(
                read, spec.get('preflight') if isinstance(spec, dict) else None, readiness.PREFLIGHTS),
            'error patterns': not p.get('output') or all(k in (p.get('errors') or {}) for k in ('unauthorized', 'quota_exhausted', 'not_found')),
            'sandbox works on this host': not sandboxed or (isinstance(spec, dict) and spec.get('preflight') in readiness.PREFLIGHTS
                                                            and (st.get('preflight') or {}).get('ok') is not False),
            'verified end to end': (not sandboxed or isinstance(spec, dict))
                                   and (name not in routed or (st.get('state') == 'ready' if isinstance(spec, dict) else bool(p.get('tested')))),
        }
        out[name] = items
    return out


def main(argv):
    res = check()
    bad = {n: [k for k, ok in v.items() if not ok] for n, v in res.items()}
    if '--json' in argv:
        print(json.dumps({'ok': not any(bad.values()), 'vendors': res}, ensure_ascii=False, indent=1))
    else:
        for n, v in res.items():
            print(f'{n}: ' + ('all set' if not bad[n] else 'missing ' + ', '.join(bad[n])))
    return 1 if any(bad.values()) else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

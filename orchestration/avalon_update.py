#!/usr/bin/env python3
"""avalon update: check the public repository's GitHub releases and move the install folder to one (docs/update.md).

No Avalon-run server and no telemetry: the only request is a read of the public releases (or tags) list,
made through fetch_json(), the single network function (tests replace it). The install folder is a git
checkout (install.sh); updating = fetch tags + move the checkout to the chosen release, then `avalon doctor` and a
health check of the new code; if either fails, the previous commit is checked out again.
"""
import argparse, fcntl, json, os, re, socket, subprocess, sys, time, urllib.error, urllib.request

CORE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
API = 'https://api.github.com/repos/{slug}/{what}?per_page=50'
CONFIG = os.path.expanduser('~/.config/avalon/update.json')


def fetch_json(url, timeout=10):
    """The one network call. Read-only, no identifying data beyond a generic user agent."""
    req = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'avalon-update'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def git(core, *args, check=True):
    p = subprocess.run(['git', '-C', core, *args], capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def parse_version(tag):
    m = re.fullmatch(r'v?(\d+)\.(\d+)(?:\.(\d+))?', tag or '')
    return tuple(int(x or 0) for x in m.groups()) if m else None


def repo_slug(core):
    """owner/name of the public GitHub repository: AVALON_GITHUB_REPO, else the checkout's origin."""
    if os.environ.get('AVALON_GITHUB_REPO'):
        return os.environ['AVALON_GITHUB_REPO']
    url = git(core, 'remote', 'get-url', 'origin', check=False)
    m = re.search(r'github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$', url)
    return m.group(1) if m else None


def releases(slug, fetch=None):
    """Published releases (no drafts, no pre-releases), newest first; tags only when the repo has no releases at all."""
    fetch = fetch or fetch_json
    raw = fetch(API.format(slug=slug, what='releases')) or []
    rows = [{'tag': r['tag_name'], 'notes': (r.get('body') or '').strip(), 'name': r.get('name') or r['tag_name']}
            for r in raw if not r.get('draft') and not r.get('prerelease')]
    if not raw:
        rows = [{'tag': t['name'], 'notes': '', 'name': t['name']} for t in fetch(API.format(slug=slug, what='tags')) or []]
    rows = [r for r in rows if parse_version(r['tag'])]
    return sorted(rows, key=lambda r: parse_version(r['tag']), reverse=True)


def current(core):
    """The release tag the checkout sits on (or the nearest one below it); None if no tag is reachable."""
    return git(core, 'describe', '--tags', '--abbrev=0', check=False) or None


def load_config(path=CONFIG):
    try: return json.load(open(path))
    except (OSError, ValueError): return {}


def run_doctor(core):
    """`avalon doctor` of the version now checked out. A version without the command counts as passed (said so)."""
    p = subprocess.run([sys.executable, os.path.join(core, 'orchestration', 'avalon_cli.py'), 'doctor'],
                       capture_output=True, text=True)
    if p.returncode == 2 and "invalid choice: 'doctor'" in p.stderr:
        return True, 'doctor: not in this version, skipped'
    return p.returncode == 0, 'doctor: ' + ((p.stdout + p.stderr).strip().splitlines() or ['ok' if not p.returncode else 'failed'])[-1]


def health_check(core, deadline=30):
    """Start the NEW site on a spare 127.0.0.1 port, wait for any answer < 500 (the running site has old code)."""
    server = os.path.join(core, 'hub-web', 'server.py')
    if not os.path.exists(server):
        return False, 'health: hub-web/server.py missing in the new version'
    with socket.create_server(('127.0.0.1', 0)) as s:
        port = s.getsockname()[1]
    p = subprocess.Popen([sys.executable, server], cwd=core, env={**os.environ, 'HUB_WEB_PORT': str(port)},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=2) as r:
                    code = r.status
            except urllib.error.HTTPError as e:
                code = e.code
            except OSError:
                try:
                    return False, f'health: new site exited with {p.wait(timeout=0.2)} before answering'
                except subprocess.TimeoutExpired:
                    continue                                # still starting
            return code < 500, f'health: new site answered {code} on a spare port'
        return False, f'health: new site did not answer within {deadline}s'
    finally:
        p.kill()
        p.wait()


def update(core, target, say=print, doctor=None, health=None):
    """Move the checkout (keeping its branch, for install.sh's pull) to tag `target`; roll back if doctor or health
    fails. One update at a time (lock in the git folder). Returns True when the new version stays."""
    doctor, health = doctor or run_doctor, health or health_check
    with open(os.path.join(git(core, 'rev-parse', '--absolute-git-dir'), 'avalon-update.lock'), 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return say('another avalon update is running; nothing changed') or False
        prev, prev_tag = git(core, 'rev-parse', 'HEAD'), current(core) or 'previous commit'
        if (parse_version(prev_tag) or (0, 0, 0)) >= parse_version(target):
            say(f'already on {prev_tag}; {target} is not newer, nothing changed')
            return True
        branch = git(core, 'symbolic-ref', '--short', '-q', 'HEAD', check=False)
        git(core, 'fetch', '--tags', '--quiet', 'origin')
        if git(core, 'status', '--porcelain', '--untracked-files=no') or branch and subprocess.run(
                ['git', '-C', core, 'merge-base', '--is-ancestor', 'HEAD', target]).returncode:
            return say(f'the install folder has local changes or commits not in {target}; nothing changed') or False
        move = lambda rev: git(core, 'checkout', '--quiet', *(['-B', branch] if branch else ['--detach']), rev)
        move(target)
        say(f'switched {prev_tag} -> {target}')
        for step in (doctor, health):
            ok, msg = step(core)
            say(('  ok   ' if ok else '  FAIL ') + msg)
            if not ok:
                move(prev)
                say(f'rolled back to {prev_tag} ({prev[:10]})')
                return False
        return True


def pick(rows, to=None, patch_only=False, cur=None):
    if to:
        return next((r for r in rows if r['tag'] == to), None)
    if patch_only:
        base = parse_version(cur or '') or (0, 0, 0)
        rows = [r for r in rows if parse_version(r['tag'])[:2] == base[:2]]
    return rows[0] if rows else None


def main(argv=None, fetch=None, doctor=None, health=None, core=None, config=None):
    ap = argparse.ArgumentParser(prog='avalon update', description=__doc__.splitlines()[0])
    ap.add_argument('--check', action='store_true', help='only report newer releases, change nothing')
    ap.add_argument('--to', help='release tag to switch to (default: the newest)')
    ap.add_argument('--yes', action='store_true', help='do not ask before switching')
    ap.add_argument('--auto', action='store_true', help='apply a newer patch release only if automatic patch updates are on')
    ap.add_argument('--auto-patch', choices=('on', 'off'), help='turn automatic patch updates on or off (default off)')
    a = ap.parse_args(argv)
    core, config = core or CORE, config or CONFIG
    if a.auto_patch:
        os.makedirs(os.path.dirname(config), exist_ok=True)
        with open(config, 'w') as f:
            json.dump({**load_config(config), 'auto_patch': a.auto_patch == 'on'}, f)
        return print(f'automatic patch updates: {a.auto_patch}') or 0
    if a.auto and not load_config(config).get('auto_patch'):
        return print('automatic patch updates are off (avalon update --auto-patch on)') or 0
    slug = repo_slug(core)
    if not slug:
        return print('avalon update: no GitHub repository found (origin is not on github.com; set AVALON_GITHUB_REPO)') or 1
    try:
        rows = releases(slug, fetch)
    except OSError as e:
        return print(f'avalon update: could not read releases of {slug} ({e}); nothing changed') or 1
    cur = current(core)
    found = [r for r in rows if parse_version(r['tag']) > (parse_version(cur or '') or (0, 0, 0))]
    if not found:
        return print(f'up to date ({cur or "no release tag"})') or 0
    print(f'you have {cur or "no release tag"}; newer: ' + ', '.join(r['tag'] for r in found))
    for r in found:
        print(f"\n{r['tag']}  {r['name'] if r['name'] != r['tag'] else ''}".rstrip())
        print('\n'.join('  ' + ln for ln in (r['notes'] or '(no release notes)').splitlines()[:20]))
    if a.check:
        return 0
    target = pick(found, a.to, a.auto, cur)
    if not target:
        return print(f"\nnothing to apply ({'no newer patch release' if a.auto else f'{a.to} is not a newer release'})") or (0 if a.auto else 1)
    if not (a.yes or a.auto) and input(f"\nswitch to {target['tag']}? [y/N] ").strip().lower() != 'y':
        return print('nothing changed') or 0
    return 0 if update(core, target['tag'], doctor=doctor, health=health) else 1


if __name__ == '__main__':
    sys.exit(main())

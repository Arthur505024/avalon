#!/usr/bin/env python3
"""API tokens (<state>/api-tokens.json, sha256 hashes only) and switches (settings repo api.json, missing = off; every change a commit).
Owner only: this command line or the website, never the API itself.
  api_tokens.py create NAME --scope quests:create --project core=hub-web/ [--days 30] [--remote] | revoke ID | list | switch NAME on|off"""
import argparse, fcntl, hashlib, hmac, json, os, secrets, sys, time
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from avalon.config import STATE_DIR  # noqa: E402
import config_store  # noqa: E402
from jsonio import rjson  # noqa: E402

STORE = os.path.join(STATE_DIR, 'api-tokens.json')
SCOPES = ('quests:create', 'quests:read', 'board:read', 'goals:read', 'goals:write')
SETTINGS = 'api.json'
_hash = lambda secret: hashlib.sha256(secret.encode()).hexdigest()  # noqa: E731


def switches():
    """{'enabled': bool, 'endpoints': {name: {'enabled': bool}}}; read on every request so a change needs no restart."""
    v = rjson(config_store.path(SETTINGS))
    return v if isinstance(v, dict) else {}


def is_on(name=None):
    return ((switches() if name is None else (switches().get('endpoints') or {}).get(name)) or {}).get('enabled') is True


def set_switch(name, on, who, endpoints):
    if name != 'api' and name not in endpoints:
        raise ValueError(f'unknown switch {name}; one of: api, {", ".join(endpoints)}')
    if not isinstance(on, bool):
        raise ValueError('on must be true or false')
    s = switches()
    s.update(enabled=on) if name == 'api' else s.setdefault('endpoints', {}).update({name: {'enabled': on}})
    return config_store.write(SETTINGS, s, who, f'API switch {name} {"on" if on else "off"}')


@contextmanager
def _store(path):
    with open(os.open(path + '.lock', os.O_WRONLY | os.O_CREAT, 0o600)) as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = rjson(path) or {'tokens': {}}
        yield data
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)


def create(name, scopes, projects, days=30, remote=False, per_minute=30, per_day=20, path=STORE, now=None):
    """projects = {project: [path prefixes]}. Returns (id, secret); the secret is shown once and never stored."""
    if not scopes or set(scopes) - set(SCOPES) or not projects:
        raise ValueError(f'need scopes from {SCOPES} and at least one --project NAME=PREFIX')
    now, tid = now or time.time(), secrets.token_hex(6)
    secret = f'avk_{tid}_{secrets.token_urlsafe(32)}'
    with _store(path) as data:
        data['tokens'][tid] = dict(name=name, hash=_hash(secret), scopes=list(scopes), projects=projects, remote=bool(remote), created=now,
                                   expires=now + days * 86400, last_used=None, revoked=None, per_minute=per_minute, per_day=per_day, uses=[], quests={})
    return tid, secret


def revoke(tid, path=STORE, now=None):
    with _store(path) as data:
        data['tokens'][tid]['revoked'] = now or time.time()


def listing(path=STORE):
    with _store(path) as data:
        return {k: {f: v for f, v in t.items() if f not in ('hash', 'uses')} for k, t in data['tokens'].items()}


def use(secret, scope, loopback, path=STORE, now=None):
    """Check a Bearer secret and record the use. Returns (token dict with 'id', None) or (None, (status, error, message))."""
    now, scope = now or time.time(), (scope,) if isinstance(scope, str) else tuple(scope)     # any one of several scopes is enough
    tid = secret.split('_')[1] if secret.count('_') >= 2 else ''
    with _store(path) as data:
        t = data['tokens'].get(tid)
        if not t or not hmac.compare_digest(t['hash'], _hash(secret)):
            return None, (401, 'invalid_token', 'Unknown API token.')
        day = time.strftime('%Y-%m-%d', time.gmtime(now))
        t.update(uses=[u for u in t['uses'] if u > now - 60], quests={day: t['quests'].get(day, 0)})
        why = ((401, 'token_revoked' if t['revoked'] else 'token_expired', 'This token can no longer be used; ask the owner for a new one.')
               if t['revoked'] or t['expires'] <= now else
               (403, 'remote_not_allowed', 'This token is accepted only from the same machine.') if not loopback and not t['remote'] else
               (403, 'insufficient_scope', f'This token lacks the {scope[0]} scope.') if not set(scope) & set(t['scopes']) else
               (429, 'rate_limited', f'At most {t["per_minute"]} requests a minute per token.') if len(t['uses']) >= t['per_minute'] else None)
        if not why:
            t['uses'].append(now)
            t['last_used'] = now
        return (None, why) if why else (dict(t, id=tid), None)


@contextmanager
def creating(path=STORE):
    """One quest create at a time (threads and processes): the request_id check, the daily cap and the write happen together."""
    with open(os.open(path + '.create.lock', os.O_WRONLY | os.O_CREAT, 0o600)) as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def quests_today(tid, path=STORE, now=None):
    t = (rjson(path) or {'tokens': {}})['tokens'].get(tid) or {}
    return (t.get('quests') or {}).get(time.strftime('%Y-%m-%d', time.gmtime(now or time.time())), 0)


def count_quest(tid, path=STORE, now=None):
    with _store(path) as data:
        q, day = data['tokens'][tid]['quests'], time.strftime('%Y-%m-%d', time.gmtime(now or time.time()))
        q[day] = q.get(day, 0) + 1


_under = lambda p, root: p.strip('/') == root.strip('/') or p.startswith(root.rstrip('/') + '/')  # noqa: E731


def refusal(body, token):
    """403 reason when the quest falls outside the token's allowlist or touches a path the API never allows."""
    import projects, requests as quest_submit
    proj, paths = body.get('project') or projects.DEFAULT, body['contract']['allowed_paths']
    for p in paths:
        if quest_submit.api_never(p):
            return f'{p} covers engine guards, policies, settings, secrets or CI config, which the API never allows'
    if token and proj not in token['projects']:
        return f'this token may not open quests for project {proj}'
    bad = [p for p in paths if token and not any(_under(p, x) for x in token['projects'][proj])]
    return f'{", ".join(bad)} outside this token\'s allowed paths for {proj}' if bad else None


class DraftDenied(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def submit_draft(tid, path, **draft):
    """Both manual and automatic openings use live permissions and share the API create lock and counter."""
    import requests
    path = path or STORE
    with creating(path):
        t = (rjson(path) or {}).get('tokens', {}).get(tid)
        now = time.time()
        if not t or t['revoked'] or t['expires'] <= now:
            raise DraftDenied(403, 'not_allowed', 'The goal token is missing, revoked or expired.')
        if 'quests:create' not in t['scopes']:
            raise DraftDenied(403, 'insufficient_scope', 'Opening a draft requires quests:create.')
        if why := refusal({'project': draft.get('project'), 'contract': draft}, t):
            raise DraftDenied(403, 'not_allowed', why)
        if quests_today(tid, path, now) >= t['per_day']:
            raise DraftDenied(429, 'daily_cap', f'At most {t["per_day"]} quests a day per token.')
        content = {k: v for k, v in draft.items() if k not in ('backlog_path', 'state_dir')}
        digest = _hash(json.dumps([tid, content], sort_keys=True))
        rec = requests.submit(**draft, api=dict(source='api', token=tid, trust='outside', digest=digest))
        if not rec.get('deduplicated'):
            count_quest(tid, path, now)
        return rec


def main(argv=None):
    from avalon import api_v1
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for k, kw in (('cmd', {'choices': ('create', 'revoke', 'list', 'switch')}), ('arg', {'nargs': '*'}), ('--scope', {'action': 'append', 'default': []}),
                  ('--project', {'action': 'append', 'default': []}), ('--days', {'type': int, 'default': 30}), ('--remote', {'action': 'store_true'})):
        p.add_argument(k, **kw)
    a = p.parse_args(argv)
    if a.cmd == 'create':
        projects = {k: [x for x in v.split(',') if x] for k, _, v in (x.partition('=') for x in a.project)}
        tid, secret = create(a.arg[0], a.scope, projects, a.days, a.remote)
        return print(json.dumps({'id': tid, 'token': secret, 'note': 'Shown once; Avalon keeps only its hash.'}))
    elif a.cmd == 'revoke':
        revoke(a.arg[0])
    elif a.cmd == 'switch':
        set_switch(a.arg[0], a.arg[1] == 'on', f'owner ({os.environ.get("USER", "cli")})', [e['name'] for e in api_v1.ENDPOINTS])
    print(json.dumps(switches() if a.cmd == 'switch' else listing(), indent=1))


if __name__ == '__main__':
    main()

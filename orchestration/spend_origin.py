#!/usr/bin/env python3
"""Spending gate (docs/spend-origins.md): every model call must say where it comes from, and a new install left alone spends no token.
Each call is a line in <STATE>/spend-origins.jsonl (who, why, whose account, which data). record only logs; enforce (the default) refuses.
  spend_origin.py gate FROM TO         for scripts that do not use dispatch: log a call; refused = reason and exit code 3
  spend_origin.py report [--days 28]   callers in the dispatch log that are not cards: calls and API-equivalent dollars per week, and their
  setting"""
import contextlib, datetime, json, os, re, sys, time

import config_store
import paths
import schema_check

NAME = 'spend-origins.json'
LOG = 'spend-origins.jsonl'
TEAM_DOC = 'docs/team-use.md'
GATE_SHIPPED = datetime.datetime(2026, 12, 12, tzinfo=datetime.timezone.utc).timestamp()
# Automations that spend quota: id, its systemd unit, its --from in the dispatch log, suggested limit of calls per week
AUTOMATIONS = [
    ('improve', ['avalon-improve'], [], 70), ('jev-review', ['avalon-jev-review'], [], 20),
    ('drive', ['avalon-drive'], ['drive'], 200), ('heal', ['avalon-heal'], [], 200),
    ('catalogue', ['avalon-catalogue'], [], 20), ('verify', ['avalon-verify', 'agent-logins'], ['verify'], 60),
    ('exam', [], ['exam'], 100), ('night', ['avalon-nightly', 'avalon-nightly-evening'], ['avalon-night', 'avalon-day'], 400),
    ('reboot', ['avalon-reboot'], [], 20), ('tidy', ['avalon-tidy'], [], 2), ('scheduler', ['avalon-scheduler'], ['scheduler'], 2000),
    ('usage', ['avalon-usage'], ['usage'], 200),     # claude-usage.sh: paid probes with Haiku and Fable
]
_S, _I = {'type': 'string', 'minLength': 1}, {'type': 'integer', 'minimum': 0}
SCHEMA = {'type': 'object', 'required': ['mode', 'automations'], 'additionalProperties': False, 'properties': {
    'mode': {'enum': ['record', 'enforce']}, 'owner': _S,
    'accounts': {'type': 'array', 'items': {'type': 'object', 'required': ['vendor', 'id', 'plan'], 'additionalProperties': False,
                 'properties': {'vendor': _S, 'id': _S, 'plan': {'enum': ['personal', 'team', 'api']}, 'person': _S}}},
    'automations': {'type': 'array', 'items': {'type': 'object', 'required': ['id', 'on', 'weekly_calls'], 'additionalProperties': False,
                    'properties': {'id': _S, 'on': {'type': 'boolean'}, 'weekly_calls': _I, 'by': _S,
                                   'units': {'type': 'array', 'items': _S}, 'callers': {'type': 'array', 'items': _S}}}}}}
PERSON_CALLERS = {'hub', 'claude', 'gemini', 'codex', 'grok', 'agclaude'}     # agents in a conversation: a person only there, not from a timer


def defaults(on=False, mode='enforce'):
    """New install: all off, enforce. on=True, mode='record' is the start for a machine that used them before: nothing changes there."""
    return {'mode': mode, 'owner': 'owner', 'accounts': [],
            'automations': [{'id': i, 'on': on, 'weekly_calls': n, 'units': u, 'callers': c} for i, u, c, n in AUTOMATIONS]}


def _log_path():
    return os.path.join(paths.STATE, LOG)


def _append(row):
    """One line into the spend log. If it cannot be written, the call goes on."""
    try:
        with open(os.open(_log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    except OSError:
        pass


def _pre_gate_install():
    """The dispatch log is older than the gate: this machine used the automations before, so the owner had switched them on."""
    for p in ('conductor-ledgers/dispatch.jsonl', 'dispatch.jsonl'):
        try:
            with open(os.path.join(paths.STATE, p)) as f:
                return 0 < float(json.loads(f.readline()).get('ts') or 0) < GATE_SHIPPED
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return False


def settings():
    # only read: config_store.path would create ~/.config, and that changes the arguments of the sandbox
    f = os.path.join(paths.get('PRIVATE'), 'settings', NAME)
    v, errs = config_store._load(NAME, f)
    if not errs and (v is not None or os.path.lexists(f)):
        errs = schema_check.validate(v, SCHEMA)
    if errs:        # the owner's file is there but broken: not the same as none. Never write it; paid automations stop
        problem = f'settings/{NAME} is broken: {schema_check.describe(errs)}'[:300]
        if schema_check.warn_once(NAME, errs, using='every automation off'):
            # stderr may be captured and dropped (the quota refresh does that): keep today's warning in the spend log too
            _append({'ts': int(time.time()), 'warning': problem})
        return dict(defaults(), problem=problem)
    if v is not None:
        # Settings from before 'usage' existed: add it, switched off, and keep what the user chose
        configured = {a['id'] for a in v['automations']}
        v['automations'].extend(a for a in defaults()['automations'] if a['id'] == 'usage' and a['id'] not in configured)
        return v
    if v is None and _pre_gate_install():
        seed = defaults(on=True, mode='record')
        try:
            config_store.write(NAME, seed, 'avalon', 'spend origins: keep this host\'s automations on, record-only')
        except Exception:       # read-only in a sandbox: use it now, write it another time
            pass
        return seed
    return defaults(mode='record') if _in_tests() else defaults()


def _in_tests():
    """In tests without settings (flag, test tools loaded, temporary HOME) only log. The gate's own tests replace this to try a new install."""
    import pwd
    return bool(os.environ.get('AVALON_TESTS_RUNNING') or hasattr(sys.modules.get('_util'), 'REAL_HOME')
                or os.path.realpath(os.path.expanduser('~')) != os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))


def unit_of(cgroup_text):
    """Text of /proc/self/cgroup -> name of the systemd unit that started us (without .service), or None."""
    m = re.findall(r'/([\w@.-]+?)\.service\b', cgroup_text or '')
    return m[-1] if m else None


def _my_unit():
    with contextlib.suppress(OSError), open('/proc/self/cgroup') as f:
        return unit_of(f.read())


def _rows(path, tail=None):
    try:
        with open(path) as f:
            lines = f.read().splitlines()[-tail:] if tail else f.read().splitlines()
    except OSError:
        return []
    out = []
    for x in lines:
        with contextlib.suppress(ValueError):
            out.append(json.loads(x))
    return [r for r in out if isinstance(r, dict)]


def _weekly_used(aid, now):
    return sum(r.get('allowed') is True and (r.get('why') or {}).get('automation') == aid and now - r.get('ts', 0) < 7 * 86400
               for r in _rows(_log_path(), 20000))


def resolve(frm, to, provider_kind, flow, env, conf, unit=None, now=None):
    """The origin of a call as a dict; valid=False comes with a reason. Writes nothing and refuses nothing."""
    now = now or time.time()
    owner = conf.get('owner') or 'owner'
    acct = next((x for x in conf.get('accounts') or [] if x.get('vendor') == to), {})
    rec = {'ts': int(now), 'caller': frm, 'to': to, 'unit': unit,
           'who': {'person': env.get('AVALON_PERSON') or owner, 'role': env.get('AVALON_ROLE') or 'owner'},
           'account': {'vendor': to, 'id': acct.get('id') or f'{to}:default', 'plan': acct.get('plan') or 'personal'},
           'data': {'project': flow.get('region')}, 'valid': True, 'reason': ''}
    autos = {a['id']: a for a in conf.get('automations') or []}
    match = env.get('AVALON_AUTOMATION') or next((a['id'] for a in autos.values()
                                                  if unit in (a.get('units') or []) or frm in (a.get('callers') or [])), None)
    if provider_kind == 'ollama':
        rec['why'] = {'kind': 'local', 'free': True}
    elif flow.get('request'):
        rec['why'] = {'kind': 'quest', 'id': flow['request']}
    elif flow.get('parent'):
        rec['why'] = {'kind': 'job', 'id': flow['parent']}
    elif match:
        a = autos.get(match) or {}
        rec['why'] = {'kind': 'automation', 'automation': match}
        rec['who']['person'] = a.get('by') or owner
        if not a.get('on'):
            rec.update(valid=False, reason=f'automation "{match}" is off (turn it on in settings/{NAME})')
        elif (used := _weekly_used(match, now)) >= int(a.get('weekly_calls') or 0):
            rec.update(valid=False, reason=f'automation "{match}" used its weekly limit ({used}/{a.get("weekly_calls")})')
    elif frm == 'arthur' and env.get('AVALON_FROM_CONSOLE') == '1':
        rec['why'] = {'kind': 'console'}
    elif frm in PERSON_CALLERS and '1' in (env.get('CLAUDECODE'), env.get('AVALON_CONVERSATION')) and not (unit or '').startswith('avalon-'):
        rec['why'] = {'kind': 'conversation', 'agent': frm}
    else:
        rec['why'] = {'kind': 'none'}
        rec.update(valid=False, reason=f'no task, conversation or enabled automation behind caller "{frm}"'
                   + (f' (unit {unit})' if unit else ''))
    if not rec['valid'] and conf.get('problem'):
        rec['reason'] = f"{conf['problem']}; {rec['reason']}"
    if rec['valid'] and rec['account']['plan'] == 'personal' and acct.get('person', owner) != rec['who']['person']:
        rec.update(valid=False, team=True, reason=f'for team use see {TEAM_DOC}')
    return rec


def gate(frm, to, provider_kind, flow, env=None, now=None, *, create_state=False):
    """Called where a job is dispatched: log it, return (allowed?, reason). If the log cannot be written, the call goes on."""
    env = os.environ if env is None else env
    conf = settings()
    rec = resolve(frm, to, provider_kind, flow, env, conf, unit=_my_unit(), now=now)
    rec['mode'] = conf.get('mode', 'enforce')
    rec['allowed'] = rec['valid'] or rec['mode'] == 'record'
    rec['job_id'] = flow.get('id')
    try:
        if create_state:        # the command line may create it; dispatch must not before the sandbox is set up
            os.makedirs(paths.STATE, mode=0o700, exist_ok=True)
    except OSError:
        pass
    _append(rec)
    return rec['allowed'], ('' if rec['valid'] else f'not sent: {rec["reason"]}')


def report(days=28):
    """Callers in the dispatch log that are not cards: calls and API-equivalent dollars per week, and the setting they belong to."""
    import conductor_ledgers, estimate
    since, weeks, agg = time.time() - days * 86400, days / 7, {}
    own = {c: a[0] for a in AUTOMATIONS for c in a[2]} | dict.fromkeys(PERSON_CALLERS | {'arthur'}, 'conversation') | {'local_triage': 'local (exempt)'}
    for r in _rows(os.path.join(paths.STATE, conductor_ledgers.DISPATCH_LOG)):
        if (r.get('ts') or 0) >= since and not r.get('request') and not r.get('parent'):
            g = agg.setdefault(r.get('from') or '?', [0, 0.0])
            g[0], g[1] = g[0] + 1, g[1] + (estimate.equiv_usd(r)[0] or 0.0)
    return '\n'.join(['| caller | calls / week | API-equivalent USD / week | owning setting |', '|---|---|---|---|'] +
                     [f'| {k} | {n / weeks:.0f} | {u / weeks:.2f} | {own.get(k, "?")} |' for k, (n, u) in sorted(agg.items(), key=lambda x: -x[1][0])])


if __name__ == '__main__':
    if sys.argv[1:2] == ['report']:
        print(report(int(sys.argv[3]) if sys.argv[2:3] == ['--days'] else 28))
    elif sys.argv[1:2] == ['gate'] and len(sys.argv) == 4:
        ok, why = gate(sys.argv[2], sys.argv[3], None, {'id': None, 'request': None, 'parent': None, 'region': 'hub'}, create_state=True)
        if not ok:
            print(why, file=sys.stderr)
            sys.exit(3)
    else:
        sys.exit(__doc__)

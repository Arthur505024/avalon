"""Rule proposals, the owner-only API (GET /api/rule-proposals and the POST actions; the routes are in server.py). It returns only codes and
parameters, never sentences: the page translates them. Storage and stages are in orchestration/rules/proposals.py. Groups: needs_you =
candidates not promoted yet, proposals that passed the shadow gate and wait for the owner, and those that cannot be simulated; running = the
others in progress; recently_closed = closed within CLOSED_DAYS days."""
import datetime, json, os

CLOSED_DAYS = 14
SIM_METRICS = ('merged_per_day', 'lead_p50_s', 'parked_rate', 'quota_unused_pct')   # the four columns of the table, in the order of its header
ACTIONS = ('proposals.promote', 'proposals.approve', 'proposals.reject', 'proposals.keep_shadow', 'proposals.undo',
           'approval_mode.get', 'approval_mode.set')
FIELDS = ('id', 'kind', 'point', 'rule_id', 'param', 'before', 'after', 'direction')


class Refused(Exception):                       # → {ok: false, error: code}; status is the HTTP status
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def _rules():
    from rules import proposals, registry, shadow
    return proposals, registry, shadow


def _scenarios(path):
    """Result file of a finished simulation (JSON of sim compare, sim.path of the proposal) → the four columns for each scenario:
    {scenario: {metric: {before, after, outcome: better|worse|same}}}; before is a mean, after = before + mean paired difference."""
    try:
        with open(path, encoding='utf-8') as f:
            scens = json.load(f).get('scenarios') or {}
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    out = {}
    for name, s in scens.items():
        row = {}
        for m in SIM_METRICS:
            d = ((s or {}).get('diff') or {}).get(m) or {}
            b, mean = d.get('before'), d.get('mean')
            row[m] = {'before': b, 'after': None if b is None or mean is None else round(b + mean, 6),
                      'outcome': 'better' if d.get('better') else 'worse' if d.get('worse') else 'same'}
        out[name] = row
    return out or None


def _sim(p):
    s = p.get('sim')
    if not s:
        return None
    out = {'state': s.get('state'), 'passed': s.get('passed') is True, 'verdict': s.get('verdict')}
    if s.get('state') == 'done' and s.get('path'):
        sc = _scenarios(s['path'])
        if sc:
            out['scenarios'] = sc
    if s.get('state') == 'cannot':
        out['cannot'] = ({'code': 'point_not_simulated', 'point': p['point']} if p['point'] != 'start'
                         else {'code': 'new_rule_no_code'} if p['kind'] == 'new_rule' else {'code': 'cannot_simulate'})
    return {**out, 'error': 'sim_error'} if s.get('error') else out


def _shadow(p, now, shadow):
    sh = p.get('shadow')
    if not sh:
        return None
    try:
        with open(shadow.div_path(p['id']), encoding='utf-8') as f:
            div = sum(1 for line in f if line.strip())
    except OSError:
        div = 0
    day = None
    if sh.get('started_at'):
        day = min(sh.get('days') or 0, (now - datetime.datetime.fromisoformat(sh['started_at'])).days + 1)
    g = sh.get('gate') or {}
    return {'state': sh.get('state'), 'day': day, 'days': sh.get('days'), 'divergences': div, 'extended': bool(sh.get('extended')),
            'gate': {'passed': g.get('passed'), **{k: g.get(k) for k in ('ticks', 'errors', 'decisions')}} if g else None}


def _contribution(p):
    ck = p.get('check')
    last = (ck.get('runs') or [None])[-1] if ck else None
    return None if not ck else {'value': (last or {}).get('contribution'), 'no_contribution_streak': ck.get('streak', 0),
                                'state': ck.get('state'), 'retire_id': ck.get('retire_id')}


def _waits_owner(p, proposals):
    ap, gate_at = p.get('approval') or {}, ((p.get('shadow') or {}).get('gate') or {}).get('at')
    if p['stage'] == 'Shadow' and proposals.gates_ok(p) and ap.get('state') == 'owner' and ap.get('gate_at') == gate_at:
        return 'approve'
    if p['stage'] == 'Simulated' and (p.get('sim') or {}).get('state') == 'cannot':
        return 'cannot_simulate'
    return None


def _item(p, now, mods):
    proposals, _, shadow = mods
    return {'type': 'proposal', **{k: p.get(k) for k in FIELDS}, 'stage': p['stage'], 'reason': p.get('reason'),
            'proposed_by': p.get('proposed_by'), 'needs': _waits_owner(p, proposals),
            'results': {'sim': _sim(p), 'shadow': _shadow(p, now, shadow), 'contribution': _contribution(p)},
            'created_at': p.get('created_at'), 'updated_at': p.get('updated_at')}


def _plans():
    """Plan cards that wait for approval (guarded / manual mode): id = plan-<card id>; approve and reject use the same two actions."""
    plan_kind = __import__('quest_runner').plan_steps   # load the runner first: steps.plan_kind loads from it
    out = []
    for qid, st in plan_kind.waiting():
        try:
            cards = [c.get('title') and c['title'] + ''.join(f' ({k}: {c[k]})' for k in ('goal', 'project') if c.get(k))      # another place than the plan's
                     for c in json.loads(st['draft']).get('cards') or []]
        except (ValueError, AttributeError, TypeError):
            cards = []
        out.append({'type': 'plan', 'id': f'plan-{qid}', 'quest_id': qid, 'kind': 'plan', 'stage': 'Proposed', 'needs': 'approve',
                    'cards': cards, 'drafts': plan_kind.draft_hash(st), 'proposed_by': (st.get('built_by') or [None])[0],
                    'mode': (st.get('approval') or {}).get('mode')})
    return out


def _plan_act(action, pid, user, reason, drafts):
    plan_kind = __import__('quest_runner').plan_steps   # load the runner first: steps.plan_kind loads from it
    if action not in ('proposals.approve', 'proposals.reject'):
        raise Refused('not_allowed_now', 409)
    if action == 'proposals.reject' and not (isinstance(reason, str) and reason.strip()):
        raise Refused('reason_required')
    try:
        plan_kind.decide(pid[5:], 'approve' if action == 'proposals.approve' else 'reject', user, reason or '', owner=True, drafts=drafts)
    except LookupError:                                  # the draft has changed: an approval must never count for an unseen one
        raise Refused('illegal_move', 409)
    except ValueError:
        raise Refused('not_found', 404)
    return {'ok': True, 'id': pid, 'stage': 'Approved' if action == 'proposals.approve' else 'Rejected', 'reason': reason}


def listing(now=None):
    mods = _rules()
    proposals, registry, _ = mods
    now = proposals._now(now)
    data = proposals.load() if os.path.exists(proposals.config_store.path(proposals.FILE)) else {'candidates': [], 'proposals': []}
    groups = {'needs_you': [], 'running': [], 'recently_closed': []}
    for c in data['candidates']:
        if not c.get('proposal_id'):
            groups['needs_you'].append({'type': 'candidate', **{k: c.get(k) for k in FIELDS}, 'stage': 'Candidate',
                                        'direction': proposals.direction(c.get('kind'), c.get('rule_id'), c.get('param'),
                                                                         c.get('before'), c.get('after')),
                                        'needs': 'promote', 'proposed_by': c.get('by'), 'created_at': c.get('created_at')})
    cutoff = now - datetime.timedelta(days=CLOSED_DAYS)
    for p in data['proposals']:
        it = _item(p, now, mods)
        if p['stage'] in proposals.CLOSED:
            if datetime.datetime.fromisoformat(p.get('updated_at') or p['created_at']) >= cutoff:
                groups['recently_closed'].append(it)
        else:
            groups['needs_you' if it['needs'] else 'running'].append(it)
    groups['needs_you'] += _plans()
    groups['recently_closed'].sort(key=lambda x: x['updated_at'] or '', reverse=True)
    spec = registry.REGISTRY['approval_mode']
    return {'groups': groups, 'needs_you_count': len(groups['needs_you']),
            'approval_mode': {'value': registry.get('approval_mode'), 'choices': list(spec['choices']), 'default': spec['default']}}


def act(user, body):
    """The server has already checked that this is the owner. Returns {ok: true, ...}; raises Refused if it may not be done."""
    proposals, registry, _ = _rules()
    action = body.get('action')
    if action not in ACTIONS:
        raise Refused('unknown_action')
    if action == 'approval_mode.get':
        return {'ok': True, 'value': registry.get('approval_mode'), 'choices': list(registry.REGISTRY['approval_mode']['choices'])}
    if action == 'approval_mode.set':
        try:
            changed = registry.set('approval_mode', body.get('value'), user, 'set by the owner on the rules page', owner=True)
        except ValueError:
            raise Refused('bad_mode')
        return {'ok': True, 'value': registry.get('approval_mode'), 'changed': bool(changed)}
    pid = body.get('id')
    if body.keys() - {'action', 'id', 'reason', *(('drafts',) if str(pid).startswith('plan-') else ())} or not isinstance(pid, str) or not pid:
        raise Refused('approval_mode_via_proposal' if body.keys() & {'value', 'mode', 'approval_mode'} else 'bad_request')
    if pid.startswith('plan-'):
        return _plan_act(action, pid, user, body.get('reason'), body.get('drafts'))
    data = proposals.load()
    pool = data['candidates'] if action == 'proposals.promote' else data['proposals']
    target = next((x for x in pool if x.get('id') == pid), None)
    if target is None:
        raise Refused('not_found', 404)
    if {target.get('rule_id'), target.get('param'), target.get('point')} & set(proposals.PROTECTED + ('simulator',)):
        raise Refused('approval_mode_via_proposal' if 'approval_mode' in (target.get('rule_id'), target.get('param'))
                      else 'protected_setting', 403)
    reason = body.get('reason')
    if action == 'proposals.reject' and not (isinstance(reason, str) and reason.strip()):
        raise Refused('reason_required')
    try:
        p = {'proposals.promote': lambda: proposals.promote(pid, user, 'promoted by the owner'),
             'proposals.approve': lambda: proposals.approve(pid, user, owner=True),
             'proposals.reject': lambda: proposals.reject(pid, user, reason, owner=True),
             'proposals.keep_shadow': lambda: proposals.keep_in_shadow(pid, user, 'kept in shadow by the owner', owner=True),
             'proposals.undo': lambda: proposals.undo(pid, user, owner=True)}[action]()
    except proposals.IllegalMove:
        raise Refused('illegal_move', 409)
    except ValueError:
        raise Refused('not_allowed_now', 409)
    return {'ok': True, 'id': p['id'], 'stage': p['stage'], 'reason': p.get('reason')}

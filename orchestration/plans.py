#!/usr/bin/env python3
"""The subscription plan of each vendor: declared in plans.json, and detected from what the tools tell us.

  declared(vendor)  name of the plan in plans.json; NOT_SET when the vendor is there with plan null; None when it is not there
  detected(vendor)  plan the vendor reports. claude: the quota tier in ~/.claude.json (of oauthAccount only CLAUDE_FIELDS are read, and
                    .credentials.json never), else plan in status/logins.json. Others: quota.plan in roster.json. None when unknown
  compare()         {vendor: {declared, detected, match}}. match goes by detected_aliases in plans.json and the name itself, ignoring case;
                    None when one of them is unknown. The code names no plan. Prices come from plans.json only: no vendor reports them
vendor = the id used by dispatch (claude, gemini, codex, ...). Standard library only.
"""
import json, os, sys

import config_store
import paths

HERE = os.path.dirname(os.path.realpath(__file__))
PLANS = os.path.join(HERE, 'plans.json')
NOT_SET = 'plan not set'     # the vendor is listed, but the user has not named a plan (public default)
CLAUDE_FIELDS = ('userRateLimitTier', 'subscriptionType', 'organizationType')


def _rjson(p):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def table(path=None):
    d = (_rjson(path) if path else config_store.read_engine('plans.json', PLANS)) or {}
    return {k: v for k, v in d.items() if not k.startswith('_') and isinstance(v, dict)}


def info(vendor, path=None):
    """{plan, monthly_usd}: both None without this vendor; NOT_SET and None when no plan is named."""
    p = table(path).get(vendor)
    if p is None:
        return {'plan': None, 'monthly_usd': None}
    if not p.get('plan'):
        return {'plan': NOT_SET, 'monthly_usd': None}
    return {'plan': p['plan'], 'monthly_usd': p.get('monthly_usd')}


def declared(vendor, path=None):
    return info(vendor, path)['plan']


def claude_account(home=None):
    """Only CLAUDE_FIELDS of oauthAccount in ~/.claude.json; {} when it cannot be read."""
    acc = (_rjson(os.path.join(home or os.path.expanduser('~'), '.claude.json')) or {}).get('oauthAccount')
    return {k: acc.get(k) for k in CLAUDE_FIELDS if isinstance(acc.get(k), str)} if isinstance(acc, dict) else {}


def detected(vendor, roster=None, logins=None, home=None):
    if vendor == 'claude':
        tier = claude_account(home).get('userRateLimitTier')
        if tier:
            return tier
        logins = _rjson(os.path.join(paths.get('STATUS'), 'logins.json')) if logins is None else logins
        me = os.environ.get('USER') or 'hub'
        for a in sorted((logins or {}).get('agents') or [], key=lambda a: a.get('account') != me):
            for p in a.get('providers') or []:
                if p.get('provider') == 'claude' and isinstance(p.get('plan'), str):
                    return p['plan']
        return None
    roster = _rjson(os.path.join(paths.get('STATE'), 'roster.json')) if roster is None else roster
    for x in (roster or {}).get('agents') or []:
        plan = (x.get('quota') or {}).get('plan') if x.get('agent') == vendor else None
        if isinstance(plan, str) and plan:
            return plan
    return None


def matches(vendor, value, path=None):
    """Does value fit the declared plan (its name or detected_aliases)? None when one of them is missing."""
    p = table(path).get(vendor) or {}
    if not value or not p.get('plan'):
        return None
    ok = {str(a).strip().lower() for a in [p['plan'], *(p.get('detected_aliases') or [])]}
    return value.strip().lower() in ok


def compare(roster=None, logins=None, home=None, path=None):
    out = {}
    for v in table(path):
        d = detected(v, roster, logins, home)
        out[v] = {'declared': declared(v, path), 'detected': d, 'match': matches(v, d, path)}
        if v == 'claude':
            out[v]['claude_account'] = claude_account(home)
    return out


def mismatches(**kw):
    return [dict(r, vendor=v) for v, r in compare(**kw).items() if r['match'] is False]


def mismatch_text(r):
    return f'{r["vendor"]}: declared {r["declared"]}, vendor reports {r["detected"]}'


if __name__ == '__main__':
    json.dump(compare(), sys.stdout, ensure_ascii=False, indent=1)
    print()

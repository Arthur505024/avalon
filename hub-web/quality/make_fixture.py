#!/usr/bin/env python3
"""Turns a real /api/state into made-up data (for tests/fixtures/frontend/state.json) by an allow list:
  - numbers, booleans and null stay; all time stamps are shifted so that now = 1796287353
  - strings stay only if they match ^[a-z0-9_:.-]{1,24}$ and do not look like a secret; others become `Sample text <n>` (empty stays empty);
    also refused: IP addresses, 6+ digits in a row, 12+ characters with letters and digits (unless ALLOW_PATTERNS matches)
  - --check uses the same safe_string as the generator
  - keys that look like data (with / @ or a space, or longer than 32) become key<n>
  - lists keep the first 3 items; those that the home page needs for its nodes (KEEP_ALL) keep all
Usage:
  make_fixture.py --from <real state.json> --out tests/fixtures/frontend/state.json
  make_fixture.py --check tests/fixtures/frontend/state.json     list strings that are not on the allow list; exit 1 if there are any
"""
import argparse, datetime, json, re, sys

FIXED_NOW = 1796287353
SAFE = re.compile(r'^[a-z0-9_:.-]{1,24}$')
SECRETISH = re.compile(r'token|key|secret|passw|cookie|bearer', re.I)
SAMPLE = re.compile(r'^Sample text \d+$')
KEEP_ALL = {'agents', 'providers', 'services', 'accounts', 'credentials', 'working', 'devices', 'llm_loaded', 'llm_models',
            'schedules', 'jobs'}
MAX_LIST = 3
EPOCH_LO, EPOCH_HI = 1_500_000_000, 2_200_000_000


# Long letter-digit patterns that are known to be safe (the whole string must match): worktree names, jobs-/run- ids, model names, systemd units
ALLOW_PATTERNS = [
    re.compile(r'^wt-[0-9a-f]{8}$'),
    re.compile(r'^jobs-[a-z0-9-]+$'),
    re.compile(r'^run-[a-z0-9-]+$'),
    re.compile(r'^[a-z]+(-[a-z]+)*-\d{1,3}([.-]\d{1,3})*(-[a-z]+)*$'),       # gpt-6.1-terra、claude-sonnet-5-5
    re.compile(r'^[a-z0-9_-]+\.timer$'),
    re.compile(r'^[a-z0-9_-]+\.service$'),
]
IPV4 = re.compile(r'(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])')
IPV6 = re.compile(r'^[0-9a-f:]+$')
DIGITS6 = re.compile(r'\d{6,}')


def _looks_ipv6(s):
    return bool(IPV6.match(s)) and s.count(':') >= 2 and bool(re.search(r'\d', s)) and ('::' in s or s.count(':') >= 4 or bool(re.search(r':[0-9a-f]{4}\b', s)))


def safe_string(s):
    """May this string stay as it is? Refused: words that suggest a secret, IPv4 / IPv6, 6 or more digits in a row,
    12 or more characters with both letters and digits that ALLOW_PATTERNS does not match (such a mix looks like a token)."""
    if not SAFE.match(s) or SECRETISH.search(s):
        return False
    if IPV4.search(s) or _looks_ipv6(s):
        return False
    allowed = any(p.match(s) for p in ALLOW_PATTERNS)
    if DIGITS6.search(s) and not allowed:
        return False
    if len(s) >= 12 and re.search(r'\d', s) and re.search(r'[a-z]', s) and not allowed:
        return False
    return True


def taipei(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone(datetime.timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')


class Scrubber:
    def __init__(self, shift):
        self.shift = shift
        self.n = 0
        self.k = 0

    def sample(self):
        self.n += 1
        return f'Sample text {self.n}'

    def key(self, k):
        if '/' in k or '@' in k or re.search(r'\s', k) or len(k) > 32:
            self.k += 1
            return f'key{self.k}'
        return k

    def walk(self, v, name=''):
        if isinstance(v, bool) or v is None:
            return v
        if isinstance(v, (int, float)):
            return v + self.shift if EPOCH_LO <= v <= EPOCH_HI else v
        if isinstance(v, str):
            if v == '':
                return ''
            return v if safe_string(v) else self.sample()
        if isinstance(v, list):
            items = v if name in KEEP_ALL else v[:MAX_LIST]
            return [self.walk(x, name) for x in items]
        if isinstance(v, dict):
            return {self.key(k): self.walk(x, k) for k, x in v.items()}
        return self.sample()


def scrub_state(state):
    real_now = state.get('now')
    shift = FIXED_NOW - int(real_now) if isinstance(real_now, (int, float)) else 0
    out = Scrubber(shift).walk(state)
    out['now'] = FIXED_NOW
    out['now_taipei'] = taipei(FIXED_NOW)       # the home page uses split(' ')[1], so keep the form "date time"
    return out


def check(obj, path='$', bad=None):
    """List strings and keys in the output that are not on the allow list. now_taipei is the only exception (computed from the fixed time)."""
    bad = [] if bad is None else bad
    if isinstance(obj, str):
        if obj and not safe_string(obj) and not SAMPLE.match(obj) and path != '$.now_taipei':
            bad.append((path, obj[:60]))
    elif isinstance(obj, list):
        for i, x in enumerate(obj):
            check(x, f'{path}[{i}]', bad)
    elif isinstance(obj, dict):
        for k, x in obj.items():
            if '/' in k or '@' in k or re.search(r'\s', k) or len(k) > 32:
                bad.append((f'{path}.{k[:20]}', 'KEY'))
            check(x, f'{path}.{k}', bad)
    return bad


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--from', dest='src'); ap.add_argument('--out'); ap.add_argument('--check')
    a = ap.parse_args(argv)
    if a.check:
        with open(a.check) as f:
            bad = check(json.load(f))
        for p, s in bad[:50]:
            print(f'not whitelisted: {p} = {s!r}')
        print(f'{len(bad)} non-whitelisted strings')
        return 1 if bad else 0
    if not (a.src and a.out):
        ap.error('need --from and --out (or --check FILE)')
    with open(a.src) as f:
        state = json.load(f)
    out = scrub_state(state)
    with open(a.out, 'w') as f:
        json.dump(out, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write('\n')
    bad = check(out)
    print(f'wrote {a.out}: {len(json.dumps(out))} bytes, {len(bad)} non-whitelisted strings')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())

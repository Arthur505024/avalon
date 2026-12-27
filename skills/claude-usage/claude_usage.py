#!/usr/bin/env python3
"""Claude quota readings: parse the rate_limit_event in stream-json and merge its windows into the quota file (the newer reading wins).

Shared by claude-usage.sh (probes) and dispatch (readings that come with real jobs), which write the same file.

Windows: every key of rate_limit_info.unifiedWindows is kept; `seven_day_overage_included` is renamed `fable_week`
(Fable's own weekly quota, reported only by calls that use Fable). Each window has its own checked_at.

  claude_usage.py parse RAW.jsonl [--write F]... [--json] [--gate N] [--model M]    (used by claude-usage.sh)
"""
import datetime, fcntl, json, os, re, sys, time, zoneinfo

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.normpath(f'{HERE}/../../orchestration')) if os.path.normpath(f'{HERE}/../../orchestration') not in sys.path else None
import paths  # noqa: E402  where all host paths come from (orchestration/paths.py)

TZ = datetime.timezone(datetime.timedelta(hours=8))
ALIAS = {'seven_day_overage_included': 'fable_week'}
RESERVED = {'checked_at', 'checked_taipei', 'account', 'status', 'overage', 'probe_model', 'source', 'windows'}
LOCK = f'{paths.STATE}/usage/claude.lock'
FABLE_PROBE_MAX_AGE = 3 * 3600          # no probe while the fable_week reading is younger than 3 hours (a probe costs about 15k tokens)


def window_key(k):
    k = ALIAS.get(k, k)
    return k if isinstance(k, str) and re.fullmatch(r'[a-z0-9_]{1,40}', k) and k not in RESERVED else None


def _win(w, ts):
    if not isinstance(w, dict) or not isinstance(w.get('utilization'), (int, float)):
        return None
    r = w.get('resetsAt')
    r = int(r) if isinstance(r, (int, float)) and r > 0 else None
    return {'used_pct': round(w['utilization'] * 100), 'status': w.get('status'), 'resets_at': r,
            'resets_taipei': datetime.datetime.fromtimestamp(r, TZ).strftime('%m/%d %H:%M') if r else None, 'checked_at': int(ts)}


def parse_info(info, now=None, model=None, source=None):
    """rate_limit_info → quota file format (windows at the top level: five_hour, seven_day, fable_week…); None if there is no reading."""
    if not isinstance(info, dict):
        return None
    now = int(now or time.time())
    res = {'checked_at': now, 'checked_taipei': datetime.datetime.fromtimestamp(now, TZ).strftime('%Y-%m-%d %H:%M'),
           'account': os.environ.get('USER', ''), 'status': info.get('status'), 'overage': info.get('overageStatus')}
    if model:
        res['probe_model'] = model
    if source:
        res['source'] = source
    n = 0
    for k, w in (info.get('unifiedWindows') or {}).items():
        key, v = window_key(k), _win(w, now)
        if key and v:
            res[key] = v
            n += 1
    if not n and info.get('rateLimitType'):         # the old format gives only the tightest window
        key, v = window_key(info['rateLimitType']), _win(info, now)
        if key and v:
            res[key] = v
            n += 1
    return res if n else None


# One window per line. The reset part may be missing (just after a reset); across a new year the CLI adds the year; the zone is this machine's.
_USAGE_RE = re.compile(r'^[ \t]*Current (session|week \(([^)\n]+)\))[ \t]*:[ \t]*(\d{1,3})% used\b(?:[^\n]*?\bresets\s+'
                       r'(?:([A-Z][a-z]{2}) (\d{1,2}),?\s+(?:at\s+)?(?:(\d{4}),?\s+(?:at\s+)?)?)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*\(([^)\n]+)\))?([^\n]*)$', re.I | re.M)
_MAIN_RE = re.compile(r'^\s*Current (?:(session)|week \(all models\))', re.I | re.M)   # lines of the main windows
_MON = {m: i + 1 for i, m in enumerate('jan feb mar apr may jun jul aug sep oct nov dec'.split())}


def _zone(name):
    """'(Asia/Taipei)' → time zone object; None if unknown or if this machine has no time zone data. UTC works without that data."""
    if name.strip().upper() in ('UTC', 'ETC/UTC', 'GMT', 'ETC/GMT'):
        return datetime.timezone.utc
    try:
        return zoneinfo.ZoneInfo(name.strip())
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _epoch(t, now):
    """Local time → epoch. When clocks go back, an hour happens twice: take the earlier one, or the later one if only the earlier has passed."""
    a, b = sorted(t.replace(fold=f).timestamp() for f in (0, 1))
    return b if a <= now < b else a


def _usage_reset(mon, day, year, hh, mm, ap, tz, now):
    """'Dec 10, 8am' (local) → epoch. No year: the nearest one, at most a day ago. No date: the next time the clock shows this."""
    base, h = datetime.datetime.fromtimestamp(now, tz), int(hh) % 12 + (12 if ap.lower() == 'pm' else 0)
    if not mon:
        t = base.replace(hour=h, minute=int(mm or 0), second=0, microsecond=0)
        return int(_epoch(t if _epoch(t, now) > now else t + datetime.timedelta(days=1), now))
    ts = []
    for y in ([int(year)] if year else (base.year - 1, base.year, base.year + 1)):
        try:        # Feb 29 does not exist in most years: skip that year, not the whole reading
            ts.append(_epoch(base.replace(year=y, month=_MON[mon.lower()], day=int(day), hour=h, minute=int(mm or 0), second=0, microsecond=0), now))
        except ValueError:
            pass
    return next((int(t) for t in ts if t >= now - 86400), None)


def parse_usage_text(text, now=None):
    """Output of `claude -p /usage` → quota file format (five_hour, seven_day, <model>_week); None if not recognised.
    If the line of a main window does not parse, refuse the whole reading: a partial one would silently leave that window at its old value."""
    try:
        now = int(now or time.time())
        res = {'checked_at': now, 'checked_taipei': datetime.datetime.fromtimestamp(now, TZ).strftime('%Y-%m-%d %H:%M'),
               'account': os.environ.get('USER', ''), 'source': 'usage-command'}
        for m in _USAGE_RE.finditer(str(text or '')):
            kind, model, pct, mon, day, year, hh, mm, ap, zone, rest = m.groups()
            model = (model or '').strip().lower()
            key, extra = ('five_hour', {}) if kind.lower() == 'session' else ('seven_day', {}) if model == 'all models' else \
                (window_key(re.sub(r'[^a-z0-9]+', '_', model).strip('_') + '_week'), {'model': model})
            tz = _zone(zone) if zone else None
            if zone and tz is None:
                return None
            r = _usage_reset(mon, day, year, hh, mm, ap, tz, now) if tz is not None else None
            fresh = not zone and int(pct) == 0 and 'reset' not in rest.lower()      # 0% without a reset time = the window has not started
            if key and (r or fresh):
                res[key] = dict({'used_pct': int(pct), 'status': None, 'resets_at': r, 'checked_at': now,
                                 'resets_taipei': datetime.datetime.fromtimestamp(r, TZ).strftime('%m/%d %H:%M') if r else None}, **extra)
        if any(('five_hour' if m.group(1) else 'seven_day') not in res for m in _MAIN_RE.finditer(str(text or ''))):
            return None
        return res if windows(res) else None
    except Exception:
        return None


def last_event(lines):
    """rate_limit_info of the last rate_limit_event in the stream output (one JSON per line)."""
    info = None
    for line in lines:
        if 'rate_limit_event' not in line:
            continue
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if isinstance(j, dict) and j.get('type') == 'rate_limit_event' and isinstance(j.get('rate_limit_info'), dict):
            info = j['rate_limit_info']
    return info


def windows(d):
    """The windows in a quota file, {key: window}, each with a checked_at (old files have only one for the whole file)."""
    if not isinstance(d, dict):
        return {}
    return {k: dict(v, checked_at=v.get('checked_at') or d.get('checked_at') or 0) for k, v in d.items()
            if k not in RESERVED and isinstance(v, dict) and 'used_pct' in v}


def merge(*docs):
    """Merge several quota files: each window from the file with the newest checked_at for it; top-level fields from the newest file."""
    docs = [d for d in docs if isinstance(d, dict)]
    if not docs:
        return None
    docs.sort(key=lambda d: d.get('checked_at') or 0)
    out = {k: v for k, v in docs[-1].items() if k in RESERVED}
    best = {}
    for d in docs:
        for k, w in windows(d).items():
            if k not in best or w['checked_at'] >= best[k]['checked_at']:
                best[k] = w
    out.update(best)
    out['checked_at'] = max([d.get('checked_at') or 0 for d in docs] + [w['checked_at'] for w in best.values()])
    out['checked_taipei'] = datetime.datetime.fromtimestamp(out['checked_at'], TZ).strftime('%Y-%m-%d %H:%M')
    return out


def _read(p):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write(path, reading):
    """Merge a reading into path (never replacing a newer window) and return the merged content.
    Writes a temporary file and renames it; if the folder does not allow new files (the status board), overwrites in place."""
    lk = None
    try:
        os.makedirs(os.path.dirname(LOCK), mode=0o700, exist_ok=True)
        lk = open(LOCK, 'a')
        fcntl.flock(lk, fcntl.LOCK_EX)
    except OSError:
        lk = None
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
        merged = merge(_read(path), reading)
        js = json.dumps(merged, ensure_ascii=False, indent=1) + '\n'
        tmp = f'{path}.{os.getpid()}.tmp'
        try:
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
                f.write(js)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            with open(path, 'w') as f:
                f.write(js)
        return merged
    finally:
        if lk:
            lk.close()


def record_stream(lines, path, model=None, now=None):
    """For dispatch: merge the rate_limit_event of a Claude job's stream output into the quota file. Returns the windows it had, or []."""
    rd = parse_info(last_event(lines), now, model, source='job')
    if not rd:
        return []
    write(path, rd)
    return sorted(windows(rd))


def is_fable(model):
    return 'fable' in str(model or '').lower()


def in_quiet(now=None):
    """Whether this moment is inside the quiet hours (trading_window rule, UTC+8)."""
    import scheduler      # in orchestration/, which is on sys.path (see top); the scheduler is the only source of the quiet hours
    return scheduler.in_quiet(datetime.datetime.fromtimestamp(now or time.time(), TZ).strftime('%H:%M'))


def fable_probe_due(usage, tiers_claude, now=None):
    """Whether to spend a Fable probe: Fable is in use and fable_week has no reading from the last 3 hours. Never in the quiet hours
    (trading_window rule). Returns (yes or no, reason)."""
    now = now or time.time()
    if in_quiet(now):
        return False, 'quiet window (trading_window rule)'
    fm = next((m for m in (tiers_claude or []) if is_fable(m)), None)
    if not fm:
        return False, 'Fable is not in the active roster'
    fw = windows(usage or {}).get('fable_week')
    reset = fw.get('resets_at') if fw else None
    if isinstance(reset, (int, float)) and reset <= now and fw['checked_at'] < reset:
        return True, fm        # the window rolled over after this reading: probe now, not after the 3-hour age limit
    if fw and now - fw['checked_at'] < FABLE_PROBE_MAX_AGE:
        return False, f'Fable reading is {int((now - fw["checked_at"]) // 60)} min old'
    return True, fm


def summary(res):
    names = {'five_hour': '5 小時', 'seven_day': '7 天', 'fable_week': 'Fable 週'}
    parts = []
    for k, w in windows(res).items():
        parts.append(f"{names.get(k, k)} 已用 {w['used_pct']}%" + (f"(歸零 {w['resets_taipei']})" if w.get('resets_taipei') else ''))
    order = list(names)
    parts.sort(key=lambda s: next((i for i, k in enumerate(order) if s.startswith(names[k])), 99))
    return ';'.join(parts) or '無資料'


def _text(path):
    try:
        with open(path, errors='replace') as f:
            return f.read()
    except OSError:
        return ''


def main(argv):
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    for cmd in ('parse', 'parse-usage'):
        p = sub.add_parser(cmd)
        p.add_argument('raw'); p.add_argument('--write', action='append', default=[]); p.add_argument('--json', action='store_true')
        p.add_argument('--gate'); p.add_argument('--model')
    a = ap.parse_args(argv)
    try:
        with open(a.raw) as f:
            res = parse_usage_text(f.read()) if a.cmd == 'parse-usage' else parse_info(last_event(f), model=a.model, source='probe')
    except OSError:
        res = None
    if not res and a.cmd == 'parse-usage':      # speak only when the reason is known; otherwise the script goes on to the probe
        for z in sorted({m.group(10) for m in _USAGE_RE.finditer(_text(a.raw)) if m.group(10) and not _zone(m.group(10))}):
            print(f'claude-usage: 認不得重置時間的時區 {z[:40]!r}(這台沒有這個時區的資料),不猜時間', file=sys.stderr)
    if not res:
        if a.cmd == 'parse':
            print('claude-usage: 讀不到用量(未登入、沒網路,或這個版本不回報)', file=sys.stderr)
        return 2
    for out in a.write:
        write(out, res)
    print(json.dumps(res, ensure_ascii=False, indent=1) if a.json else summary(res))
    if a.gate:
        f, s = res.get('five_hour'), res.get('seven_day')
        if (f and f['used_pct'] >= float(a.gate)) or (s and s['used_pct'] >= 95):
            return 3
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

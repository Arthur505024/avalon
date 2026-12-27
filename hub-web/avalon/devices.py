"""Devices that the owner has used."""
import re
import threading
import time

from avalon.config import DEVICES_FILE
from avalon.util import read_json, _write_json_atomic


# ── Devices that the owner has used ("Your devices" on the map of the home page) ── Only rough classes are stored: kind, operating system, browser,
# opened from the home screen or not, first / last time. No User-Agent, IP or anything else that identifies a device. uaDevice() in index.src.html
# has the same rules. Change both together: the page finds "This device" by the same key.
_dev_lock = threading.Lock()
_dev_seen = {}          # key → time of the last write (each key is written at most once a minute)


def parse_ua(ua, touch=False):
    """User-Agent → {kind, os, browser}. kind: phone / tablet / computer.
    touch: the page reports multi-touch. Safari on iPadOS says it is a Mac, and this is the only way to tell."""
    ua = ua or ''
    if re.search(r'iPhone|iPod', ua):
        os_, kind = 'iOS', 'phone'
    elif 'iPad' in ua:
        os_, kind = 'iPadOS', 'tablet'
    elif 'Android' in ua:
        os_, kind = 'Android', 'phone' if 'Mobile' in ua else 'tablet'
    elif 'CrOS' in ua:
        os_, kind = 'ChromeOS', 'computer'
    elif 'Macintosh' in ua or 'Mac OS X' in ua:
        os_, kind = ('iPadOS', 'tablet') if touch else ('macOS', 'computer')
    elif 'Windows' in ua:
        os_, kind = 'Windows', 'computer'
    elif 'Linux' in ua or 'X11' in ua:
        os_, kind = 'Linux', 'computer'
    else:
        os_, kind = 'Other', 'computer'
    if re.search(r'\bClaude\b', ua):
        br = 'Claude app'
    elif re.search(r'\bEdg(?:e|A|iOS)?/', ua):
        br = 'Edge'
    elif re.search(r'\b(?:Firefox|FxiOS)/', ua):
        br = 'Firefox'
    elif re.search(r'\b(?:OPR|OPiOS|SamsungBrowser|YaBrowser|Vivaldi|UCBrowser)/', ua):
        br = 'Other'
    elif re.search(r'\b(?:CriOS|Chrome|Chromium)/', ua):
        br = 'Chrome'
    elif 'Safari/' in ua and 'Version/' in ua:
        br = 'Safari'
    elif os_ in ('iOS', 'iPadOS') and 'AppleWebKit/' in ua:
        br = 'Safari'           # on iOS, a page opened from the home screen has no Safari/ in its User-Agent, but the engine is Safari
    else:
        br = 'Other'
    return {'kind': kind, 'os': os_, 'browser': br}


def device_key(d):
    return re.sub(r'[^a-z0-9]+', '-', f"{d['os']}-{d['kind']}-{d['browser']}".lower()).strip('-')


def _read_devices():
    d = read_json(DEVICES_FILE)
    return d if isinstance(d, dict) else {}


def note_device(ua, hint='', now=None):
    """Record the device of this request. hint is the X-Avalon-Client header from the page (touch=1;app=1); only these two flags are used."""
    now = int(now if now is not None else time.time())
    flags = set(re.findall(r'\b(touch|app)=1\b', hint or ''))
    d = parse_ua(ua, touch='touch' in flags)
    key = device_key(d)
    with _dev_lock:
        if now - _dev_seen.get(key, 0) < 60:
            return key
        _dev_seen[key] = now
        devs = _read_devices()
        old = devs.get(key) if isinstance(devs.get(key), dict) else {}
        devs[key] = dict(d, app='app' in flags, first_seen=int(old.get('first_seen') or now), last_seen=now)
        if len(devs) > 50:      # nobody has this many; keep only the latest, to be safe
            devs = dict(sorted(devs.items(), key=lambda kv: -int(kv[1].get('last_seen') or 0))[:50])
        try:
            _write_json_atomic(DEVICES_FILE, devs)
        except OSError:
            pass
    return key


def devices_public(now=None, limit=6, days=30):
    now = int(now if now is not None else time.time())
    rows = []
    for k, v in _read_devices().items():
        if not isinstance(v, dict) or now - int(v.get('last_seen') or 0) > days * 86400:
            continue
        rows.append({'key': k, 'kind': v.get('kind'), 'os': v.get('os'), 'browser': v.get('browser'), 'app': bool(v.get('app')),
                     'first_seen': int(v.get('first_seen') or 0), 'last_seen': int(v.get('last_seen') or 0)})
    rows.sort(key=lambda r: -r['last_seen'])
    return rows[:limit]

#!/usr/bin/env python3
"""Rule-sim quota (step 3/7): per-vendor 5h and weekly windows that drain and reset on schedule. Pure stdlib.

Units are percent of the window (capacity 100 by default). Each (vendor, window) holds cap, used, reset (absolute
ts) and period. Start values come from quota-history rows (agent, window, ts, used, resets_at: the latest row at or
before t0, else the earliest); `config` overrides: {vendor: {window: {cap, used, reset, period}}}. A window with no
data starts empty and resets one period after t0. Windows are the names quota-history records: '5h', 'week'.
"""
PERIODS = {'5h': 5 * 3600, 'week': 7 * 86400}


class Quota:
    def __init__(self, history=(), config=None, t0=0):
        self.t0, self.win, self.resets = t0, {}, []
        latest = {}
        for h in sorted((h for h in history if h.get('agent') and h.get('window') in PERIODS), key=lambda h: h.get('ts') or 0):
            k = (h['agent'], h['window'])
            if k not in latest or (h.get('ts') or 0) <= t0:
                latest[k] = h
        for (v, w), h in latest.items():
            self._set(v, w, {'used': h.get('used') or 0, 'reset': h.get('resets_at')})
        for v, ws in (config or {}).items():
            for w, c in ws.items():
                self._set(v, w, c)

    def _set(self, v, w, c):
        d = self.win.setdefault((v, w), {'cap': 100, 'used': 0, 'reset': None, 'period': PERIODS.get(w, PERIODS['5h'])})
        d.update({k: x for k, x in c.items() if x is not None})
        if d['reset'] is None:
            d['reset'] = self.t0 + d['period']
        elif d['reset'] <= self.t0:  # already past at the start: roll forward, usage since then is gone
            d['used'] = 0
            d['reset'] += -(-(self.t0 - d['reset'] + 1) // d['period']) * d['period']

    def next_reset(self):
        return min((d['reset'] for d in self.win.values()), default=None)

    def advance(self, now):
        """Apply every reset due at or before absolute `now`; returns the reset events (unused quota at each)."""
        out = []
        for (v, w), d in sorted(self.win.items()):
            while d['reset'] <= now:
                if d['cap'] > 0:                  # a blocked (cap 0) window has nothing to leave unused
                    out.append({'t': d['reset'] - self.t0, 'ev': 'quota_reset', 'vendor': v, 'window': w,
                                'unused': round(max(d['cap'] - d['used'], 0), 3)})
                d['used'], d['reset'] = 0, d['reset'] + d['period']
        out.sort(key=lambda e: e['t'])
        self.resets += out
        return out

    def left(self, vendor):
        """Percent left in the tightest window of the vendor; None when the vendor has no window."""
        ls = [d['cap'] - d['used'] for (v, _), d in self.win.items() if v == vendor]
        return min(ls) if ls else None

    def ok(self, vendor):
        left = self.left(vendor)
        return left is None or left > 0

    def dead(self, vendor):
        """True when a window of the vendor has cap 0 or less: no reset ever gives it quota."""
        return any(d['cap'] <= 0 for (v, _), d in self.win.items() if v == vendor)

    def drain(self, usage):
        """usage: {vendor: {window: pct}} (a card's quota_used_pct); unknown windows are ignored."""
        for v, ws in (usage or {}).items():
            for w, pct in (ws or {}).items():
                d = self.win.get((v, w))
                if d and isinstance(pct, (int, float)) and pct > 0:
                    d['used'] += pct

"""Steps read (collect a read-only proposal) and remote (collect the reports of a node).
Names of quest_runner are written R.<name>, because tests patch them there."""
import datetime, json

import quest_runner as R

def _step_read(st, task, cfg, quota_ok, now):
    if (rc := R.poll(st, R._build_limit(st, cfg) + R.GRACE_S, now)) is None:
        return None
    if rc != 0:
        return R.park(st, f'read-only proposal failed ({rc})', now)
    try:
        reply = json.loads(R._tail(st['log'], 1))
    except ValueError:
        reply = {}
    result = reply.get('reply') if isinstance(reply, dict) and reply.get('ok') else None
    if not isinstance(result, str) or not result.strip():
        return R.park(st, 'read-only proposal returned no result', now)
    st['step'] = 'done'
    R._close(st, 'done', 'done', result, now)
    return R._act(st, 'close', result)

def _epoch(v):
    """ISO time or epoch number -> epoch seconds; None when it is neither."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    try:
        return datetime.datetime.fromisoformat(str(v)).timestamp()
    except (TypeError, ValueError):
        return None

def _remote_stage(s, now):
    """One stage reported by a node, as a row of our own stages. Only known fields, cut to length: a report is data, never instructions."""
    row = {'step': str(s.get('step') or 'remote')[:40], 'round': None, 'actor': str(s.get('actor') or 'remote')[:80],
           'outcome': str(s.get('outcome') or 'ok')[:20], 'summary': str(s.get('summary') or '')[:600], 'log': None}
    row['ended'] = int(_epoch(s.get('ended')) or now)
    row['started'] = int(_epoch(s.get('started')) or row['ended'])
    row['seconds'] = max(0, row['ended'] - row['started'])
    return row

def _str_list(v, n=200):
    return [str(x)[:300] for x in v[:n]] if isinstance(v, list) else []

def _step_remote(st, task, cfg, quota_ok, now):
    """The work order is out: collect the reports for this card and sequence number. progress adds a stage and can extend the lease; done and
    parked end it. No report until the lease ends: park. The work is not sent again, and scope, test and merge do not run here."""
    others = {o['id']: o.get('seq') for q in R.active() if q != st['id'] and (o := R.load(q)) and o.get('step') == 'remote'}
    for r in R.environments.read_reports({st['id']: st.get('seq')}, keep=others):  # reports for other cards stay for them
        d = r['data']
        if r['kind'] == 'progress':
            rows = [_remote_stage(s, now) for s in d.get('stages') or [] if isinstance(s, dict)] if isinstance(d.get('stages'), list) else []
            st['stages'] = R.capped_stages((st.get('stages') or []) + rows)
            want, cap = _epoch(d.get('lease_until')), now + int(cfg.get('remote_lease_max_s') or cfg.get('remote_lease_s') or R._build_limit(st, cfg))
            if want and want > (_epoch(st.get('lease_until')) or 0):
                st['lease_until'] = datetime.datetime.fromtimestamp(min(want, cap)).astimezone().isoformat(timespec='seconds')
            R._note(st, 'remote-progress', f'{len(rows)} stage(s) until {st.get("lease_until")}', now)
            R.save(st)
        elif r['kind'] == 'done':
            lines = d.get('lines') if isinstance(d.get('lines'), (int, dict)) else None
            st.update(merge_sha=str(d.get('merge_sha') or '')[:64] or None, files=_str_list(d.get('files')), lines=lines,
                      remote_usage=d.get('usage') if isinstance(d.get('usage'), dict) else None)
            return R.done(st, now)
        else:
            st.update(remote_tail=[str(x)[:500] for x in (d.get('tail') if isinstance(d.get('tail'), list) else str(d.get('tail') or '').splitlines())][-40:],
                      files=_str_list(d.get('files')))
            return R.park(st, f'remote: {str(d.get("reason") or "no reason given")}'[:400], now)
    lease = _epoch(st.get('lease_until'))
    if lease is not None and now > lease:
        return R.park(st, 'remote: 節點沒回應', now)
    return None

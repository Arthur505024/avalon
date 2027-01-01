"""Rows the site writes to talk.jsonl for one finished job (server.py _talk_start)."""
import json


_USAGE_KINDS = ('input', 'output', 'thinking', 'cache_write', 'cache_read')


def _ledger_usage(j):
    """Usage by kind from dispatch (form of usage_kinds): only the five keys, integers >= 0. Missing or broken → None, never an error."""
    try:
        u = j.get('usage') if isinstance(j, dict) else None
        if not isinstance(u, dict):
            return None
        got = {k: int(u[k]) for k in _USAGE_KINDS
               if isinstance(u.get(k), (int, float)) and not isinstance(u.get(k), bool) and 0 <= u[k] < 1e15}
        return got or None
    except Exception:
        return None


def _clip_reply(reply, n=20000):
    """Cut a reply to n characters but keep a closing ```memory block (goal talks) whole, so its proposals survive."""
    i = reply.rfind('```memory\n')
    keep = reply[i:] if len(reply) > n and i >= 0 and len(reply) - i <= n // 2 else ''
    return reply[:n - len(keep)] + keep


def _append_row(path, row):
    """Add one row on a line of its own, also after a row that a full disk cut off. Plain ASCII: a cut never leaves half a character."""
    with open(path, 'ab+') as f:
        if f.seek(0, 2):
            f.seek(-1, 2)
            if f.read(1) != b'\n':
                f.write(b'\n')
        f.write(json.dumps(row).encode() + b'\n')


def _talk_done_row(tid, tokens, usage, ok, reply, elapsed, conv, clip=20000):
    return {'id': tid, 'tokens': tokens, **({'usage': usage} if usage else {}), 'status': 'done' if ok else 'failed',
            'reply': _clip_reply(reply, clip), 'seconds': elapsed, 'conv': conv}

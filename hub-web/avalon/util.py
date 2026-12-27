"""Shared helpers for files, time and processes."""
import datetime
import gzip
import json
import os
import re
import stat
import subprocess
import threading
import time
import traceback

from avalon.config import AUDIT, STATE_DIR, TZ

import conductor_ledgers


# Cache of /api/state: used by the site, cleared when a repair changes something
_state_cache = {'t': 0, 'v': None}


def audit(who, action, detail, ok, msg=''):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    row = {'ts': int(time.time()), 'who': who, 'action': action, 'detail': detail, 'ok': ok, 'msg': msg}
    with open(AUDIT, 'a') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
    os.chmod(AUDIT, 0o600)


class Bad(Exception):
    pass


def _text(v, name, maxlen, required=True):
    v = (v or '').strip() if isinstance(v, str) else ''
    if required and not v:
        raise Bad(f'{name} is required')
    if len(v) > maxlen:
        raise Bad(f'{name} is too long (max {maxlen})')
    if any(ord(c) < 32 and c not in '\n\t' for c in v):
        raise Bad(f'{name} has control characters')
    return v


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def parse_status_board(path):
    """status/<agent>.md: lines of key: value; `open` is followed by a list."""
    out = {'open': []}
    key = None
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return None
    for line in lines:
        m = re.match(r'^([a-z_]+):\s*(.*)$', line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if key == 'open':
                if val:
                    out['open'].append(val)
            else:
                out[key] = val
        elif line.strip().startswith('- ') and key in ('open', 'notes'):
            item = line.strip()[2:]
            if key == 'open':
                out['open'].append(item)
            else:
                out['notes'] = (out.get('notes', '') + '\n' + item).strip()
    out['mtime'] = int(os.path.getmtime(path))
    return out


def parse_time(s):
    try:
        return int(datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp())
    except Exception:
        return None


_ps_cache = {'t': 0.0, 'rows': []}


def _ps_rows():
    """Process list, cached for 5 seconds; each entry is (user, comm, args)."""
    now = time.time()
    if now - _ps_cache['t'] < 5:
        return _ps_cache['rows']
    try:
        ps = subprocess.run(['ps', '-eo', 'user:32,comm,args'], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    rows = [tuple(c) for line in ps.splitlines() if len(c := line.split(None, 2)) == 3]
    _ps_cache.update(t=now, rows=rows)
    return rows


def _write_json_atomic(path, obj, **kw):
    """Write JSON atomically (mode 0600), so that two writers or an interruption cannot leave a broken file."""
    os.makedirs(os.path.dirname(path) or '.', mode=0o700, exist_ok=True)
    tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, **kw)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _rotate_jsonl(path, max_bytes, keep_lines, keep_days=None):
    """When a jsonl file is over its limit, append the old lines, compressed, to archive/ and cut the file atomically to the newest ones."""
    try:
        with conductor_ledgers.locked_parent(path) as dir_fd:
            _rotate_regular_jsonl(dir_fd, os.path.basename(path), max_bytes, keep_lines, keep_days)
    except FileNotFoundError:
        pass
    except Exception:
        traceback.print_exc()


def _rotate_regular_jsonl(dir_fd, name, max_bytes, keep_lines, keep_days):
    def unchanged():
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return (stat.S_ISREG(st.st_mode) and st.st_ino == original.st_ino
                and st.st_size == original.st_size and st.st_mtime_ns == original.st_mtime_ns)

    tmp = None
    try:
        entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode) or entry.st_size <= max_bytes:
            return
        fd = conductor_ledgers.open_regular(dir_fd, name, os.O_RDONLY)
        with os.fdopen(fd, 'rb') as f:
            original = os.fstat(fd)
            raw = f.read()
        if len(raw) <= max_bytes or len(raw) != original.st_size:
            return
        lines = raw.splitlines(keepends=True)
        if len(lines) <= keep_lines:
            return
        if keep_days is None:
            cut = len(lines) - keep_lines
            old, keep = lines[:cut], lines[cut:]
        else:
            cutoff = time.time() - keep_days * 86400
            tail_start = len(lines) - keep_lines
            old, keep = [], []
            for i, l in enumerate(lines):
                if i >= tail_start:
                    keep.append(l)
                    continue
                try:
                    o = json.loads(l)
                    ts_ = o.get('ts') if isinstance(o, dict) else None
                except (ValueError, UnicodeDecodeError):
                    ts_ = None
                if isinstance(ts_, (int, float)) and ts_ >= cutoff:
                    keep.append(l)
                else:
                    old.append(l)
        if not old:
            return
        tmp_name = f'{name}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}.tmp'
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        tmp = tmp_name
        with os.fdopen(fd, 'wb') as f:
            f.writelines(keep)
            f.flush()
            os.fsync(f.fileno())
        if not unchanged():
            return
        arch_dir = f'{STATE_DIR}/archive'
        os.makedirs(arch_dir, mode=0o700, exist_ok=True)
        stem = name[:-6] if name.endswith('.jsonl') else name
        ym = datetime.datetime.now(TZ).strftime('%Y-%m')
        with conductor_ledgers.directory(arch_dir) as archive_fd:
            fd = conductor_ledgers.open_regular(archive_fd, f'{stem}-{ym}.jsonl.gz',
                                               os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            with os.fdopen(fd, 'ab') as archive:
                os.fchmod(fd, 0o600)
                with gzip.GzipFile(fileobj=archive, mode='ab') as gz:
                    gz.writelines(old)
                    if not old[-1].endswith(b'\n'):
                        gz.write(b'\n')
        if not unchanged():
            return
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp = None
    finally:
        if tmp:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass

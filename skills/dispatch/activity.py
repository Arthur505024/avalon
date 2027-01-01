"""Private dispatch metadata for the live console. Never copy prompts into it."""
import contextlib
import json
import os
from pathlib import Path
import re
import uuid
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "orchestration"))


def token(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}', value) else None


def process_start(pid):
    """Start time of a running pid; None when it has exited, including zombies (state Z/X) not yet reaped."""
    try:
        # /proc stat field 22. The command in parentheses may contain spaces.
        rest = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return None if rest[0] in ('Z', 'X') else rest[19]
    except (OSError, IndexError):
        return None


def process_parent(pid):
    return int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[1])


def process_args(pid):
    raw = Path(f'/proc/{pid}/cmdline').read_bytes()
    return os.fsdecode(raw).rstrip('\0').split('\0')


CONDUCTOR_SOURCES = {'avalon-day', 'avalon-night'}


def round_parent(core, pid):
    """Check the real nightly launcher for an arbitrary live dispatch PID."""
    core = Path(core)
    try:
        launcher = Path(f'/proc/{pid}')
        wrapper = process_parent(pid)
        shell = Path(f'/proc/{process_parent(wrapper)}')
        return (
            (launcher / 'exe').samefile('/usr/bin/python3')
            and Path(f'/proc/{wrapper}/exe').samefile('/usr/bin/timeout')
            and (shell / 'exe').samefile('/usr/bin/bash')
            and (shell / 'fd/255').samefile(core / 'orchestration/nightly.sh')
            and process_args(pid)[1:3] == [str(core / 'orchestration/nightly.py'), 'turns']
            and bool(re.search(r'^NoNewPrivs:\s*1$', (launcher / 'status').read_text(), re.M))
        )
    except (OSError, IndexError, ValueError):
        return False


def looks_secret(value):
    return bool(re.search(r'[A-Za-z0-9]{20}|[0-9]{6}|\b(?:token|password|secret|api[ -]?key)\b', value, re.I)
                or any(word.casefold().startswith(('sk-', 'ghp-', 'ghp_', 'xoxb-')) for word in value.split()))


def public_title(value, task):
    if not value or not re.fullmatch(r'[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9\u3400-\u9fff .()\-]{0,59}', value) or looks_secret(value):
        return None
    label = value.strip()
    normalized, body = (''.join(re.findall(r'[^\W_]+', text.casefold())) for text in (label, task))
    if normalized in body or body and body in normalized:
        return None
    return label


def task_title(task):
    """Publish one display line and check for secrets before truncating it."""
    try:
        from secretscan import PATTERNS
    except ImportError:
        return None
    lines = [line.strip() for line in (task or '').splitlines() if line.strip()]
    headings = [m[1] for line in lines if (m := re.match(r'^#{1,6}\s+(.+)', line))]
    line = headings[0] if headings else (lines[0] if lines else '')
    clean = re.sub(r'!?\[([^]]*)\]\([^)]*\)', r'\1', line)
    clean = re.sub(r'^(?:>\s*|[-+*]\s+|\d+[.)]\s+)+|\s+#+$', '', clean)
    clean = re.sub(r'(`+|\*+|~~|__)(.*?)\1', r'\2', clean)
    clean = re.sub(r'(?<!\w)_([^_]+)_(?!\w)', r'\1', clean)
    clean = ' '.join(clean.split())
    if any(re.search(pattern, value) for _, pattern in PATTERNS for value in (line, clean)):
        return None
    return clean[:80].rstrip() or None


def commit_title(title, limit=72):
    """A card's title as one line of a commit message, None when it may hold a secret or a private word. The checks of public_title and
    task_title on the whole title, before it is cut; ordinary punctuation is fine here, because the message stays in the project's repository."""
    line = ' '.join(''.join(c if c.isprintable() else ' ' for c in title).split()) if isinstance(title, str) else ''
    try:
        from secretscan import PATTERNS
        import config_store
        words = (config_store.read('engine-privacy.json', os.devnull, {}) or {}).get('words') or []
    except (ImportError, OSError, ValueError, AttributeError):
        return None
    if not line or looks_secret(line) or any(re.search(p, line) for _, p in PATTERNS) or \
            any(isinstance(w, str) and w and w.casefold() in line.casefold() for w in words):
        return None
    if len(line) <= limit:
        return line
    words = line[:limit - 3].rsplit(' ', 1)[0]            # end at a word, unless one long word (a test id, Chinese) would leave next to nothing
    return (words if len(words) >= limit // 2 else line[:limit - 3]).rstrip(' ,;:') + '...'


def metadata(a, frm, account, env=None):
    env = os.environ if env is None else env
    return {
        'id': uuid.uuid4().hex,
        'parent': token(getattr(a, 'parent', None)) or token(env.get('AVALON_JOB_ID')),
        'request': token(getattr(a, 'request', None)) or token(env.get('AVALON_REQUEST_ID')),
        'round': token(env.get('AVALON_ROUND_ID')),
        'what': 'job', 'agent': token(a.to), 'frm': token(frm), 'kind': token(a.kind),
        'mode': a.mode, 'role': 'conductor' if getattr(a, 'conductor', False) else 'worker',
        'title': (public_title(getattr(a, 'title', None), getattr(a, 'task', ''))
                  or task_title(getattr(a, 'task', ''))),
        'env': account, 'region': token(env.get('AVALON_REGION')) or account,
        'brokered': env.get('AVALON_BROKERED') == '1',
    }


@contextlib.contextmanager
def publish(directory, job):
    pid = os.getpid()
    folder = Path(directory)
    path = folder / f'{pid}.json'
    published = False
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = folder / f'{job["id"]}.tmp'
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:
                json.dump(dict(job, start=process_start(pid), pgid=os.getpgid(0)), handle, ensure_ascii=False)
            tmp.replace(path)
            published = True
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        yield
    finally:
        if published:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def read(directory, pid):
    start = process_start(pid)
    if start is None:
        return None
    try:
        job = json.loads((Path(directory) / f'{pid}.json').read_text())
        if isinstance(job, dict) and job.get('start') == start:
            job.pop('start')
            job.pop('pgid', None)
            return job
    except (OSError, ValueError):
        pass
    return None


def stale(directory, pid):
    """True when the pid has exited or its marker's start time no longer matches (pid reused)."""
    start = process_start(pid)
    if start is None:
        return True
    try:
        job = json.loads((Path(directory) / f'{pid}.json').read_text())
        return not isinstance(job, dict) or job.get('start') != start
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def sweep(directory, grace=120, now=None):
    """Remove markers whose process has been gone (or pid reused) for more than `grace` seconds. Each sweep that sees
    the process alive bumps the marker's mtime, so mtime is the last time it was known alive (at first the publish
    time): an exit is never counted from later than it happened. Returns the removed count."""
    import time
    now, n, d = now or time.time(), 0, Path(directory)
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for name in names:
        pid = name[:-5]
        if not (name.endswith('.json') and pid.isdigit()):
            continue
        try:
            if not stale(d, int(pid)):
                os.utime(d / name, (now, now))
            elif now - (d / name).stat().st_mtime > grace:
                (d / name).unlink()
                n += 1
        except OSError:
            pass
    return n

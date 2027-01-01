"""Paths and file operations for the ledgers shared with sandboxed conductors."""

from contextlib import contextmanager
import errno
import fcntl
import json
import os
import shutil
import stat
import sys


LEDGER_DIR = 'conductor-ledgers'
DISPATCH_FILE = 'dispatch.jsonl'
LEDGER_FILE = 'ledger.jsonl'
LEDGER_FILES = (DISPATCH_FILE, LEDGER_FILE)
DISPATCH_LOG = f'{LEDGER_DIR}/{DISPATCH_FILE}'
LEDGER = f'{LEDGER_DIR}/{LEDGER_FILE}'


@contextmanager
def directory(path, *, locked=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def open_regular(dir_fd, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        _check_regular(os.fstat(fd), name)
    except OSError:
        os.close(fd)
        raise
    return fd


def _check_regular(entry, name):
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_uid != os.geteuid():
        raise OSError(errno.EINVAL, 'expected a regular file owned by the effective user with one link', name)


def _entry(dir_fd, name):
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _finish_migration(state_fd, dir_fd, name, pending, offset):
    # The staged filename records the original destination size. Until the
    # staged ledger is removed, recovery rolls back any partial append.
    os.fsync(dir_fd)
    os.fsync(state_fd)
    source_fd = open_regular(dir_fd, pending, os.O_RDONLY)
    with os.fdopen(source_fd, 'rb') as source:
        target_fd = open_regular(dir_fd, name, os.O_RDWR | os.O_APPEND)
        with os.fdopen(target_fd, 'a+b') as target:
            if os.fstat(target_fd).st_size < offset:
                raise OSError(errno.EINVAL, 'ledger is shorter than its migration offset', name)
            while True:
                size = os.fstat(source_fd).st_size
                source.seek(0)
                target.truncate(offset)
                if size:
                    if offset and os.pread(target_fd, 1, offset - 1) != b'\n':
                        target.write(b'\n')
                    shutil.copyfileobj(source, target)
                    target.flush()
                    end = os.fstat(target_fd).st_size
                    if end and os.pread(target_fd, 1, end - 1) != b'\n':
                        target.write(b'\n')
                        target.flush()
                os.fsync(target_fd)
                if os.fstat(source_fd).st_size == size:
                    os.unlink(pending, dir_fd=dir_fd)
                    os.fsync(dir_fd)
                    break


def _migrate(state, dir_fd, name, *, defer_legacy_rename=False):
    with directory(state) as state_fd:
        prefix = f'.{name}.migrating-'
        staged = [entry for entry in os.listdir(dir_fd) if entry.startswith(prefix)]
        if staged:
            offset = staged[0].removeprefix(prefix)
            if len(staged) != 1 or not offset.isascii() or not offset.isdecimal():
                raise OSError(errno.EINVAL, 'invalid ledger migration filename', name)
            pending, = staged
            _finish_migration(state_fd, dir_fd, name, pending, int(offset))
        old = _entry(state_fd, name)
        if old is None:
            return
        _check_regular(old, name)
        current = _entry(dir_fd, name)
        pending = name
        if current is not None:
            _check_regular(current, name)
            pending = f'{prefix}{current.st_size}'
        # Detach this batch so a legacy writer reopening the old path creates
        # a separate batch. Its data stays on disk until the append is synced.
        try:
            os.rename(name, pending, src_dir_fd=state_fd, dst_dir_fd=dir_fd)
        except OSError as exc:
            # A conductor can write here but cannot remove entries from the
            # state directory. The next unrestricted prepare can merge them.
            if defer_legacy_rename and exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EXDEV):
                return
            raise
        if current is not None:
            _finish_migration(state_fd, dir_fd, name, pending, current.st_size)


@contextmanager
def locked_parent(path, *, create=False):
    """Hold the directory lock through migration and the caller's file operation."""
    parent, name = os.path.split(path)
    parent = parent or '.'
    state = os.path.dirname(parent) or '.'
    is_ledger = os.path.basename(parent) == LEDGER_DIR and name in LEDGER_FILES
    if create or (is_ledger and not os.path.isdir(parent) and os.path.lexists(os.path.join(state, name))):
        os.makedirs(parent, mode=0o700, exist_ok=True)
    with directory(parent, locked=True) as dir_fd:
        if is_ledger:
            _migrate(state, dir_fd, name, defer_legacy_rename=True)
        yield dir_fd


def read(path, *, binary=False):
    with locked_parent(path) as dir_fd:
        fd = open_regular(dir_fd, os.path.basename(path), os.O_RDONLY)
        # a row can be cut off inside a character: only that row is lost, not the whole ledger
        return os.fdopen(fd, 'rb') if binary else os.fdopen(fd, encoding='utf-8', errors='replace')


def prepare(state):
    """Create the writable root and migrate legacy ledgers before sandbox startup."""
    parent = os.path.join(state, LEDGER_DIR)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    with directory(parent, locked=True) as dir_fd:
        for name in LEDGER_FILES:
            _migrate(state, dir_fd, name)
            entry = _entry(dir_fd, name)
            if entry is not None:
                _check_regular(entry, name)


def append(path, row):
    data = json.dumps(row, ensure_ascii=False) + '\n'
    with locked_parent(path, create=True) as dir_fd:
        fd = open_regular(dir_fd, os.path.basename(path), os.O_RDWR | os.O_CREAT | os.O_APPEND)
        with os.fdopen(fd, 'a', encoding='utf-8') as stream:
            os.fchmod(fd, 0o600)
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b'\n':      # the last writer was cut off: do not join this row to its rest
                data = '\n' + data
            stream.write(data)


if __name__ == '__main__':
    prepare(sys.argv[1])
    print(os.path.join(sys.argv[1], LEDGER), flush=True)


def read_lines(state, name=DISPATCH_FILE, tail=None):
    """All lines of a ledger, for code that reads the file itself. New folder there: read(), which first brings over rows left in the old place.
    Else the old place, or the new one if the file is moved at that moment. OSError when nothing can be read: the caller decides."""
    new, old = os.path.join(state, LEDGER_DIR, name), os.path.join(state, name)
    for _ in range(2):
        if os.path.isdir(os.path.dirname(new)):
            with read(new) as f:
                lines = f.read().splitlines()
            return lines[-tail:] if tail else lines
        try:
            with open(old, encoding='utf-8', errors='replace') as f:
                lines = f.read().splitlines()
            return lines[-tail:] if tail else lines
        except FileNotFoundError:
            if not os.path.isdir(os.path.dirname(new)):
                raise
    raise OSError(errno.EAGAIN, 'ledger is moving', name)


def peek_lines(state, name=DISPATCH_FILE):
    """All lines of a ledger for a reader that must change nothing: unlike read_lines(), rows left in the old place, or in a move that was
    interrupted, are read where they are. OSError when there is no ledger at all."""
    parent = os.path.join(state, LEDGER_DIR)
    for _ in range(2):
        with directory(state) as state_fd:
            try:
                with directory(parent) as dir_fd:
                    fcntl.flock(dir_fd, fcntl.LOCK_SH)          # nobody moves rows while they are read
                    prefix = f'.{name}.migrating-'
                    staged = sorted(entry for entry in os.listdir(dir_fd) if entry.startswith(prefix))
                    size = int(staged[0].removeprefix(prefix)) if staged and staged[0].removeprefix(prefix).isdecimal() else None
                    parts = [_peek(dir_fd, name, size), *(_peek(dir_fd, entry) for entry in staged), _peek(state_fd, name)]
            except FileNotFoundError:                           # no new folder yet
                parts = [_peek(state_fd, name)]
        if any(part is not None for part in parts):
            return [line for part in parts for line in part or ()]
    raise FileNotFoundError(errno.ENOENT, 'no ledger', name)


def _peek(dir_fd, name, size=None):
    """The lines of one file, None when it is missing. size: only its first bytes; what an interrupted move added after them is still in the staged file."""
    try:
        fd = open_regular(dir_fd, name, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as f:
        return f.read(-1 if size is None else size).decode('utf-8', 'replace').splitlines()

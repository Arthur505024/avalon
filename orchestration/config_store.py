"""Reading and writing settings. Those of a machine are in the private git repository <PRIVATE>/settings/; the files of the engine are only
defaults. read: the copy there, if it exists and fits its schema (schema_check). A broken one (not JSON, or does not fit): the last committed
version that fits, else the default, with one warning a day. A save over a broken file keeps its text as <name>.invalid (an older one becomes
<name>.invalid.1 and so on); a command that a person waits for (avalon setup) saves with update, which refuses a broken file.
write: refuses content that does not fit the schema (SettingsError, .errors = [{path, message, hint}]) or looks like a secret (ValueError).
Otherwise it replaces the file in one step (mode 600) and commits only that file, "<who>: <why>". Same content: no write, no commit. All of it
under a file lock, because the site and the hourly tuning may write together. Without git the file is written, but not committed."""
import contextlib, ctypes, errno, fcntl, functools, json, logging, os, shutil, subprocess

import paths
import schema_check
import secretscan
from jsonio import rjson

IDENTITY = ('avalon', 'avalon@localhost')     # identity for the commits, so that they work without a global git config
_reading_only = False


@contextlib.contextmanager
def reading_only():
    """For a tool that must change nothing (the rule simulator): inside, settings are read as they are. No folder or repository is created,
    nothing is migrated or noted, and a write is refused (OSError)."""
    global _reading_only
    was, _reading_only = _reading_only, True
    try:
        yield
    finally:
        _reading_only = was


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}   # no GIT_DIR and the like from a hook around us
    return subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True, env=env, check=True)


def settings_dir():
    """<PRIVATE>/settings. The first use creates it (mode 700) and, with git, a repository with an identity."""
    root = paths.get('PRIVATE')
    d = os.path.join(root, 'settings')
    if _reading_only:
        return d
    os.makedirs(d, mode=0o700, exist_ok=True)
    if shutil.which('git') and not os.path.isdir(os.path.join(root, '.git')):
        _git(root, 'init', '-q')
        _git(root, 'config', 'user.name', IDENTITY[0])
        _git(root, 'config', 'user.email', IDENTITY[1])
        _git(root, 'config', 'commit.gpgsign', 'false')
    return d


class SettingsError(ValueError):
    """The content does not fit the schema; errors = [{path, message, hint}], one per field."""
    def __init__(self, name, errors):
        self.errors = errors
        super().__init__(f'refusing to write {name}: {schema_check.describe(errors)}')


def _check_name(name):
    if not name or os.sep in name or name.startswith('.'):
        raise ValueError(f'bad settings name: {name!r}')


def path(name):
    _check_name(name)
    return os.path.join(settings_dir(), name)


def read(name, default_path, default=None):
    """The copy in the settings repository; if it is broken, its last valid commit. Without either the default of the engine, else default."""
    p = path(name)
    v, errs = _load(name, p)
    if errs:
        v = _last_good(name, p)
        _reading_only or schema_check.warn_once(name, errs, using='the default' if v is None else 'the last saved version')
    return v if v is not None else rjson(default_path, default)


def check_file(name):
    """SettingsError when the file on disk is broken: ask before a save that must not replace what the owner typed."""
    if errs := _load(name, path(name))[1]:
        raise SettingsError(name, errs)


def _load(name, p):
    """(content, errors [{path, message, hint}]); no such file: (None, [])."""
    try:
        return _parse(name, p, _bytes(p))
    except OSError as e:
        return None, _error(p, f'cannot be read: {e}')


def _error(p, message):
    return [{'path': '(root)', 'message': message, 'hint': f'correct {paths.short(p)}'}]


def _bytes(p):
    """The file as it is on disk; None when there is none."""
    try:
        with open(p, 'rb') as f:
            return f.read()
    except FileNotFoundError:
        return None


def _parse(name, p, raw):
    if raw is None:
        return None, []
    try:
        v = json.loads(raw.decode('utf-8'))
    except ValueError as e:
        return None, _error(p, f'not valid JSON: {e}')
    return v, schema_check.check(name, v)


def _last_good(name, p):
    try:
        s = os.stat(p)
        text = _good_text(paths.get('PRIVATE'), name, s.st_mtime_ns, s.st_size)
    except (OSError, subprocess.CalledProcessError):          # no git, or no commit yet; not cached
        return None
    return json.loads(text) if text else None


@functools.lru_cache(maxsize=32)
def _good_text(root, name, _mtime, _size):
    """The newest committed version that is valid (the owner may have committed the broken one), or None. A tick reads the file often, so
    the answer is kept until the broken file changes."""
    rel = f'settings/{name}'
    for sha in _git(root, 'log', '-n', '50', '--format=%H', '--', rel).stdout.split():
        try:
            text = _git(root, 'show', f'{sha}:{rel}').stdout
            if not schema_check.check(name, json.loads(text)):
                return text
        except (ValueError, subprocess.CalledProcessError):   # not JSON, not UTF-8, or deleted in that commit
            continue
    return None


def _keep_broken(name, p, raw):
    """raw = what a save took away from p (under _lock). If it is broken, <name>.invalid gets that text. A text kept before is never lost: it
    moves on to the first free <name>.invalid.N, or changes places with raw if raw was kept before. OSError when it cannot be kept."""
    if not _parse(name, p, raw)[1]:
        return
    first = free = f'{p}.invalid'
    n = 0
    while (kept := _bytes(free)) is not None:
        if kept == raw:
            if n:
                _swap(first, free)
            return
        n += 1
        free = f'{first}.{n}'
    if n:
        os.rename(first, free)
    _restore(first, raw)


def _exchange(a, b):
    """Exchange two files in one step. FileNotFoundError when one is missing, another OSError when this system cannot do it."""
    libc = ctypes.CDLL(None, use_errno=True)
    a, b = os.fsencode(a), os.fsencode(b)
    if hasattr(libc, 'renameat2'):                            # Linux: AT_FDCWD, RENAME_EXCHANGE
        rc = libc.renameat2(-100, a, -100, b, 2)
    elif hasattr(libc, 'renamex_np'):                         # macOS: RENAME_SWAP
        rc = libc.renamex_np(a, b, 2)
    else:
        raise OSError(errno.ENOSYS, 'no exchange of files')
    if rc:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


def _swap(p, side):
    """Put side in the place of p. Afterwards side is exactly what stood at p at that moment, also when an editor (which knows no lock) saved
    a moment before; no side file = there was nothing at p."""
    was = f'{side}.was'
    while True:
        try:
            return _exchange(side, p)
        except OSError:                                       # nothing at p, or an old system or file system: two steps, none of which copies
            pass
        try:
            taken = True
            try:
                os.rename(p, was)                             # takes exactly what stands there
            except FileNotFoundError:
                taken = False
            try:
                os.link(side, p)                              # fails if an editor saved a new file since: start again with that one
            except FileExistsError:
                if taken:
                    os.remove(was)
                continue
            except OSError:                                   # no links either: only here a save in this moment can be lost
                os.replace(side, p)
        except BaseException:
            if os.path.exists(was) and not os.path.exists(p):
                os.rename(was, p)
            raise
        if taken:
            os.replace(was, side)
        elif os.path.exists(side):
            os.remove(side)
        return


def _swap_back(p, side, ours):
    """Undo a _swap. When an editor saved over our text in the meantime, that newer text stays."""
    if _bytes(p) != ours:
        return
    if os.path.exists(side):
        _swap(p, side)
    else:
        os.rename(p, side)
    if _bytes(side) != ours:                                  # saved just now
        _swap(p, side)


@contextlib.contextmanager
def _lock():
    if _reading_only:
        raise OSError(errno.EROFS, 'settings are only read here')
    root = paths.get('PRIVATE')
    gd = os.path.join(root, '.git')
    lk = os.path.join(gd if os.path.isdir(gd) else root, 'settings.lock')
    with open(os.open(lk, os.O_WRONLY | os.O_CREAT, 0o600)) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def write(name, obj, who, why):
    """Write and commit. True = written, False = same content. SettingsError or ValueError (looks like a secret): the file stays as it was."""
    text, p = _text(name, obj), path(name)
    with _lock():
        return _bytes(p) != text.encode() and _put({name: text}, f'{who}: {why}')


def update(name, default_path, change, who, why, keep=False):
    """Read, change and write as one step: change(content) returns the new content. Never replaces what the owner typed: SettingsError, and the
    file stays byte for byte, when it is broken or when an editor saves it before our copy is in place. keep=True: such a save is read
    again and changed too, and a broken file is saved over with the last saved version, its text kept as <name>.invalid."""
    p, tries = path(name), 5 if keep else 1
    with _lock():
        while True:
            old, tries = _bytes(p), tries - 1
            v, errs = _parse(name, p, old)
            if errs and not keep:
                raise SettingsError(name, errs)
            if errs:
                v = _last_good(name, p)
            text = _text(name, change(dict((rjson(default_path) if v is None else v) or {})))
            if old == text.encode():
                return False
            try:
                return _put({name: text}, f'{who}: {why}', {name: old})
            except Changed:
                if not tries:
                    raise


class Changed(SettingsError):
    """Somebody else saved the file while we were saving it."""


def _text(name, obj):
    """The text to write. SettingsError or ValueError when it must not be written."""
    if errs := schema_check.check(name, obj):
        raise SettingsError(name, errs)
    text = json.dumps(obj, ensure_ascii=False, indent=1) + '\n'
    if hits := secretscan.scan_text(name, text):
        raise ValueError(f'refusing to write {name}: looks like a secret ({", ".join(sorted({h[1] for h in hits}))})')
    return text


def _put(texts, message, expected=None):
    """Replace the files {name: text} and commit them together (under _lock). A broken text that is replaced is kept. expected {name: bytes}:
    Changed when something else was there. On any failure every file is put back as it was."""
    done = []                                                 # (path, side file, our bytes)

    def undo():
        for p, side, ours in reversed(done):
            _swap_back(p, side, ours)
    try:
        for name, text in texts.items():
            p, side, ours = path(name), f'{path(name)}.{os.getpid()}.tmp', text.encode()
            _restore(side, ours)
            done.append((p, side, ours))
            _swap(p, side)
            was = _bytes(side)
            if expected is not None and was != expected[name]:
                raise Changed(name, _parse(name, p, was)[1] or _error(p, 'changed by someone else during the save'))
            _keep_broken(name, p, was)
    except BaseException:
        undo()
        _drop(done)
        raise
    try:
        _commit(paths.get('PRIVATE'), [p for p, _, _ in done], message, undo=undo)
    finally:
        _drop(done)
    return True


def _drop(done):
    for _, side, _ in done:
        with contextlib.suppress(FileNotFoundError):
            os.remove(side)


def write_many(objs, who, why):
    """Write {name: obj} in one commit "<who>: <why>", such as a proposal with the engine layer. All are checked first; one bad = none written."""
    texts = {name: _text(name, obj) for name, obj in objs.items()}
    with _lock():
        _put(texts, f'{who}: {why}')


def _restore(p, old):
    if old is None:
        with contextlib.suppress(OSError):
            os.remove(p)
        return
    tmp = f'{p}.{os.getpid()}.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb') as f:
        f.write(old)
    os.replace(tmp, p)


def _commit(root, ps, message, undo=None):
    """Every commit gets -c user.name / user.email: a cloned or restored repository has no identity of its own.
    If the commit fails: unstage, call undo to put the files back, and raise. No file may stay written but not committed."""
    if shutil.which('git') and os.path.isdir(os.path.join(root, '.git')):
        rels = [os.path.relpath(p, root) for p in ps]
        try:
            _git(root, 'add', '--', *rels)
            if _git(root, 'status', '--porcelain', '--', *rels).stdout.strip():
                _git(root, '-c', f'user.name={IDENTITY[0]}', '-c', f'user.email={IDENTITY[1]}',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', message, '--', *rels)
        except (subprocess.CalledProcessError, OSError):
            with contextlib.suppress(Exception):
                _git(root, 'reset', '-q', '--', *rels)
            if undo:
                undo()
            raise


def migrate(name, old_path):
    """Bring a file from its old place into the settings repository, once, as a copy, with the commit "avalon: migrate <name> from state dir".
    Nothing happens when it is there already or there is no old file. True = moved now. ValueError when it looks like a secret."""
    return bool(migrate_all({name: old_path}, f'avalon: migrate {name} from state dir'))


def migrate_all(files, message):
    """{name: old file}: copy those that the repository does not have yet, in one commit. Returns their names."""
    if _reading_only:
        return []
    targets = {n: path(n) for n in files}
    root = paths.get('PRIVATE')
    moved = []
    with _lock():
        for name, old_path in files.items():
            p = targets[name]
            if os.path.exists(p):
                continue
            try:
                with open(old_path, 'rb') as f:
                    data = f.read()
            except OSError:
                continue
            if secretscan.scan_text(name, data.decode('utf-8', 'replace')):
                raise ValueError(f'refusing to migrate {name}: looks like a secret')
            tmp = f'{p}.{os.getpid()}.tmp'
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb') as f:
                f.write(data)
            os.replace(tmp, p)
            moved.append(name)
        if moved:
            _commit(root, [targets[n] for n in moved], message,
                    undo=lambda: [_restore(targets[n], None) for n in moved])
    return moved


ENGINE = os.path.dirname(os.path.realpath(__file__))
ENGINE_FILES = ('plans.json', 'projects.json', 'environments.json')
_migrated = set()


def read_engine(name, default_path):
    """Settings that come with the engine (ENGINE_FILES). The first read copies them all into the settings repository; then the copy wins, and new
    keys of the engine are filled in (fill_missing). Another default_path (tests) or an unusable repository (sandbox): read that file."""
    if os.path.realpath(default_path) != os.path.join(ENGINE, name):
        return rjson(default_path)
    try:
        root = paths.get('PRIVATE')
        if root not in _migrated and not _reading_only:
            migrate_all({n: os.path.join(ENGINE, n) for n in ENGINE_FILES}, 'avalon: migrate engine defaults into settings repo')
            _migrated.add(root)
        return fill_missing(name, read(name, default_path), rjson(default_path))
    except (OSError, subprocess.CalledProcessError):
        return rjson(default_path)


def _fill(copy, engine, prefix, filled):
    """Add the keys that engine has and copy lacks, also inside nested dicts. A value in copy is never changed, not even null or a list."""
    out = dict(copy)
    for k, v in engine.items():
        if k.startswith('_'):
            continue
        if k not in out:
            out[k] = v
            filled.append(prefix + k)
        elif isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _fill(out[k], v, f'{prefix}{k}.', filled)
    return out


def _note_filled(name, filled):
    """Note which filled keys were seen, under a lock, and return the new ones: of several readers at once, only one gets them."""
    if _reading_only:
        return []
    marker = os.path.join(paths.STATE, 'settings-filled-keys.json')
    try:
        os.makedirs(paths.STATE, exist_ok=True)
        with open(os.open(marker + '.lock', os.O_WRONLY | os.O_CREAT, 0o600)) as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            seen = s if isinstance(s := rjson(marker, {}), dict) else {}
            new = [k for k in filled if k not in (seen.get(name) or [])]
            if new:
                tmp = f'{marker}.{os.getpid()}.tmp'
                with open(tmp, 'w') as f:
                    json.dump(dict(seen, **{name: sorted(set(seen.get(name) or []) | set(new))}), f)
                os.replace(tmp, marker)
            return new
    except OSError:
        return list(filled)          # state folder not writable: rather log twice than never


def fill_missing(name, copy, engine):
    """The copy was made once, so it lacks keys that the engine got later. Fill them with the default when reading; the copy is not written and
    the owner's values stay. A missing key is always filled: a page or an old version may have dropped it, and that is no decision. To change
    something, write a value into the copy. Each filled key is logged once."""
    if not isinstance(copy, dict) or not isinstance(engine, dict):
        return copy
    filled = []
    out = _fill(copy, engine, '', filled)
    new = _note_filled(name, filled) if filled else []
    if new:
        logging.getLogger('avalon.settings').warning(
            '%s: settings copy lacks %s; using the engine default (save the file to keep it)', name, ', '.join(new))
    return out

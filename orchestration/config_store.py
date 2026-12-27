"""Reading and writing settings. Those of a machine are in the private git repository <PRIVATE>/settings/; the files of the engine are only
defaults. read: the copy there, if it exists and fits its schema (schema_check), else the default (one warning a day when it does not fit).
write: refuses content that does not fit the schema (SettingsError, .errors = [{path, message, hint}]) or looks like a secret (ValueError).
Otherwise it replaces the file in one step (mode 600) and commits only that file, "<who>: <why>". Same content: no write, no commit. All of it
under a file lock, because the site and the hourly tuning may write together. Without git the file is written, but not committed."""
import contextlib, fcntl, json, logging, os, pathlib, shutil, subprocess

import paths
import schema_check
import secretscan
from jsonio import rjson

IDENTITY = ('avalon', 'avalon@localhost')     # identity for the commits, so that they work without a global git config


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}   # no GIT_DIR and the like from a hook around us
    return subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True, env=env, check=True)


def settings_dir():
    """<PRIVATE>/settings. The first use creates it (mode 700) and, with git, a repository with an identity."""
    root = paths.get('PRIVATE')
    d = os.path.join(root, 'settings')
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
    """The copy in the settings repository (if readable and valid), else the default of the engine, else default."""
    v = rjson(path(name))
    errs = schema_check.check(name, v) if v is not None else []
    if errs:
        schema_check.warn_once(name, errs)
    return v if v is not None and not errs else rjson(default_path, default)


@contextlib.contextmanager
def _lock():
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
    errs = schema_check.check(name, obj)
    if errs:
        raise SettingsError(name, errs)
    text = json.dumps(obj, ensure_ascii=False, indent=1) + '\n'
    hits = secretscan.scan_text(name, text)
    if hits:
        raise ValueError(f'refusing to write {name}: looks like a secret ({", ".join(sorted({h[1] for h in hits}))})')
    p = path(name)
    root = paths.get('PRIVATE')
    with _lock():
        old = None
        try:
            with open(p, 'rb') as f:                     # the old file may be broken and not UTF-8: compare bytes
                old = f.read()
            if old == text.encode():
                return False
        except OSError:
            pass
        tmp = f'{p}.{os.getpid()}.tmp'
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        _commit(root, [p], f'{who}: {why}', undo=lambda: _restore(p, old))
    return True


def write_many(objs, who, why):
    """Write {name: obj} in one commit "<who>: <why>", such as a proposal with the engine layer. All are checked first; one bad = none written."""
    texts = {name: json.dumps(obj, ensure_ascii=False, indent=1) + '\n' for name, obj in objs.items()}
    for name, obj in objs.items():
        if errs := schema_check.check(name, obj):
            raise SettingsError(name, errs)
        if secretscan.scan_text(name, texts[name]):
            raise ValueError(f'refusing to write {name}: looks like a secret')
    ps = [path(n) for n in objs]
    with _lock():
        olds = {p: pathlib.Path(p).read_bytes() if os.path.exists(p) else None for p in ps}
        for p, text in zip(ps, texts.values()):
            with open(os.open(f'{p}.{os.getpid()}.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
                f.write(text)
            os.replace(f'{p}.{os.getpid()}.tmp', p)
        _commit(paths.get('PRIVATE'), ps, f'{who}: {why}', undo=lambda: [_restore(p, olds[p]) for p in ps])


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
        if root not in _migrated:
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

"""Small JSON helpers, standard library only. A broken file gives the default; writing is one step (temporary file, rename), mode 600, folders
700. Same behaviour as model_roster.wjson and estimate.wjson; used by the model catalogue and the price refresh."""
import json, os


def rjson(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def wjson(p, obj):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = f'{p}.{os.getpid()}.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def append(p, rows):
    """Add rows to a .jsonl file, one per line, mode 600; nothing for no rows."""
    if not rows:
        return
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n')

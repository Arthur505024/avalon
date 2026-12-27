"""One version of the engine per site process.

The site runs from the main checkout, which merges change while it runs. A module first imported after a merge would be the new file
beside old ones already in memory (12-07: the rules page and the owner's answer would have failed with KeyError 'PRIVATE'). So every
engine module the site's source imports anywhere is loaded before it serves. What was loaded is written down for the scheduler, which
restarts the site when main replaces one of the files (orchestration/site_restart.py); stale() says which ones for /api/state."""
import ast
import glob
import importlib
import os
import sys
import traceback

import site_restart

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
ENGINE = ('orchestration', 'skills/dispatch', 'skills/claude-usage')
_loaded = {}        # file -> [mtime, blob] at the start


def _named(node):
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        return [node.module, *(f'{node.module}.{a.name}' for a in node.names)]
    if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) \
            and (getattr(node.func, 'id', None) == '__import__' or getattr(node.func, 'attr', None) == 'import_module'):
        return [node.args[0].value]
    return []


def modules(root=ROOT):
    """Engine modules named in an import anywhere in the site's source, packages' parts last (steps.* need quest_runner first)."""
    names = set()
    for path in [f'{root}/hub-web/server.py', *glob.glob(f'{root}/hub-web/avalon/*.py')]:
        if not os.path.basename(path).startswith('test_'):
            with open(path, encoding='utf-8') as f:
                names.update(n for node in ast.walk(ast.parse(f.read())) for n in _named(node))
    return sorted((n for n in names if any(os.path.isfile(f'{root}/{d}/{n.replace(".", "/")}.py') for d in ENGINE)),
                  key=lambda n: (n.count('.'), n))


def run():
    sys.path += [p for p in (f'{ROOT}/{d}' for d in ENGINE) if p not in sys.path]
    for name in modules():
        try:
            importlib.import_module(name)
        except Exception:                       # the page that needs it reports the error; the site still starts
            traceback.print_exc()
    _loaded.clear()
    for module in list(sys.modules.values()):
        path = os.path.realpath(getattr(module, '__file__', None) or '')
        if path.startswith(ROOT + os.sep) and path.endswith('.py'):
            _loaded[path] = [os.path.getmtime(path), site_restart.blob(path)]
    if os.environ.get('AVALON_DEMO'):           # demo mode runs no command (docs/demo-mode.md) and is never restarted by the scheduler
        return
    try:
        site_restart.record(ROOT, {os.path.relpath(p, ROOT): b for p, (_, b) in _loaded.items()})
    except Exception:
        traceback.print_exc()


def stale():
    """Repo paths of loaded files whose content on disk is no longer the one in memory."""
    out = []
    for path, row in list(_loaded.items()):
        try:
            now = os.path.getmtime(path)
        except OSError:
            now = None
        if now != row[0]:
            if site_restart.blob(path) == row[1]:
                row[0] = now
            else:
                out.append(os.path.relpath(path, ROOT))
    return sorted(out)


def issues():
    old = stale()
    return [{'owner': 'system', 'level': 'info', 'text': f'The site still runs the previous version of {len(old)} engine file(s) until its '
             'next restart: ' + ', '.join(old[:5])}] if old else []

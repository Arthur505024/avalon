"""Tests stay isolated: (1) a scan: they may not read the live orchestration/*.json; (2) _util's audit hook guards the real state folder."""
import _util
import ast
import glob
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SELF = os.path.basename(__file__)
WRITE_MODES = set('wax')
# module constants that point to live settings: HERE counts only when a .json is added; SHIPPED is itself the live json
PATH_ATTRS = {'HERE': True, 'SHIPPED': False}

# (file, function) → (how many places at most, reason). Allowed only to look at the shape of the live file, or to confirm that it was not changed.
ALLOWED = {
    ('test_scheduler.py', 'test_shipped_config_shape'):
        (1, '唯一比對正式 scheduler.json 的結構(只看鍵與型別,不比數值),防凍結複本與正式檔走樣'),
    ('test_decide.py', 'test_shipped_policy_shape'):
        (1, '唯一比對正式 policy.json 的結構(鍵在不在、型別、試探率上限)'),
    ('test_engine_release.py', 'setUpClass'):
        (1, '用正式 engine-files.json 真的匯出一次,驗匯出版能被節點與例行檢查使用:這是在驗出貨檔本身'),
    ('test_model_matrix.py', 'test_shipped_roles_only_and_scheduler_default'):
        (2, '正式 model-matrix.json 只能用角色、且廠商要跟 model-catalogue.json 一致:這是在驗出貨檔本身'),
    ('test_model_matrix.py', 'test_layers_clear_and_reset'):
        (2, '改格子前後各讀一次正式 model-matrix.json 的位元組,確認寫入只落在暫存層、沒動到出貨檔'),
}


def _name(func):
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _strings(node):
    return ''.join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))


def _is_live(node):
    """Does this path expression point to a live orchestration/*.json?"""
    text = _strings(node)
    if 'orchestration/' in text and '.json' in text:
        return True
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id != 'self' and n.attr in PATH_ATTRS:
            if not PATH_ATTRS[n.attr] or '.json' in text:
                return True
    return False


def _write_mode(call):
    mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == 'mode'), None)
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and bool(WRITE_MODES & set(mode.value))


def _violation(call):
    name = _name(call.func)
    if name == 'open':
        return bool(call.args) and not _write_mode(call) and _is_live(call.args[0])
    if name in ('rjson', 'load_config'):
        return (not call.args and name == 'load_config') or (bool(call.args) and _is_live(call.args[0]))
    if name in ('read_text', 'read_bytes') and isinstance(call.func, ast.Attribute):
        return _is_live(call.func.value)
    return False


def scan(path):
    """Returns [(line, function, source)] for calls that read live settings; a string that only mentions a file name does not count."""
    with open(path, encoding='utf-8') as f:
        src = f.read()
    tree = ast.parse(src, path)
    lines = src.splitlines()
    hits = []

    def visit(node, func):
        for child in ast.iter_child_nodes(node):
            f = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.Call) and _violation(child):
                hits.append((child.lineno, f, lines[child.lineno - 1].strip()))
            visit(child, f)
    visit(tree, None)
    return hits


def violations(paths):
    """Violations left after the allowlist: [(file, line, source)]; when a function exceeds its number, all of its calls are listed."""
    out = []
    for path in paths:
        base = os.path.basename(path)
        by_func = {}
        for line, func, code in scan(path):
            by_func.setdefault(func, []).append((line, code))
        for func, found in by_func.items():
            limit = (ALLOWED.get((base, func)) or (0, ''))[0]
            if len(found) > limit:
                out += [(base, line, code) for line, code in found]
    return sorted(out)


class TestNoLiveConfigReads(unittest.TestCase):
    def test_tests_do_not_read_live_orchestration_json(self):
        paths = [p for p in sorted(glob.glob(f'{HERE}/*.py')) if os.path.basename(p) != SELF]
        bad = violations(paths)
        self.assertEqual(bad, [], '測試讀了正式的 orchestration/*.json,改用 _util.fixture_config():\n'
                         + '\n'.join(f'  {f}:{n}: {c}' for f, n, c in bad))

    def test_allow_list_entries_still_exist(self):
        has_engine_manifest = os.path.isfile(os.path.join(_util.CORE, 'orchestration', 'engine-files.json'))
        for (base, func), (limit, reason) in ALLOWED.items():
            path = os.path.join(HERE, base)
            # The public export omits both the engine manifest and its release tests.
            if base == 'test_engine_release.py' and not has_engine_manifest and not os.path.exists(path):
                continue
            found = [h for h in scan(path) if h[1] == func]
            self.assertTrue(found, f'白名單 {base}:{func} 已經沒有讀正式檔,請刪掉這項')
            self.assertLessEqual(len(found), limit)
            self.assertTrue(reason)

    def test_scanner_catches_and_skips(self):
        with tempfile.TemporaryDirectory() as d:
            fake = f'{d}/test_fake.py'
            with open(fake, 'w') as f:
                f.write('import json, decide, scheduler\nfrom pathlib import Path\nCORE = "x"\n'
                        "a = open(f'{CORE}/orchestration/policy.json')\n"                       # 4
                        "b = json.load(open(os.path.join(decide.HERE, 'policy.json')))\n"       # 5
                        "c = scheduler.load_config()\n"                                         # 6
                        "d = Path(f'{CORE}/orchestration/capabilities.json').read_text()\n"     # 7
                        "e = rjson(CORE + '/orchestration/scheduler.json')\n"                   # 8
                        "s = 'orchestration/policy.json'\n"                                     # only a string: does not count
                        "w = open(f'{d}/orchestration/policy.json', 'w')\n"                     # writes to a temporary folder: does not count
                        "g = open(_util.fixture_config('policy.json'))\n"                       # a frozen copy: does not count
                        "h = scheduler.load_config(_util.fixture_config())\n"                   # with an argument: does not count
                        "def test_shipped_policy_shape():\n"
                        "    live = open(f'{CORE}/orchestration/policy.json')\n")               # 14
            self.assertEqual([(n, c.split(' = ')[0]) for _, n, c in violations([fake])],
                             [(4, 'a'), (5, 'b'), (6, 'c'), (7, 'd'), (8, 'e'), (14, 'live')])
            # under the name of an allowed file, the same function passes
            allowed = f'{d}/test_decide.py'
            os.rename(fake, allowed)
            self.assertEqual([n for _, n, _ in violations([allowed])], [4, 5, 6, 7, 8])


class TestSkippedInTheExportedCopy(unittest.TestCase):
    @_util.skipUnless('orchestration/engine-files.json')
    def test_every_file_a_test_waits_for_is_here(self):
        """_util.skipUnless(<file>) is for files that the public repository leaves out. Here nothing may be skipped, also not after a file was moved."""
        found = []
        for path in sorted(glob.glob(os.path.join(HERE, 'test_*.py'))):
            with open(path, encoding='utf-8') as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'skipUnless' and _name(node.func.value) == '_util':
                    found += [(os.path.basename(path), ast.literal_eval(a)) for a in node.args]
        self.assertTrue(found)
        found.append(('hub-web/avalon/test_security.py', 'orchestration/fixperms.py'))      # has no _util: its own skip mark
        tracked = subprocess.run(['git', '-C', _util.CORE, 'ls-files'], capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual([x for x in found if not any(t == x[1] or t.startswith(x[1] + '/') for t in tracked)], [])


class TestRealStateGuard(unittest.TestCase):
    def test_real_state_path_is_blocked(self):
        target = os.path.join(_util.REAL_STATE, 'x')
        for touch, shown in ((lambda: open(target), target),          # opened only for reading: stopped first, so no file is created
                             (lambda: os.listdir(os.path.dirname(target)), os.path.dirname(target)),
                             (lambda: os.replace('/tmp/does-not-exist-avalon', target), target)):
            with self.assertRaises(RuntimeError) as cm:
                touch()
            self.assertIn(shown, str(cm.exception))

    def test_same_path_under_temp_home_works(self):
        home = os.path.expanduser('~')
        self.assertNotEqual(os.path.realpath(home), os.path.realpath(_util.REAL_HOME))
        d = os.path.join(home, _util.STATE_REL)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'x'), 'w') as f:
            f.write('ok')
        with open(os.path.join(d, 'x')) as f:
            self.assertEqual(f.read(), 'ok')
        os.remove(os.path.join(d, 'x'))


if __name__ == '__main__':
    unittest.main()

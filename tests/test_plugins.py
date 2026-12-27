"""Plugin declarations: only plugin.json is read, a broken one affects only itself, the Drive row in the schedules comes from the plugin."""
import _util  # noqa: F401  replaces HOME first
import json, os, re, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

import paths
import plugins
from avalon import schedules, selfheal

REAL = os.path.join(_util.CORE, 'plugins')
DRIVE = ('timer', 'avalon-drive.timer', 'hub', 'Drive sync', 'Hourly: pushes the context pack to the Google Drive avalon folder, collects replies, and opens the weekly model job on Mondays; silent until rclone is set up')
# child process: import the schedules and their state as the site does (systemd replaced by an empty answer) and print units and plugin errors
SITE = '''import json, subprocess, sys
sys.path.insert(0, sys.argv[1] + "/hub-web")
from avalon import schedules, selfheal
subprocess.run = lambda *a, **k: subprocess.CompletedProcess([], 0, "[]")
print(json.dumps([[r["unit"] for r in selfheal.schedules()], schedules.SCHEDULES, schedules.plugin_errors()]))'''

# the same, but systemctl --user list-timers reports the timers that are on (argv[2], separated by commas)
TIMERS = '''import json, subprocess, sys
sys.path.insert(0, sys.argv[1] + "/hub-web")
from avalon import schedules, selfheal
on = json.dumps([{"unit": u} for u in sys.argv[2].split(",")])
def run(args, *a, **k):
    out = on if "--user" in args and "list-timers" in args else "[]"
    return subprocess.CompletedProcess(args, 0, out)
subprocess.run = run
print(json.dumps([[r["unit"], bool(r.get("undocumented"))] for r in selfheal.schedules()]))'''

# A plugin is removed while the site runs: read, delete the folder argv[3], clear the 60-second cache and read again in one process.
LIVE = TIMERS.replace('print(json.dumps(', 'first = [r["unit"] for r in selfheal.schedules()]\n'
                      'import shutil; shutil.rmtree(sys.argv[3]); selfheal._sched.update(t=0, v=None)\n'
                      'print(json.dumps([first, ', 1).replace('selfheal.schedules()]))', 'selfheal.schedules()]]))')


class Plugins(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def put(self, folder, data):
        os.makedirs(os.path.join(self.tmp, folder), exist_ok=True)
        with open(os.path.join(self.tmp, folder, 'plugin.json'), 'w') as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def good(self, **kw):
        d = {'name': 'demo', 'version': '1', 'schedules': [['timer', 'demo.timer', 'hub', 'Demo', 'x']], 'signins': [
            {'id': 'g', 'label': 'G', 'command': 'g login', 'open_in': 'own-device', 'status_command': 'g status'}]}
        d.update(kw)
        return d

    def site(self, folder):
        r = subprocess.run([sys.executable, '-I', '-c', SITE, _util.CORE], capture_output=True, text=True, timeout=60,
                           env=_util.safe_env(self.tmp, AVALON_PLUGINS=folder))
        self.assertEqual(r.returncode, 0, r.stderr)
        units, rows, errors = json.loads(r.stdout)
        return units, [tuple(x) for x in rows], errors

    def test_site_list_identical_with_drive_from_plugin(self):
        self.assertNotIn(DRIVE[1], [r[1] for r in schedules.CORE_SCHEDULES])
        units = [r[1] for r in schedules.CORE_SCHEDULES]           # after its place_after, or after the last timer without that row
        i = 1 + (units.index('avalon-perms.timer') if 'avalon-perms.timer' in units else max(i for i, u in enumerate(units) if u.endswith('.timer')))
        self.assertEqual(schedules.SCHEDULES, schedules.CORE_SCHEDULES[:i] + [DRIVE] + schedules.CORE_SCHEDULES[i:])
        self.assertEqual(plugins.schedules(REAL), [DRIVE])
        self.assertEqual(schedules.plugin_errors(), [])
        units, rows, errors = self.site(REAL)
        self.assertEqual((rows, errors), (schedules.SCHEDULES, []))
        self.assertEqual(units, [r[1] for r in schedules.SCHEDULES])

    def test_without_drive_folder_one_row_less(self):
        shutil.copytree(REAL, os.path.join(self.tmp, 'p'))
        shutil.rmtree(os.path.join(self.tmp, 'p', 'drive'))
        units, rows, errors = self.site(os.path.join(self.tmp, 'p'))
        self.assertEqual((rows, errors), (schedules.CORE_SCHEDULES, []))
        self.assertEqual(len(rows), len(schedules.SCHEDULES) - 1)
        self.assertNotIn(DRIVE[1], units)
        self.assertEqual(self.site(os.path.join(self.tmp, 'missing'))[1], schedules.CORE_SCHEDULES)

    def test_removed_plugin_timer_not_undocumented(self):
        folder = os.path.join(self.tmp, 'p')
        shutil.copytree(REAL, folder)
        core = [r[1] for r in schedules.CORE_SCHEDULES]

        def rows(on):
            r = subprocess.run([sys.executable, '-I', '-c', TIMERS, _util.CORE, on], capture_output=True, text=True,
                               timeout=60, env=_util.safe_env(self.tmp, AVALON_PLUGINS=folder))
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)
        for _ in range(2):
            got = rows(DRIVE[1])                                   # with the plugin: 24 rows, Drive sync in its old place
            self.assertEqual([u for u, _ in got], [r[1] for r in schedules.SCHEDULES])
            self.assertEqual(len(got), len(core) + 1)
            self.assertFalse([u for u, und in got if und])
            shutil.rmtree(os.path.join(folder, 'drive'))           # the plugin is removed while its timer is still on
            got = rows(DRIVE[1])
            self.assertEqual([u for u, _ in got], core)
            self.assertNotIn(DRIVE[1], [u for u, _ in got])
            self.assertFalse([u for u, und in got if und])
            shutil.copytree(os.path.join(REAL, 'drive'), os.path.join(folder, 'drive'))
        extra = 'avalon-' + 'never-declared.timer'                 # units that no plugin ever declared are still added as not registered
        shutil.rmtree(os.path.join(folder, 'drive'))
        got = rows(DRIVE[1] + ',' + extra)
        self.assertEqual(got, [[u, False] for u in core] + [[extra, True]])

    def test_plugin_removed_before_upgrade_no_record(self):
        folder = os.path.join(self.tmp, 'p')                      # a new state folder that has never recorded a plugin unit
        shutil.copytree(REAL, folder)
        shutil.rmtree(os.path.join(folder, 'drive'))
        r = subprocess.run([sys.executable, '-I', '-c', TIMERS, _util.CORE, DRIVE[1]], capture_output=True, text=True,
                           timeout=60, env=_util.safe_env(self.tmp, AVALON_PLUGINS=folder))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [[r[1], False] for r in schedules.CORE_SCHEDULES])

    def test_plugin_removed_while_site_running(self):
        folder = os.path.join(self.tmp, 'p')
        shutil.copytree(REAL, folder)
        r = subprocess.run([sys.executable, '-I', '-c', LIVE, _util.CORE, DRIVE[1], os.path.join(folder, 'drive')],
                           capture_output=True, text=True, timeout=60, env=_util.safe_env(self.tmp, AVALON_PLUGINS=folder))
        self.assertEqual(r.returncode, 0, r.stderr)
        first, after = json.loads(r.stdout)
        self.assertEqual(first, [r[1] for r in schedules.SCHEDULES])          # with the plugin: 24 rows
        self.assertEqual(after, [[r[1], False] for r in schedules.CORE_SCHEDULES])

    def test_unit_record_concurrent_writes(self):
        # another write comes between this temporary file and its replace: each has its own temporary file, so both writes stay complete
        state, real = os.path.join(self.tmp, 'state'), os.replace
        def replace(src, dst):
            if not getattr(replace, 'done', False):
                replace.done = True
                plugins._write_merged({'other.timer'})
            real(src, dst)
        with mock.patch.object(paths, 'STATE', state), mock.patch.object(plugins.os, 'replace', replace):
            plugins._remember({'mine.timer'})
            with open(os.path.join(state, 'plugin-units.json')) as f:
                self.assertIn('mine.timer', json.load(f))
            self.assertEqual(os.listdir(state), ['plugin-units.json'])
            # several threads of one process record at the same time: everything is kept
            import threading
            ts = [threading.Thread(target=plugins._remember, args=({f't{i}.timer'},)) for i in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertLessEqual({f't{i}.timer' for i in range(8)} | {'mine.timer'}, plugins._file_units())
            self.assertEqual(os.listdir(state), ['plugin-units.json'])

    def test_broken_plugin_isolated(self):
        self.put('a-ok', self.good())
        self.put('b-json', '{not json')
        self.put('c-list', '[]')
        self.put('d-noname', self.good(name=''))
        self.put('e-row', self.good(name='e', schedules=[['timer', 'e.timer', 'hub', 'E']]))
        self.put('f-kind', self.good(name='f', schedules=[['socket', 'f.socket', 'hub', 'F', 'x']]))
        loaded = {p['dir']: p for p in plugins.load(self.tmp)}
        self.assertIsNone(loaded['a-ok']['error'])
        for d in ('b-json', 'c-list', 'd-noname', 'e-row', 'f-kind'):
            self.assertTrue(loaded[d]['error'], d)
        self.assertEqual(plugins.schedules(self.tmp), [('timer', 'demo.timer', 'hub', 'Demo', 'x')])
        self.assertEqual(len(plugins.plugin_errors(self.tmp)), 5)
        units, rows, errors = self.site(self.tmp)
        self.assertEqual(len(errors), 5)
        self.assertEqual(rows, plugins.merge(schedules.CORE_SCHEDULES, self.tmp))
        self.assertIn('demo.timer', units)

    def test_signin_validation(self):
        s = self.good()['signins'][0]
        bad = {'missing': {k: v for k, v in s.items() if k != 'status_command'},
               'open_in': {**s, 'open_in': 'popup'}, 'not-object': 'x'}
        for i, (case, signin) in enumerate(bad.items()):
            self.put(case, self.good(name=case, schedules=[['timer', f'{i}.timer', 'hub', 'N', 'x']], signins=[signin]))
        self.put('ok', self.good())
        errs = {e['plugin']: e['error'] for e in plugins.plugin_errors(self.tmp)}
        self.assertEqual(set(errs), set(bad))
        self.assertIn('status_command', errs['missing'])
        self.assertEqual([p['signins'] for p in plugins.load(self.tmp) if p['dir'] == 'ok'], [[s]])

    def test_never_imports_plugin_code(self):
        self.put('evil', self.good(name='evil'))
        for f in ('__init__.py', 'plugin.py', 'evil.py'):
            with open(os.path.join(self.tmp, 'evil', f), 'w') as fh:
                fh.write('raise SystemExit("imported")\n')
        before = set(sys.modules)
        self.assertEqual(len(plugins.schedules(self.tmp)), 1)
        new = set(sys.modules) - before
        self.assertFalse([m for m in new if 'evil' in m or 'plugin' in m.replace('plugins', '')], new)
        for m in sys.modules.values():
            self.assertFalse(str(getattr(m, '__file__', '') or '').startswith(self.tmp), m)

    def test_default_folder_is_this_checkout(self):
        self.assertEqual(paths.PLUGINS, REAL)
        with mock.patch.dict(os.environ, {'AVALON_PLUGINS': self.tmp}):
            self.assertEqual(paths.PLUGINS, self.tmp)


class HostList(unittest.TestCase):
    """orchestration/schedules_host.json (private) replaces the public rows for the site, self-healing and the reboot check."""
    ROWS = [['timer', 'own.timer', 'root', 'Own timer', 'x'], ['service', 'own.service', 'hub', 'Own service', 'y']]

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.file = os.path.join(self.tmp, 'schedules_host.json')
        self.enterContext(mock.patch.object(plugins, 'HOST_ROWS', self.file))
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PLUGINS': os.path.join(self.tmp, 'no-plugins')}))

    def put(self, data):
        with open(self.file, 'wb') as f:
            f.write(data if isinstance(data, bytes) else json.dumps(data).encode())

    def readers(self):
        """What the site, self-healing and (where that private file exists) the reboot check read."""
        import heal
        out = {'site': schedules.current()}
        with mock.patch.object(heal, 'CORE', _util.CORE):
            out['heal'] = heal.hub_services()
        if os.path.exists(os.path.join(_util.CORE, 'orchestration', 'reboot.py')):
            import reboot
            with mock.patch.object(reboot, 'SCHEDULES_PY', schedules.__file__):
                out['reboot'] = reboot.schedules()
        return out

    def expect(self, rows):
        got = self.readers()
        self.assertEqual(got['site'], [tuple(r) for r in rows])
        self.assertEqual(got['heal'], [(r[1], r[3]) for r in rows if r[0] == 'service' and r[2] == 'hub'])
        self.assertEqual(got.get('reboot', [list(r[:4]) for r in rows]), [list(r[:4]) for r in rows])

    def test_host_list_replaces_the_public_rows_for_every_reader(self):
        self.put({'_note': 'x', 'schedules': self.ROWS, 'another key': 1})
        self.expect(self.ROWS)
        self.put({'schedules': []})
        self.expect([])

    def test_missing_or_unreadable_host_list_gives_the_public_rows(self):
        public = schedules.PUBLIC_SCHEDULES
        self.expect(public)                                        # no file
        for bad in (b'{not json', b'\xff\xfe', b'[]', b'null', b'{}', {'schedules': 'x'}, {'schedules': [self.ROWS[0], self.ROWS[1][:4]]},
                    {'schedules': [['socket', *self.ROWS[0][1:]]]}, b'[' * 200_000):
            with self.subTest(bad=str(bad)[:60]):
                self.put(bad)
                self.expect(public)
        os.remove(self.file)
        os.mkdir(self.file)                                        # cannot be opened
        self.expect(public)

    def test_public_rows_are_the_units_install_sh_creates(self):
        with open(os.path.join(_util.CORE, 'install.sh'), encoding='utf-8') as f:
            sh = f.read()
        made = set(re.findall(r'put "\$U/([\w-]+\.(?:timer|service))"', sh))
        jobs = {u for u in made if u.endswith('.timer') or u.replace('.service', '.timer') not in made}   # a timer's row covers its service
        self.assertEqual(sorted(r[1] for r in schedules.PUBLIC_SCHEDULES), sorted(jobs))
        self.assertEqual(sorted(' '.join(re.findall(r'systemctl --user enable --now (.+)', sh)).split()), sorted(jobs))
        self.assertTrue(all(r[1].endswith('.' + r[0]) and r[2] == 'hub' for r in schedules.PUBLIC_SCHEDULES))

    def test_host_list_of_this_checkout_is_valid(self):
        path = os.path.join(_util.CORE, 'orchestration', 'schedules_host.json')
        if not os.path.exists(path):
            self.skipTest('this checkout has no list of its own (orchestration/schedules_host.json)')
        with open(path, encoding='utf-8') as f:                    # a broken file would silently show the public list here
            rows = json.load(f)['schedules']
        self.assertIsNone(plugins._check_rows(rows))
        self.assertEqual(schedules.CORE_SCHEDULES, [tuple(r) for r in rows])


class NeverInstalled(unittest.TestCase):
    def site_rows(self, load_state):
        def run(args, **kw):
            out = '[]' if 'list-timers' in args else '\n\n'.join(
                f'Id={u}\nLoadState={load_state if u == DRIVE[1] else "loaded"}\nActiveState=inactive\nResult=success' for u in args if '.' in u)
            return subprocess.CompletedProcess(args, 0, out)
        with mock.patch.dict(selfheal._sched, t=0, v=None), mock.patch.object(selfheal.subprocess, 'run', run):
            return [r['unit'] for r in selfheal.schedules()]

    def test_plugin_job_that_systemd_does_not_know_is_not_listed(self):
        every = [r[1] for r in schedules.SCHEDULES]
        self.assertEqual(self.site_rows('loaded'), every)          # switched off, but installed: stays, with its warning
        self.assertEqual(self.site_rows('not-found'), [u for u in every if u != DRIVE[1]])

    def test_the_site_does_not_restart_its_own_service(self):
        code = ('import sys; sys.path[:0] = [sys.argv[1] + "/hub-web", sys.argv[1] + "/orchestration"]; import plugins; '
                'plugins.HOST_ROWS = "/nonexistent"; from avalon import selfheal; print([u for u, _ in selfheal.HEAL_UNITS])')
        with tempfile.TemporaryDirectory() as home:
            r = subprocess.run([sys.executable, '-I', '-c', code, _util.CORE], capture_output=True, text=True, timeout=60, env=_util.safe_env(home))
        self.assertEqual((r.returncode, r.stdout), (0, '[]\n'), r.stderr)


if __name__ == '__main__':
    unittest.main()

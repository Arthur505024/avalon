"""A wrong value in scheduler.json, or a file that is not JSON, does not stop the scheduler; avalon doctor sees when it has stopped.
Real scheduler.tick on a made-up card, with a settings file committed in a git folder of its own; no model, no network."""
import _util  # noqa: F401  replaces HOME first
import contextlib, copy, datetime, io, json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

import decide, model_catalogue, model_matrix, paths, quest_runner as qr, scheduler, scheduler_config, site_restart, wt_git
import test_single_vendor_e2e as e2e

NOW = 1_800_000_000
BASE = _util.fixture_config(load=True)
UNTIL = datetime.datetime.fromtimestamp(NOW, datetime.UTC) + datetime.timedelta(days=1)
GOOD = dict(BASE, timeouts_min={'simple': 15, 'dev': 30, 'heavy': 45, 'heavy_plan': 30, 'long': 60},
            load_per_cpu_max=1.0, flap_max=3, cpu_starve_min=30, review={'merge_on': ['ACCEPT'], 'owner_default_h': 2},
            gate=dict(BASE['gate'], fixed_floor_week={'claude': {'pct': 25, 'until': UNTIL.isoformat()}}),
            review_cooldown={'window_min': 60, 'cooldown_min': 60, 'silent_min': {'grok': {'full': 13}, 'gemini': {'full': 13}}})


def number_keys(cfg, at=()):
    for k, v in cfg.items():
        if isinstance(v, dict):
            yield from number_keys(v, (*at, k))
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            yield (*at, k)


def changed(path, value):
    cfg = at = copy.deepcopy(GOOD)
    for k in path[:-1]:
        at = at[k]
    at[path[-1]] = value
    return cfg


class Case(unittest.TestCase):
    def setUp(self):
        self.d = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = os.path.join(self.d, 'scheduler.json')
        self.state = os.path.join(self.d, 'state')
        self.enterContext(mock.patch.dict(os.environ, AVALON_STATE=self.state))
        # Each tick prepends paths. Keep those entries out of later tests' subprocess environments.
        self.enterContext(mock.patch.object(sys, 'path', sys.path.copy()))
        self.enterContext(mock.patch.object(scheduler, 'HERE', self.d))
        self.fresh()

    def fresh(self):
        shutil.rmtree(self.state, ignore_errors=True)
        os.makedirs(self.state)

    def write(self, cfg):
        with open(self.settings, 'w') as f:
            f.write(cfg if isinstance(cfg, str) else json.dumps(cfg))

    def commit(self, cfg=GOOD):
        self.write(cfg)
        for args in (['init', '-q'], ['add', self.settings], ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-qm', 'x']):
            subprocess.run(['git', '-C', self.d, *args], check=True, capture_output=True)

    def warnings(self):
        with contextlib.suppress(FileNotFoundError), open(os.path.join(paths.STATE, 'scheduler-actions.jsonl')) as f:
            return [r['reason'] for r in map(json.loads, f) if r['action'] == 'config-warning']
        return []


class Tick(Case):
    fake_cli, fake_run = e2e.SingleVendor.fake_cli, e2e.SingleVendor.fake_run

    def setUp(self):
        super().setUp()
        self.launches, self.backlog = [], os.path.join(self.d, 'tasks.json')
        for target, name, kw in (
                (qr, 'Popen', {'side_effect': self.fake_cli}), (qr, 'run', {'side_effect': self.fake_run}), (qr, '_alive', {'return_value': False}),
                (qr, 'BACKLOG', {'new': self.backlog}), (scheduler, 'BACKLOG', {'new': self.backlog}),
                (scheduler, 'quota', {'side_effect': lambda *a: ({'claude': True}, False, NOW - 30)}), (scheduler, 'quota_gate', {'return_value': None}),
                (scheduler, 'unmerged_count', {'return_value': 0}), (scheduler, 'git_files', {'return_value': []}), (scheduler, 'psi', {'return_value': 0.0}),
                (scheduler, 'dispatch_running', {'return_value': []}), (model_matrix, 'ready_defaults', {'side_effect': lambda cfg: cfg}),
                (model_catalogue, 'resolve', {'return_value': {'vendors': {'claude': {'roles': dict(e2e.ROLES)}}, 'note': None}})):
            self.enterContext(mock.patch.object(target, name, **kw))

    def tick(self, cfg):
        """One round by the command line with a new card; the card must start and the board must be written."""
        self.fresh()
        self.write(cfg)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [e2e.TASK]}, f)
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch('time.time', return_value=NOW):
            self.assertEqual(scheduler.main(['tick']), 0)
        self.assertIn('"action": "start"', out.getvalue(), err.getvalue())
        self.assertNotIn('failed', err.getvalue())
        self.assertTrue(os.path.exists(os.path.join(paths.STATE, 'quest-board.json')))

    def test_every_number_as_text_and_as_null(self):
        self.commit()
        keys = list(number_keys(GOOD))
        self.assertGreater(len(keys), 30)
        for path in keys:
            for value in ('3', None):
                with self.subTest(key='.'.join(path), value=value):
                    self.tick(changed(path, value))
                    (why,) = self.warnings()
                    self.assertIn(f'scheduler.json: {".".join(path)} must be a number', why)
                    self.assertEqual(scheduler.load_config(self.settings), GOOD)

    def test_broken_json_uses_the_committed_file_and_logs_once(self):
        self.commit()
        self.tick('{"wip": 3,, "psi_cpu_max": 20}')
        self.assertEqual(scheduler.load_config(self.settings, check=True), GOOD)
        (why,) = self.warnings()
        self.assertIn('cannot be read', why)
        self.write(GOOD)
        scheduler.load_config(self.settings, check=True)
        self.assertEqual(scheduler.LAST_CONFIG_PROBLEMS, [])

    def test_without_git_the_defaults_in_the_code_count(self):
        for cfg in ('{"wip": 3,,', '[]', changed(('wip',), '3'), dict(GOOD, gate=None, timeouts_min=None, ladder=[], cpu_slots='many')):
            with self.subTest(cfg=str(cfg)[:20]):
                self.tick(dict(cfg, live_grades=['simple']) if isinstance(cfg, dict) else cfg)
                self.assertIn('built-in default', self.warnings()[0])


class Read(Case):
    def test_every_number_of_the_shipped_file_is_in_the_tick_test(self):
        with open(os.path.join(_util.CORE, 'orchestration', 'scheduler.json'), encoding='utf-8') as f:
            self.assertEqual(set(number_keys(json.load(f))) - set(number_keys(GOOD)), set())

    def test_in_a_work_copy_the_committed_file_is_found_from_a_folder_below(self):
        repo, copies = os.path.join(self.d, 'repo'), os.path.join(self.d, 'copies')
        os.makedirs(os.path.join(repo, 'orchestration'))
        self.settings = os.path.join(repo, 'orchestration', 'scheduler.json')
        with mock.patch.object(self, 'd', repo):
            self.commit()
        wt = os.path.join(copies, 'wt-1')
        subprocess.run(['git', '-C', repo, 'worktree', 'add', '-q', '--detach', wt], check=True, capture_output=True)
        self.settings = os.path.join(wt, 'orchestration', 'scheduler.json')
        with mock.patch.object(paths, 'WORKTREES', copies), mock.patch.object(wt_git, '_repos', return_value=[repo]):
            for cfg in ('{"wip": 3,,', changed(('wip_live',), '3'), changed(('wip_live',), None)):
                with self.subTest(cfg=str(cfg)[:20]):
                    self.write(cfg)
                    cfg, bad = scheduler_config.read(self.settings)
                    self.assertEqual((cfg, len(bad)), (GOOD, 1))

    def test_a_wrong_fixed_share_of_the_week_is_named_and_the_committed_one_counts(self):
        self.commit()
        for key, value in (('pct', '25'), ('pct', None), ('until', None), ('until', 'soon'), ('until', UNTIL.replace(tzinfo=None).isoformat())):
            with self.subTest(key=key, value=value):
                self.write(changed(('gate', 'fixed_floor_week', 'claude', key), value))
                cfg, (why,) = scheduler_config.read(self.settings)
                self.assertIn(f'gate.fixed_floor_week.claude.{key} must be', why)
                self.assertEqual(decide.fixed_floor('claude', NOW, cfg)['pct'], 25)

    def test_a_wrong_committed_value_is_not_used(self):
        self.commit(changed(('wip',), 'x'))
        cfg, bad = scheduler_config.read(self.settings)
        self.assertNotIn('wip', cfg)
        self.assertEqual(len(bad), 1)

    def test_good_values_and_unknown_keys_stay_without_git(self):
        cfg = dict(GOOD, cpu_slots=2, mine=None)
        self.write(cfg)
        with mock.patch.object(scheduler_config.subprocess, 'run', side_effect=AssertionError('git asked')):
            self.assertEqual(scheduler_config.read(self.settings), (cfg, []))


class Doctor(Case):
    def setUp(self):
        super().setUp()
        self.write(GOOD)
        self.enterContext(mock.patch.object(scheduler_config, 'HERE', self.d))
        self.enterContext(mock.patch.dict(os.environ, HOME=os.path.join(self.d, 'home')))

    def board(self, age):
        with open(os.path.join(paths.STATE, 'quest-board.json'), 'w') as f:
            json.dump({'updated_at': NOW - age}, f)

    def status(self):
        return scheduler_config.status(8791, NOW)

    def file_at_age(self, path, age, content=''):
        path = os.path.expanduser(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(content)
        os.utime(path, (NOW - age, NOW - age))

    def test_age_of_the_last_round(self):
        self.board(40)
        self.assertEqual(self.status()[:2], ('ok', 'the last round was 40 seconds ago'))
        self.board(301)
        level, detail, step = self.status()
        self.assertEqual((level, detail), ('fail', 'the last round was 5 minutes ago'))
        self.assertIn('HUB_WEB_PORT=8791', step)

    def test_manual_round_command_works_from_a_quoted_install_path(self):
        here = os.path.join(self.d, "R&D it's \"q\"", 'core', 'orchestration')
        os.makedirs(here)
        with open(os.path.join(here, 'scheduler.py'), 'w') as f:
            f.write('import os, sys\nprint(os.environ["HUB_WEB_PORT"], *sys.argv[1:])\n')
        self.board(301)
        with mock.patch.object(scheduler_config, 'HERE', here):
            level, _, step = self.status()
        self.assertEqual(level, 'fail')
        command = step.partition(': ')[2].partition(' (its service:')[0]
        result = subprocess.run(['bash', '-c', command], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '8791 tick')

    def test_never_ran_is_a_warning_only_right_after_the_install(self):
        self.assertEqual(self.status()[0], 'fail')
        for age, want in ((60, 'warn'), (301, 'fail')):
            self.file_at_age(paths.CONFIG, age, '{}')
            level, detail, step = self.status()
            self.assertEqual((level, 'within a minute' in detail), (want, want == 'warn'))
            self.assertIn('scheduler.py', step)

    def test_enabling_services_later_does_not_restart_the_install_grace_period(self):
        for system, unit in (('linux', '~/.config/systemd/user/avalon-scheduler.timer'),
                             ('macos', '~/Library/LaunchAgents/dev.avalon.scheduler.plist')):
            with self.subTest(system=system), mock.patch.dict(os.environ, HOME=os.path.join(self.d, system)):
                self.file_at_age(paths.CONFIG, 3600, '{}')
                self.file_at_age(unit, 30)
                level, detail, step = self.status()
                self.assertEqual((level, detail), ('fail', 'no round has finished yet'))
                self.assertIn('HUB_WEB_PORT=8791', step)

    def test_paused(self):
        self.board(9000)
        with mock.patch.object(site_restart, '_stopped', return_value=True):
            self.assertEqual((self.status()[0], 'STOP' in self.status()[1]), ('warn', True))
        with open(os.path.join(paths.STATE, 'scheduler.off'), 'w'):
            pass
        self.assertEqual((self.status()[0], 'scheduler.off' in self.status()[1]), ('warn', True))

    def test_shows_the_line_of_the_log_and_writes_nothing(self):
        self.board(40)
        self.write(changed(('gate', 'floor_5h'), None))
        level, detail, _ = self.status()
        self.assertEqual((level, self.warnings()), ('warn', []))
        scheduler.load_config(self.settings, check=True)
        self.assertIn(self.warnings()[0], detail)
        self.write(changed(('timeouts_min', 'long'), 20))          # a number, but less than dev: the round has noted it
        scheduler.load_config(self.settings, check=True)
        self.assertIn('is below dev', self.status()[1])


if __name__ == '__main__':
    unittest.main()

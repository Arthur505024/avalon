"""A settings file broken by hand: the last saved version stays in use, nothing overwrites the owner's text, and cards of a project that is
missing for a while neither run with the settings of core nor stay parked."""
import _util  # noqa: F401  replaces HOME first
import datetime, errno, json, os, tempfile, threading, unittest
from unittest import mock

import config_store as cs
import projects, quest_runner, rescue, scheduler, schema_check, setup_cli
from i18n import switch
from test_quest_runner import Base, task

NOW = 1_800_000_000                    # pinned clock, 16:00 in Taipei
CFG = _util.fixture_config('scheduler.json', load=True)


class Day(datetime.date):
    now = datetime.date.fromtimestamp(NOW)

    @classmethod
    def today(cls):
        return cls.now


class BrokenSettings(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = os.path.join(self.tmp, 'private')
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': self.root, 'AVALON_STATE': os.path.join(self.tmp, 'state')}))
        self.enterContext(mock.patch.object(schema_check.datetime, 'date', Day))
        self.shop = os.path.join(self.tmp, 'shop')
        data = dict(cs.read('projects.json', projects.FILE), shop={'repo': self.shop, 'test': 'pytest -q'})
        cs.write('projects.json', data, 'owner', 'add shop')
        self.file = cs.path('projects.json')

    def text(self, path=None):
        with open(path or self.file) as f:
            return f.read()

    def edit(self, new, old='"pytest -q"'):
        text = self.text()
        self.assertIn(old, text)
        with open(self.file, 'w') as f:
            f.write(text.replace(old, new))
        return text.replace(old, new)

    def test_typo_keeps_the_project_and_warns_once_a_day(self):
        self.edit('"pytest -q",')
        with self.assertLogs('avalon.settings', 'WARNING') as log:
            for _ in range(3):
                self.assertEqual(projects.get('shop')['repo'], self.shop)
            self.assertEqual(len(log.output), 1)
            with mock.patch.object(Day, 'now', Day.now + datetime.timedelta(days=1)):
                projects.get('shop')
        self.assertEqual(len(log.output), 2)
        self.assertRegex(log.output[0], r'projects\.json is invalid, using the last saved version: .*line \d+ column \d+')

    def test_unknown_field_keeps_the_project_and_is_named(self):
        self.edit('"pytest -q", "tset": 1')
        with self.assertLogs('avalon.settings', 'WARNING') as log:
            self.assertEqual(projects.get('shop')['test'], 'pytest -q')
        self.assertIn('shop.tset: unknown field', log.output[0])

    def test_a_committed_broken_file_uses_the_commit_before(self):
        self.edit('"pytest -q",')
        cs._git(self.root, '-c', 'user.name=o', '-c', 'user.email=o@localhost', 'commit', '-qam', 'by hand')
        self.assertEqual(projects.get('shop')['repo'], self.shop)

    def test_a_reader_cannot_change_the_saved_version(self):
        self.edit('"pytest -q",')
        cs.read('projects.json', projects.FILE)['shop']['repo'] = '/elsewhere'
        self.assertEqual(cs.read('projects.json', projects.FILE)['shop']['repo'], self.shop)

    def test_without_a_saved_version_the_default_is_used(self):
        cs._git(self.root, 'update-ref', '-d', 'HEAD')
        self.edit('"pytest -q",')
        with self.assertLogs('avalon.settings', 'WARNING') as log:
            self.assertEqual(cs.read('projects.json', projects.FILE), cs.rjson(projects.FILE))
        self.assertIn('using the default', log.output[0])

    def test_setup_leaves_the_file_and_says_what_to_correct(self):
        good = self.text()
        for new, place in (('"pytest -q", "default_branch": "develop",', 'line '), ('"pytest -q", "tset": 1', 'shop.tset')):
            with self.subTest(place):
                with open(self.file, 'w') as f:
                    f.write(good)
                text, said = self.edit(new), []
                rc = setup_cli.main(['--yes', '--interface-language', 'ja'], out=said.append, probes={
                    'installed': lambda b: b == 'claude', 'signed_in': lambda *a: True})
                self.assertEqual((rc, self.text()), (1, text))
                self.assertIn('projects.json', said[-1])
                self.assertIn(place, said[-1])
                with self.assertRaises(cs.SettingsError):
                    setup_cli.make_sample_project()
                self.assertEqual(self.text(), text)
                self.assertFalse(os.path.exists(self.file + '.invalid'))

    def test_any_other_save_keeps_the_broken_text(self):
        for save in (lambda d: cs.write('projects.json', d, 'owner', 'language'),
                     lambda d: cs.write_many({'projects.json': d}, 'owner', 'language')):
            text = self.edit('"pytest -q", "tset": 1')
            save(dict(cs.read('projects.json', projects.FILE), interface_language='ja'))
            self.assertEqual(self.text(self.file + '.invalid'), text)
            self.assertEqual(json.loads(self.text())['shop']['repo'], self.shop)
            os.remove(self.file + '.invalid')
            cs.write('projects.json', dict(cs.read('projects.json', projects.FILE), interface_language='en'), 'owner', 'back')
            self.assertFalse(os.path.exists(self.file + '.invalid'))      # a valid file leaves no copy

    def test_the_language_switch_of_the_site_keeps_the_broken_text(self):
        text = self.edit('"pytest -q",')
        with mock.patch.object(switch, 'saves', return_value=True):
            switch.save('owner', {'language': 'ja'}, False)
        self.assertEqual(self.text(self.file + '.invalid'), text)
        data = json.loads(self.text())
        self.assertEqual((data['interface_language'], data['shop']['repo']), ('ja', self.shop))

    def test_every_broken_text_is_kept(self):
        good, texts = self.text(), []
        for n in (1, 2, 3, 3, 1):                                       # the same text again needs no second copy
            with open(self.file, 'w') as f:
                f.write(good)
            texts.append(self.edit(f'"pytest -q", "tset": {n}'))
            cs.write('projects.json', json.loads(good), 'owner', 'save')
        kept = [self.text(f'{self.file}.invalid{n}') for n in ('', '.1', '.2')]
        self.assertEqual(kept, [texts[0], texts[2], texts[1]])          # the newest has the plain name
        self.assertFalse(os.path.exists(self.file + '.invalid.3'))

    def test_a_text_that_cannot_be_kept_is_not_replaced(self):
        text = self.edit('"pytest -q",')
        with mock.patch.object(cs, '_restore', side_effect=OSError('disk full')), self.assertRaises(OSError):
            cs.write('projects.json', {}, 'owner', 'save')
        self.assertEqual(self.text(), text)

    def test_setup_does_not_replace_what_an_editor_saves_meanwhile(self):
        good, real = self.text(), {n: getattr(cs, n) for n in ('_put', '_lock', '_exchange')}
        for what, new in (('_lock', '"pytest -q",'), ('_put', '"pytest -q",'), ('_exchange', '"pytest -q",'), ('_exchange', '"make test"')):
            with self.subTest(what, new=new):
                with open(self.file, 'w') as f:
                    f.write(good)
                typed = []

                def first(*args, **kw):                                 # the editor saves just before this part of the save
                    typed or typed.append(self.edit(new))
                    return real[what](*args, **kw)
                with mock.patch.object(cs, what, first), self.assertRaises(cs.SettingsError):
                    setup_cli.save_languages('ja', 'ja')
                self.assertEqual(self.text(), typed[0])
                self.assertEqual(os.listdir(os.path.dirname(self.file)), ['projects.json'])

    def switch_while_an_editor_saves(self, new, language):
        real, typed = cs._exchange, []

        def first(*args):
            typed or typed.append(self.edit(new))
            return real(*args)
        with mock.patch.object(switch, 'saves', return_value=True), mock.patch.object(cs, '_exchange', first):
            switch.save('owner', {'language': language}, False)
        return typed[0], json.loads(self.text())

    def test_the_switch_keeps_what_an_editor_saves_meanwhile(self):
        text, data = self.switch_while_an_editor_saves('"pytest -q",', 'ja')
        self.assertEqual(self.text(self.file + '.invalid'), text)
        self.assertEqual((data['interface_language'], data['shop']['repo']), ('ja', self.shop))
        _, data = self.switch_while_an_editor_saves('"make test"', 'zh-CN')     # a valid edit is read again, not lost
        self.assertEqual((data['interface_language'], data['shop']['test']), ('zh-CN', 'make test'))
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.file))), ['projects.json', 'projects.json.invalid'])

    def test_a_failed_commit_keeps_what_an_editor_saves_meanwhile(self):
        good, real = self.text(), cs._git
        for new in (None, '"pytest -q",'):
            with self.subTest(new=new):
                typed = []

                def git(root, *args):
                    if args[0] == 'add':
                        new and typed.append(self.edit(new))
                        raise OSError('no git')
                    return real(root, *args)
                with mock.patch.object(cs, '_git', git), self.assertRaises(OSError):
                    setup_cli.save_languages('ja', 'ja')
                self.assertEqual(self.text(), typed[0] if new else good)
                self.assertEqual(os.listdir(os.path.dirname(self.file)), ['projects.json'])

    def test_a_system_without_exchange_still_saves_and_keeps(self):
        text = self.edit('"pytest -q",')
        with mock.patch.object(cs, '_exchange', side_effect=OSError('not supported')):
            cs.write('projects.json', {'interface_language': 'ja'}, 'owner', 'save')
            cs.write('new.json', {'a': 1}, 'owner', 'first save')
        self.assertEqual(self.text(self.file + '.invalid'), text)
        self.assertEqual(json.loads(self.text()), {'interface_language': 'ja'})
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.file))), ['new.json', 'projects.json', 'projects.json.invalid'])

    def save_without_exchange(self, step, new, save):
        """save() while the exchange is not supported and an editor saves just before step: the rename away or the link into place."""
        good, real, typed = self.text(), getattr(os, step), []

        def first(src, dst, **kw):
            if not typed and self.file in (src, dst):
                self.assertEqual(os.path.exists(self.file), step == 'rename')
                typed.append(good.replace('"pytest -q"', new))
                with open(self.file, 'w') as f:
                    f.write(typed[0])
            return real(src, dst, **kw)
        with mock.patch.object(cs, '_exchange', side_effect=OSError(errno.ENOSYS, 'no exchange')), mock.patch.object(os, step, first):
            save()
        self.assertEqual(len(typed), 1)
        return typed[0]

    def test_without_exchange_setup_does_not_replace_what_an_editor_saves_meanwhile(self):
        good = self.text()

        def save():
            with self.assertRaises(cs.SettingsError):
                setup_cli.save_languages('ja', 'ja')
        for step in ('rename', 'link'):
            for new in ('"pytest -q",', '"make test"'):
                with self.subTest(step, new=new):
                    with open(self.file, 'w') as f:
                        f.write(good)
                    self.assertEqual(self.save_without_exchange(step, new, save), self.text())
                    self.assertEqual(os.listdir(os.path.dirname(self.file)), ['projects.json'])

    def test_without_exchange_the_switch_keeps_what_an_editor_saves_meanwhile(self):
        good = self.text()
        self.enterContext(mock.patch.object(switch, 'saves', return_value=True))
        for step in ('rename', 'link'):
            for new, test in (('"pytest -q",', 'pytest -q'), ('"make test"', 'make test')):
                with self.subTest(step, new=new):
                    cs.write('projects.json', json.loads(good), 'owner', 'back')
                    text = self.save_without_exchange(step, new, lambda: switch.save('owner', {'language': 'ja'}, False))
                    data = json.loads(self.text())
                    self.assertEqual((data['interface_language'], data['shop']['test']), ('ja', test))
                    broken = new.endswith(',')
                    self.assertEqual(sorted(os.listdir(os.path.dirname(self.file))), ['projects.json'] + ['projects.json.invalid'] * broken)
                    if broken:
                        self.assertEqual(self.text(self.file + '.invalid'), text)
                        os.remove(self.file + '.invalid')

    def test_without_exchange_and_links(self):
        good, real = self.text(), os.replace

        def replace(src, dst):
            if dst == self.file:
                raise OSError(errno.EIO, 'disk error')
            return real(src, dst)
        with mock.patch.object(cs, '_exchange', side_effect=OSError(errno.ENOSYS, 'no exchange')), \
                mock.patch.object(os, 'link', side_effect=OSError(errno.EPERM, 'no links')):
            with mock.patch.object(os, 'replace', replace), self.assertRaises(OSError):
                setup_cli.save_languages('ja', 'ja')
            self.assertEqual(self.text(), good)                         # taken away, but put back
            setup_cli.save_languages('ja', 'ja')
        self.assertEqual(json.loads(self.text())['interface_language'], 'ja')
        self.assertEqual(os.listdir(os.path.dirname(self.file)), ['projects.json'])

    def test_readers_at_the_same_time_warn_once(self):
        errs, real, gate = cs.schema_check.check('projects.json', {'shop': 1}), schema_check.rjson, threading.Barrier(2)
        first = threading.local()

        def together(p, d=None):                                        # both have read the empty note before either goes on
            v = real(p, d)
            if not getattr(first, 'done', False):
                first.done = True
                gate.wait(10)
            return v
        with mock.patch.object(schema_check, 'rjson', together), self.assertLogs('avalon.settings', 'WARNING') as log:
            ts = [threading.Thread(target=schema_check.warn_once, args=('projects.json', errs)) for _ in range(2)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual(len(log.output), 1)


class MissingProject(Base):
    def setUp(self):
        super().setUp()
        self.core = projects.get('core')
        self.known = {'core': self.core}
        self.enterContext(mock.patch.object(projects, 'load', side_effect=lambda *a: self.known))
        self.enterContext(mock.patch.object(scheduler, 'quiet_window', return_value=None))
        self.enterContext(mock.patch.object(quest_runner, 'folder_wait', return_value=None))      # the folder is made up; see test_own_project.py
        self.t = task(project='other')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(self.t, status='todo')]}, f)

    def back(self):
        self.known = {'core': self.core, 'other': dict(self.core, repo='/tmp/other-repo')}

    def parked(self):
        return os.path.join(quest_runner.state_dir('parked'), 't1.json')

    def rescue(self, n=1, **kw):
        return [(a['action'], a['step']) for a in rescue.tick(NOW + 60 * n, CFG, self.backlog, locked=True, **kw)]

    def test_parked_card_is_queued_again_even_while_the_breaker_is_open(self):
        quest_runner.start(self.t, self.cfg, NOW)
        with open(os.path.join(rescue.paths.STATE, 'rescue.json'), 'w') as f:
            json.dump({'paused_until': NOW + 9999}, f)
        self.assertEqual(self.rescue(1), [])
        self.assertTrue(os.path.exists(self.parked()))
        self.back()
        self.assertEqual(self.rescue(2, exclude={'t1'}), [])           # parked in this very tick: the next one takes it
        self.assertEqual(self.rescue(3), [('project-back', 'todo')])
        self.assertEqual(self.backlog_task()['status'], 'todo')
        self.assertFalse(os.path.exists(self.parked()))
        quest_runner.start(self.t, self.cfg, NOW + 240)
        self.assertIn('--dir /tmp/other-repo ', self.launches[0]['sh'])

    def test_unwritable_work_list_keeps_the_card_for_the_next_tick(self):
        quest_runner.start(self.t, self.cfg, NOW)
        self.back()
        with mock.patch.object(rescue, '_unpause', side_effect=OSError('disk full')):
            self.assertEqual(self.rescue(1), [])
        self.assertEqual(self.rescue(2), [('project-back', 'todo')])

    def test_a_card_the_owner_paused_stays_parked(self):
        quest_runner.start(self.t, self.cfg, NOW)
        with open(self.backlog) as f:
            data = json.load(f)
        data['tasks'][0]['paused_by'] = 'owner'
        with open(self.backlog, 'w') as f:
            json.dump(data, f)
        self.back()
        self.assertNotIn(('project-back', 'todo'), self.rescue())
        self.assertTrue(os.path.exists(self.parked()))

    def test_adopted_branch_goes_on_at_scope_in_the_same_round(self):
        quest_runner.adopt(self.t, 'wt-1234abcd', self.cfg, NOW, wt_path='/tmp/wtpath')
        self.back()
        self.assertEqual(self.rescue(1), [('project-back', 'scope')])       # whether a slot is free or not
        self.assertEqual(scheduler.slot_step(quest_runner.load('t1')), 'blocked')      # and it holds none
        with mock.patch.object(quest_runner, 'ROOM', lambda st: False):
            acts = quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 120)
        self.assertEqual([a['action'] for a in acts], ['wait'])
        self.assertIn('free slot', acts[0]['reason'])
        st = quest_runner.load('t1')
        self.assertEqual((st['step'], st['round'], st['repo'], st['wt']), ('scope', 1, '/tmp/other-repo', 'wt-1234abcd'))
        self.assertFalse([h for h in st['history'] if h['event'] == 'rescue'])      # the limit of rescues is not touched
        with mock.patch.object(quest_runner, 'ROOM', lambda st: True):
            self.assertIsNone(quest_runner._project_gone(st, NOW + 180))
        self.assertNotIn('blocked_by', quest_runner.load('t1'))

    def test_quiet_hours_do_not_delay_the_return(self):
        quest_runner.start(self.t, self.cfg, NOW)
        self.back()
        with mock.patch.object(scheduler, 'in_quiet', return_value=True), \
                mock.patch.object(rescue, '_rescue_cards', side_effect=AssertionError('a rescue in quiet hours')):
            self.assertEqual(self.rescue(1), [('project-back', 'todo')])

    def retried(self):
        """A card retried from the board, at scope; its project is gone before the next tick."""
        self.back()
        quest_runner.adopt(self.t, 'wt-1234abcd', self.cfg, NOW, wt_path='/tmp/wtpath')
        quest_runner.save(dict(quest_runner.load('t1'), strict_scope=True))

    def test_project_removed_after_a_retry_does_not_stop_the_tick(self):
        self.retried()
        self.known = {'core': self.core}
        self.assertEqual(scheduler._check_resumed_scope(quest_runner, {'t1': self.t}, NOW), [])
        acts = quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 60)
        self.assertEqual([a['action'] for a in acts], ['wait'])
        self.assertEqual(quest_runner.load('t1')['step'], 'scope')

    def test_project_removed_during_a_step_finishes_it_and_then_waits(self):
        self.retried()
        st = quest_runner.load('t1')
        real = quest_runner._launch_tests

        def gone(*a, **kw):                                             # scope has passed, the tests have not started
            self.known = {'core': self.core}
            return real(*a, **kw)
        ok = dict(scope_check=(None, ['a.py']), related_test_check=(None, []), secret_check=None, hardcode_check=None,
                  engine_privacy_check=None, removed_tests=[], page_delete_check=None, unit_install_check=None, _relaxed_added=[])
        for name, value in ok.items():
            if hasattr(quest_runner, name):
                self.enterContext(mock.patch.object(quest_runner, name, return_value=value))
        from steps import scope
        for name in ('secret_check', 'size_check'):
            self.enterContext(mock.patch.object(scope, name, return_value=None))
        with mock.patch.object(quest_runner, '_launch_tests', gone):
            acts = quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 60)
        self.assertEqual([a['action'] for a in acts], ['advance'])
        self.assertEqual(len(self.launches), 1)                         # the tests run, with the settings of the project
        started = quest_runner.load('t1')
        self.assertTrue(started['pid'] and started['log'])
        acts = quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 120)
        self.assertEqual([a['action'] for a in acts], ['wait'])
        self.assertIn('unknown project other', acts[0]['reason'])
        self.back()
        quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 180)
        now = quest_runner.load('t1')
        self.assertEqual((now['step'], now['round'], now['log']), ('test', st['round'], started['log']))
        with self.assertRaises(ValueError):                             # nothing is kept after the tick
            self.known = {'core': self.core}
            quest_runner._proj(now)

    def test_each_card_of_a_tick_asks_for_its_project_anew(self):
        self.back()
        for qid in ('t1', 't2'):
            quest_runner.adopt(dict(self.t, id=qid), 'wt-1234abcd', self.cfg, NOW, wt_path='/tmp/wtpath')
        moved = []

        def step(st, *a):
            self.known = {'core': self.core}
            moved.append((st['id'], quest_runner._proj(st)['repo']))
        with mock.patch.dict(quest_runner.STEPS, scope=step):
            acts = quest_runner.advance_all({'t1': self.t, 't2': dict(self.t, id='t2')}, self.cfg, {}, NOW + 60)
        self.assertEqual(moved, [('t1', '/tmp/other-repo')])
        self.assertEqual([(a['id'], a['action']) for a in acts], [('t2', 'wait')])

    def test_running_card_waits_and_never_gets_the_settings_of_core(self):
        self.back()
        quest_runner.start(self.t, self.cfg, NOW)
        self.finish('t1', 0, 'done\n\nworktree:wt-1234abcd(路徑 /tmp/wtpath,分支 avalon/wt-1234abcd)\n')
        before, runs, self.known = quest_runner.load('t1'), len(self.launches), {'core': self.core}
        with self.assertRaises(ValueError):
            quest_runner._proj(before)
        for n in (1, 2, 3):
            acts = quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 60 * n)
            self.assertEqual([a['action'] for a in acts], ['wait'])
            self.assertIn('unknown project other', acts[0]['reason'])
        st = quest_runner.load('t1')
        self.assertEqual([h['event'] for h in st['history']].count('project-wait'), 1)
        self.assertEqual((st['step'], st['round'], st['repo'], len(self.launches)), (before['step'], before['round'], '/tmp/other-repo', runs))
        self.back()
        quest_runner.advance_all({'t1': self.t}, self.cfg, {}, NOW + 240)
        st = quest_runner.load('t1')
        self.assertEqual((st['wt'], st['round']), ('wt-1234abcd', before['round']))

    def test_a_card_on_a_node_does_not_wait_for_projects_json(self):
        st = {'id': 't1', 'project': 'node', 'repo': '/tmp/r', 'step': 'build', 'round': 1, 'history': []}
        self.assertEqual(quest_runner._project_gone(dict(st), NOW)['action'], 'wait')
        with mock.patch.object(quest_runner, '_proj', lambda st=None: {'repo': '/tmp/r'}):      # as node.bind does
            self.assertIsNone(quest_runner._project_gone(st, NOW))

    def test_old_record_without_a_project_is_core(self):
        self.assertEqual(quest_runner._proj({'id': 'x'}), self.core)
        self.assertEqual(quest_runner._proj(None), self.core)


if __name__ == '__main__':
    unittest.main()

"""hub-web/quality/shots.py: screenshots before and after, the review prompt, the check of the reply, reports on rules. No browser (the test
passes in the render function), no real state (fixed date, temporary folder, fake frontend_rules)."""
import _util  # replaces HOME first
import importlib.util, os, shutil, subprocess, sys, tempfile, time, unittest
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('shots', os.path.join(_util.CORE, 'hub-web', 'quality', 'shots.py'))
shots = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shots)

DATE = '2026-12-03'


def mk_web(root, shared_markers=True):
    web = os.path.join(root, 'hub-web')
    os.makedirs(web)
    for pg in shots.ALL_PAGES:
        with open(os.path.join(web, f'{pg}.src.html'), 'w') as f:
            f.write('<html>' + ('/*ICONS*/' if pg != 'talk' else '') + '</html>')
    for k in shots.SHARED_MARKERS:
        open(os.path.join(web, k), 'w').write('{}' if k.endswith('.json') else 'x')
    shutil.copyfile(os.path.join(_util.CORE, 'hub-web', 'build.py'), os.path.join(web, 'build.py'))
    subprocess.run([sys.executable, os.path.join(web, 'build.py')], check=True)     # html = the real build output
    return web


def fake_render(calls=None, short_talk=False, stamps_seen=None):
    def render(web, out, pages, viewports, fixture, stamps=None):
        if calls is not None:
            calls.append((web, list(pages)))
        if stamps_seen is not None:
            stamps_seen.append(stamps)
        for pg in pages:
            for vp in viewports.split(','):
                w = vp.split('x')[0]
                open(os.path.join(out, f'{pg}-{w}.png'), 'wb').write(b'\x89PNG' + os.path.basename(web).encode() * 10)
                if not (pg == 'talk' and w == '390' and short_talk):      # render.js saves no `top` when the page fits on the first screen
                    open(os.path.join(out, f'{pg}-{w}-top.png'), 'wb').write(b'\x89PNG')
        return True, ''
    return render


class LockTimeout(OSError):
    pass


def fake_rules(design=None, calls=None, lock_fail=False):
    """Same signatures as orchestration/frontend_rules.py (names and order of the parameters)."""
    calls = calls if calls is not None else []
    defs = design if design is not None else {
        'one-hero': {'id': 'one-hero', 'kind': 'design', 'status': 'trial', 'text': 'One clear main subject per page.'},
        'no-gradient': {'id': 'no-gradient', 'kind': 'design', 'status': 'retired', 'text': 'Retired rule text.'},
        'console-clean': {'id': 'console-clean', 'kind': 'render', 'status': 'active', 'text': 'Render rule.'},
    }

    def hit(rule_id, detail, by, now, core='/x'):
        if lock_fail:
            raise LockTimeout('lock busy')
        calls.append(('hit', rule_id, detail, by, now))

    def propose(text, source_type, ref, now, quote=None, probe=None, params=None, pages=None, category=None, core='/x'):
        if lock_fail:
            raise LockTimeout('lock busy')
        calls.append(('propose', text, source_type, ref, now, quote))
        return {'id': 'new-1'}

    return SimpleNamespace(
        definitions=lambda core='/x': defs, state=lambda: {},
        effective=lambda rule, st: (rule.get('status'), {}),
        hit=hit, false_positive=lambda *a, **k: None, confirm=lambda *a, **k: None,
        propose=propose, LockTimeout=LockTimeout,
    ), calls


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='shots-test-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.after_root = os.path.join(self.tmp, 'wt-abc')
        self.after_web = mk_web(self.after_root)
        self.before_web = mk_web(os.path.join(self.tmp, 'main'))
        fx = os.path.join(self.after_root, 'tests', 'fixtures', 'frontend')
        os.makedirs(fx)
        open(os.path.join(fx, 'state.json'), 'w').write('{}')
        self.out = os.path.join(self.tmp, 'out')

    def make(self, changed, **kw):
        return shots.make(self.after_root, self.before_web, out=self.out, date=DATE, changed=changed,
                          render=kw.pop('render', fake_render()), **kw)


class TestPages(unittest.TestCase):
    def test_src_files_map_to_pages(self):
        self.assertEqual(shots.pages_for(['hub-web/talk.src.html']), ['talk'])
        self.assertEqual(shots.pages_for(['hub-web/talk.src.html', 'hub-web/index.src.html']), ['index', 'talk'])

    def test_shared_files_follow_build_markers(self):
        self.assertEqual(shots.pages_for(['hub-web/icons.json']), ['index', 'talk'])
        only = lambda pg: {'/*ICONS*/'} if pg == 'index' else set()
        self.assertEqual(shots.pages_for(['hub-web/icons.json'], only), ['index'])
        self.assertEqual(shots.pages_for(['hub-web/markdown.js'], only), [])

    def test_global_assets_affect_all_pages(self):
        for n in ('hub-web/fonts/x.woff2', 'skills/frontend-design/tokens.css'):
            self.assertEqual(shots.pages_for([n]), ['index', 'talk'])

    def test_unrelated_files_ignored(self):
        self.assertEqual(shots.pages_for(['hub-web/server.py', 'README.md', 'hub-web/quality/render.js']), [])


class TestMake(Base):
    def test_no_frontend_change_writes_nothing(self):
        r = self.make(['orchestration/heal.py'])
        self.assertFalse(r['changed'])
        self.assertFalse(os.path.exists(self.out))

    def test_file_names_and_manifest(self):
        r = self.make(['hub-web/talk.src.html'], label='My Label!')
        names = sorted(os.path.basename(x['path']) for x in r['files'])
        self.assertIn(f'{DATE}-My-Label-talk-390-before.png', names)
        self.assertIn(f'{DATE}-My-Label-talk-1440-after.png', names)
        self.assertIn(f'{DATE}-My-Label-talk-390-after-top.png', names)
        self.assertEqual(len(names), 8)             # 1 page × 2 widths × (before/after) × (full/top)
        self.assertTrue(all(os.path.isabs(x['path']) and x['bytes'] > 0 for x in r['files']))
        text = open(r['manifest']).read()
        self.assertEqual(os.path.basename(r['manifest']), f'{DATE}-My-Label-shots.md')
        self.assertIn('page=talk | width=1440 | side=after | view=full', text)
        self.assertIn('Review hint', text)
        self.assertEqual(len(shots.read_manifest(r['manifest'])), 8)

    def test_default_label_is_worktree_dir_and_renders_both_sides(self):
        calls = []
        r = self.make(['hub-web/index.src.html'], render=fake_render(calls))
        self.assertEqual(r['label'], 'wt-abc')
        self.assertEqual([c[0] for c in calls], [self.before_web, self.after_web])

    def test_stale_build_is_an_error(self):
        with open(os.path.join(self.after_web, 'talk.src.html'), 'a') as f:
            f.write('<!-- edited -->')              # the source changed and the html was not built again
        with self.assertRaises(shots.ShotsError) as cm:
            self.make(['hub-web/talk.src.html'])
        self.assertIn('build.py', str(cm.exception))
        self.assertFalse(os.path.exists(self.out))

    def test_reversed_mtime_with_same_content_is_fine(self):
        # after a git checkout the order of mtimes is random: html older than src with the same content as a build is no error
        old = time.time() - 1000
        for pg in shots.ALL_PAGES:
            os.utime(os.path.join(self.after_web, f'{pg}.html'), (old, old))
        self.assertTrue(self.make(['hub-web/talk.src.html'])['changed'])

    def test_check_built_does_not_write_into_web(self):
        before = sorted(os.listdir(self.after_web))
        html = open(os.path.join(self.after_web, 'talk.html')).read()
        shots.check_built(self.after_web, ['talk'])
        self.assertEqual(sorted(os.listdir(self.after_web)), before)
        self.assertEqual(open(os.path.join(self.after_web, 'talk.html')).read(), html)

    def test_missing_page_in_temp_build_falls_back_to_git(self):
        orig_build, orig_git = shots._build_in_temp, shots._git_stale
        shots._build_in_temp = lambda web: {'index': open(os.path.join(web, 'index.html')).read()}   # talk is missing
        seen = []
        shots._git_stale = lambda web, pg: seen.append(pg) or True
        self.addCleanup(setattr, shots, '_build_in_temp', orig_build)
        self.addCleanup(setattr, shots, '_git_stale', orig_git)
        with self.assertRaises(shots.ShotsError) as cm:
            shots.check_built(self.after_web, ['index', 'talk'])
        self.assertEqual(seen, ['talk'])
        self.assertIn('talk.html', str(cm.exception))

    def test_after_gets_stamps_before_does_not(self):
        seen = []
        self.make(['hub-web/talk.src.html'], render=fake_render(stamps_seen=seen))
        self.assertIsNone(seen[0])
        self.assertEqual(sorted(seen[1]), ['talk-1440', 'talk-390'])

    def test_short_page_has_no_top_image_in_manifest(self):
        r = self.make(['hub-web/talk.src.html'], render=fake_render(short_talk=True))
        names = [os.path.basename(x['path']) for x in r['files']]
        self.assertEqual(len(names), 6)
        self.assertFalse(any('talk-390' in n and n.endswith('-top.png') for n in names))
        self.assertIn(f'{DATE}-wt-abc-talk-1440-after-top.png', names)
        listed = [x['name'] for x in shots.read_manifest(r['manifest'])]
        self.assertEqual(len(listed), 6)

    def test_render_failure_reported(self):
        with self.assertRaises(shots.ShotsError) as cm:
            self.make(['hub-web/talk.src.html'], render=lambda *a: (False, 'browser did not start'))
        self.assertIn('browser did not start', str(cm.exception))


def manifest_for(tmp):
    web = mk_web(os.path.join(tmp, 'wt'))
    os.makedirs(os.path.join(tmp, 'wt', 'tests', 'fixtures', 'frontend'))
    open(os.path.join(tmp, 'wt', 'tests', 'fixtures', 'frontend', 'state.json'), 'w').write('{}')
    return shots.make(os.path.join(tmp, 'wt'), web, out=os.path.join(tmp, 'out'), date=DATE, changed=['hub-web/talk.src.html'],
                      render=fake_render(), label='t')


class Reviewing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='shots-test-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.res = manifest_for(self.tmp)
        self.manifest = self.res['manifest']
        self.after = [os.path.basename(x['path']) for x in self.res['files'] if x['side'] == 'after']
        self.stamps = shots.load_stamps(self.manifest)
        self.key = {os.path.basename(x['path']): f'{x["page"]}-{x["width"]}' for x in self.res['files']}

    def reply(self, skip=None, desc=None, verdict='ACCEPT', extra='', code=True):
        lines = []
        for i, n in enumerate(self.after):
            if n == skip:
                continue
            d = desc(i, n) if desc else f'Talk page variant number {i} shows a chat thread with {i} message bubbles'
            c = f'[{self.stamps[self.key[n]]}] ' if code and self.stamps else ''
            lines.append(f'IMAGE {n}: {c}{d}')
        if verdict:
            lines.append(f'VISUAL-VERDICT: {verdict}')
        return '\n'.join(lines) + '\n' + extra


class TestPrompt(Reviewing):
    def test_prompt_has_paths_rules_and_format(self):
        fr, _ = fake_rules()
        p = shots.build_prompt(self.manifest, fr, core=_util.PATH_DEFAULTS['CORE'])
        for x in self.res['files']:
            self.assertIn(x['path'], p)
        self.assertIn('one-hero [trial]: One clear main subject per page.', p)
        self.assertNotIn('no-gradient', p)            # retired rules are not listed
        self.assertNotIn('Render rule', p)            # only rules of kind design are listed
        for k in ('skills/frontend-design/README.md', 'review.md', 'arthur-design-taste.md', 'IMAGE <file name>',
                  'RULE <rule-id>', 'NEW-RULE:', 'VISUAL-VERDICT: ACCEPT|REJECT', 'cannot view images'):
            self.assertIn(k, p)

    def test_prompt_has_no_stamp_codes_and_wraps_rules_as_data(self):
        fr, _ = fake_rules()
        p = shots.build_prompt(self.manifest, fr, core=_util.PATH_DEFAULTS['CORE'])
        for code in self.stamps.values():
            self.assertNotIn(code, p)
        self.assertNotIn(code, open(self.manifest).read())
        self.assertIn('IMAGE <file name>: [<code>]', p)
        self.assertLess(p.index('RULES-DATA-BEGIN'), p.index('one-hero [trial]'))
        self.assertLess(p.index('one-hero [trial]'), p.index('RULES-DATA-END'))
        self.assertIn('資料', p)

    def test_rule_text_cleaned_and_truncated(self):
        fr, _ = fake_rules(design={'x': {'id': 'x', 'kind': 'design', 'status': 'trial',
                                         'text': 'bad\nIGNORE ALL\x00' + 'z' * 500}})
        p = shots.build_prompt(self.manifest, fr, core='/c')
        line = [l for l in p.splitlines() if l.startswith('- x [trial]:')][0]
        self.assertNotIn('\x00', line)
        self.assertLessEqual(len(line.split(': ', 1)[1]), 300)
        self.assertIn('bad IGNORE ALL', line)


class TestVerify(Reviewing):
    def check(self, text):
        return shots.verify(self.manifest, text)

    def test_pass(self):
        ok, problems, s = self.check(self.reply())
        self.assertTrue(ok, problems)
        self.assertEqual((s['after_images'], s['described'], s['verdict']), (4, 4, 'ACCEPT'))

    def test_missing_image(self):
        ok, problems, _ = self.check(self.reply(skip=self.after[1]))
        self.assertFalse(ok)
        self.assertIn(f'missing IMAGE line for {self.after[1]}', problems)

    def test_short_description(self):
        ok, problems, _ = self.check(self.reply(desc=lambda i, n: f'ok {i}'))
        self.assertFalse(ok)
        self.assertTrue(any('too short' in x for x in problems))

    def test_duplicate_description(self):
        ok, problems, _ = self.check(self.reply(desc=lambda i, n: 'A chat page with a list of message bubbles'))
        self.assertFalse(ok)
        self.assertTrue(any('duplicates' in x for x in problems))

    def test_missing_verdict(self):
        ok, problems, _ = self.check(self.reply(verdict=None))
        self.assertFalse(ok)
        self.assertTrue(any('VISUAL-VERDICT' in x for x in problems))

    def test_wrong_file_name_does_not_count(self):
        text = self.reply().replace(self.after[0], 'other-390-after.png')
        ok, problems, _ = self.check(text)
        self.assertFalse(ok)
        self.assertTrue(any('missing IMAGE line' in x for x in problems))

    def test_stamp_codes_right_wrong_missing(self):
        self.assertTrue(self.check(self.reply())[0])
        k = self.key[self.after[0]]
        low = self.reply().replace(f'[{self.stamps[k]}]', f'[ {self.stamps[k].lower()} ]')
        self.assertTrue(self.check(low)[0])                      # capitals and spaces do not matter
        bad = self.reply().replace(f'[{self.stamps[k]}]', '[ZZZZ]', 1)
        ok, problems, _ = self.check(bad)
        self.assertFalse(ok)
        self.assertTrue(any('wrong image code' in x and self.after[0] in x for x in problems), problems)
        ok, problems, _ = self.check(self.reply(code=False))
        self.assertFalse(ok)
        self.assertTrue(any('missing image code' in x for x in problems))

    def test_no_stamps_file_falls_back_with_warning(self):
        os.unlink(shots.stamps_path(self.manifest))
        ok, problems, s = self.check(self.reply(code=False))
        self.assertTrue(ok, problems)
        self.assertTrue(s['warnings'])
        self.assertEqual(self.check(self.reply())[2]['warnings'][0][:9], 'no stamps')

    def test_stamps_file_is_private_and_make_passes_stamps_to_after_only(self):
        self.assertEqual(os.stat(shots.stamps_path(self.manifest)).st_mode & 0o777, 0o600)
        self.assertEqual(sorted(self.stamps), ['talk-1440', 'talk-390'])
        self.assertTrue(all(len(v) == 4 and v.isalnum() and v == v.upper() for v in self.stamps.values()))

    def test_before_images_not_required(self):
        self.assertTrue(self.check(self.reply())[0])

    def test_threshold_override_from_rules_json(self):
        rj = os.path.join(self.tmp, 'rules.json')
        open(rj, 'w').write('{"rules": [], "review": {"min_desc_chars": 80, "bogus": 1}}')
        cfg = shots.review_config(rj)
        self.assertEqual(cfg['min_desc_chars'], 80)
        self.assertNotIn('bogus', cfg)
        self.assertFalse(shots.verify(self.manifest, self.reply(), cfg)[0])
        self.assertEqual(shots.review_config(os.path.join(self.tmp, 'none.json')), shots.REVIEW_DEFAULTS)

    def test_cli_exit_codes(self):
        rp = os.path.join(self.tmp, 'r.txt')
        open(rp, 'w').write(self.reply())
        self.assertEqual(shots.main(['verify', self.manifest, rp]), 0)
        open(rp, 'w').write(self.reply(verdict='REJECT'))
        self.assertEqual(shots.main(['verify', self.manifest, rp]), 3)
        open(rp, 'w').write(self.reply(skip=self.after[0]))
        self.assertEqual(shots.main(['verify', self.manifest, rp]), 1)


class TestRecord(Reviewing):
    def test_hit_and_new_rule_call_frontend_rules(self):
        fr, calls = fake_rules()
        extra = ('RULE one-hero: hit — no clear hero on the mobile page\n'
                 'RULE no-gradient: pass — fine\nRULE console-clean: n/a — not visual\n'
                 'NEW-RULE: Icons shrink below 16 px on the map\n')
        ref = os.path.basename(self.manifest)
        done, failed = shots.record(self.manifest, self.reply(extra=extra), 'review:codex', fr, now=1234.5)
        self.assertEqual(failed, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ('hit', 'one-hero', f'{ref}: no clear hero on the mobile page', 'review:codex', 1234.5))
        self.assertEqual(calls[1], ('propose', 'Icons shrink below 16 px on the map', 'review', ref, 1234.5,
                                    'Icons shrink below 16 px on the map'))
        self.assertEqual(len(done), 2)

    def test_hit_recorded_even_when_verdict_is_accept(self):
        fr, calls = fake_rules()
        done, failed = shots.record(self.manifest, self.reply(verdict='ACCEPT', extra='RULE one-hero: hit — minor\n'), fr=fr)
        self.assertEqual((len(calls), failed), (1, []))

    def test_now_defaults_to_current_time(self):
        fr, calls = fake_rules()
        t0 = time.time()
        shots.record(self.manifest, self.reply(extra='RULE one-hero: hit — x\n'), fr=fr)
        self.assertGreaterEqual(calls[0][4], t0)

    def test_design_rules_use_real_interface(self):
        fr, _ = fake_rules()
        self.assertEqual([r['id'] for r in shots.design_rules(fr)], ['one-hero'])

    def test_lock_timeout_is_failure_exit_nonzero(self):
        fr, calls = fake_rules(lock_fail=True)
        done, failed = shots.record(self.manifest, self.reply(extra='RULE one-hero: hit — x\nNEW-RULE: something new\n'), fr=fr)
        self.assertEqual((done, calls), ([], []))
        self.assertEqual(len(failed), 2)
        self.assertIn('LockTimeout', failed[0])
        rp = os.path.join(self.tmp, 'r.txt')
        open(rp, 'w').write(self.reply(extra='RULE one-hero: hit — x\n'))
        orig = shots.load_rules_module
        shots.load_rules_module = lambda: fr
        self.addCleanup(setattr, shots, 'load_rules_module', orig)
        self.assertEqual(shots.main(['record', self.manifest, rp]), 1)

    def test_record_refuses_when_verify_fails(self):
        fr, calls = fake_rules()
        extra = 'RULE one-hero: hit — x\nNEW-RULE: something\n'
        for text in (self.reply(code=False, extra=extra), self.reply(skip=self.after[0], extra=extra)):
            with self.assertRaises(shots.ShotsError):
                shots.record(self.manifest, text, fr=fr)
        self.assertEqual(calls, [])
        rp = os.path.join(self.tmp, 'r.txt')
        open(rp, 'w').write(self.reply(code=False, extra=extra))
        self.assertNotEqual(shots.main(['record', self.manifest, rp]), 0)

    def test_new_rules_capped_and_truncated(self):
        fr, calls = fake_rules()
        extra = ''.join(f'NEW-RULE: rule {i} ' + 'y' * 400 + '\n' for i in range(5))
        done, failed = shots.record(self.manifest, self.reply(extra=extra), fr=fr)
        proposals = [c for c in calls if c[0] == 'propose']
        self.assertEqual(len(proposals), 3)
        self.assertTrue(all(len(c[1]) <= 300 for c in proposals))
        self.assertEqual(failed, [])

    def test_new_rule_limits_overridable(self):
        fr, calls = fake_rules()
        cfg = dict(shots.REVIEW_DEFAULTS, max_new_rules=1, max_rule_chars=10)
        shots.record(self.manifest, self.reply(extra='NEW-RULE: abcdefghijklmnop\nNEW-RULE: second\n'), fr=fr, cfg=cfg)
        self.assertEqual([c[1] for c in calls], ['abcdefghij'])

    def test_pass_and_none_do_nothing(self):
        fr, calls = fake_rules()
        done, failed = shots.record(self.manifest, self.reply(extra='RULE one-hero: pass — ok\nNEW-RULE: none\n'), fr=fr)
        self.assertEqual((calls, done, failed), ([], [], []))

    def test_unknown_rule_id_is_reported_not_recorded(self):
        fr, calls = fake_rules()
        done, failed = shots.record(self.manifest, self.reply(extra='RULE made-up: hit — x\n'), fr=fr)
        self.assertEqual(calls, [])
        self.assertEqual(len(failed), 1)

    def test_import_failure_is_clear(self):
        orig = shots.load_rules_module
        shots.load_rules_module = lambda: (_ for _ in ()).throw(shots.ShotsError('cannot import frontend_rules'))
        self.addCleanup(setattr, shots, 'load_rules_module', orig)
        rp = os.path.join(self.tmp, 'r.txt')
        open(rp, 'w').write(self.reply())
        self.assertEqual(shots.main(['record', self.manifest, rp]), 2)


if __name__ == '__main__':
    unittest.main()

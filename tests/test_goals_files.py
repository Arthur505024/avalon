"""goals_files: hash and store outside the repository, linked folders, protected areas, three levels of limits, vendor limits, no Drive, API."""
import _util  # noqa: F401
import _api
import hashlib, json, os, shutil, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch

import config_store as cs
import goals, goals_files as gf


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private'), 'AVALON_STATE': os.path.join(self.tmp, 'state'),
                                    'AVALON_GOAL_DATA': os.path.join(self.tmp, 'data')})
        p.start()
        self.addCleanup(p.stop)
        self.gid = goals.create('Plan the trip', 'arthur')['id']

    def test_upload_is_hashed_and_kept_outside_the_repo(self):
        e = gf.add(self.gid, 'a.txt', b'hello', 'arthur', 'greeting')
        sha = hashlib.sha256(b'hello').hexdigest()
        self.assertEqual((e['sha256'], e['id'], e['size'], e['source']), (sha, sha[:12], 5, 'upload'))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'data', sha[:2], sha)))
        self.assertEqual(json.loads(Path(self.tmp, 'private', 'goals', self.gid, 'files.json').read_text())['files'][0]['name'], 'a.txt')
        gf.add(self.gid, 'b.txt', b'hello', 'arthur')
        self.assertEqual(len(gf.manifest(self.gid)['files']), 1)
        self.assertEqual(gf.read_original(self.gid, e['id'])['text'], 'hello')
        with patch.dict(os.environ, {'AVALON_GOAL_DATA': os.path.join(self.tmp, 'private', 'blobs')}):
            self.assertRaises(ValueError, gf.add, self.gid, 'c.txt', b'x', 'arthur')
        gf.remove(self.gid, e['id'], 'arthur')
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'data', sha[:2], sha)))

    def test_link_indexes_read_only_and_marks_missing(self):
        d = os.path.join(self.tmp, 'notes')
        os.makedirs(os.path.join(d, 'drafts'))
        for n, t in (('a.md', 'A'), ('b.txt', 'B'), ('drafts/c.md', 'C'), ('big.md', 'x' * 50)):
            Path(d, n).write_text(t)
        r = gf.link(self.gid, d, 'arthur', include=['*.md'], exclude=['drafts/*'], max_file_bytes=10)
        self.assertEqual([e['name'] for e in r['files']], ['a.md'])
        self.assertEqual(r['files'][0]['sha256'], hashlib.sha256(b'A').hexdigest())
        gf.add(self.gid, 'u.txt', b'up', 'arthur')
        shutil.rmtree(d)
        m = gf.reindex(self.gid, 'arthur')
        self.assertEqual((m['links'][0]['available'], [e.get('available') for e in m['files']]), (False, [None, False]))
        self.assertIn('unavailable', gf.file_list(self.gid))
        self.assertRaises(cs.SettingsError, gf.read_original, self.gid, m['files'][1]['id'])
        self.assertEqual(gf.read_original(self.gid, m['files'][0]['id'])['text'], 'up')

    def test_a_refused_upload_leaves_no_copy(self):
        for data in (b'new', b'kept'):
            if data == b'kept':
                gf.add(self.gid, 'kept.txt', data, 'arthur')
            self.assertRaises(ValueError, gf.add, self.gid, 'a.txt', data, 'arthur', 'key AKIA' + 'IOSFODNN7EXAMPLA')
        self.assertEqual([p.read_bytes() for p in Path(self.tmp, 'data').rglob('*') if p.is_file()], [b'kept'])

    def test_uploads_at_the_same_time_are_all_kept(self):
        real, both = gf.manifest, threading.Barrier(2)

        def slow(gid):                                  # without a lock both would read the same old list here
            m = real(gid)
            try:
                both.wait(0.3)
            except threading.BrokenBarrierError:
                pass
            return m
        with patch.object(gf, 'manifest', slow):
            jobs = [threading.Thread(target=gf.add, args=(self.gid, n, n.encode(), 'arthur')) for n in ('a.txt', 'b.txt')]
            [j.start() for j in jobs], [j.join() for j in jobs]
        self.assertEqual({e['name'] for e in gf.manifest(self.gid)['files']}, {'a.txt', 'b.txt'})

    def test_nested_links_are_removed_one_at_a_time(self):
        sub = Path(self.tmp, 'notes', 'sub')
        sub.mkdir(parents=True)
        (sub / 'in.md').write_text('in')
        (sub.parent / 'top.md').write_text('top')
        outer, inner = (gf.link(self.gid, str(d), 'arthur')['link']['id'] for d in (sub.parent, sub))
        m = gf.remove(self.gid, outer, 'arthur')
        self.assertEqual(([x['id'] for x in m['links']], [e['name'] for e in m['files']]), ([inner], ['in.md']))
        gf.link(self.gid, str(sub.parent), 'arthur')
        self.assertEqual([e['name'] for e in gf.remove(self.gid, inner, 'arthur')['files']], ['top.md', 'sub/in.md'])

    def test_protected_areas_are_refused(self):
        home = os.path.expanduser('~')
        for p in (os.path.join(self.tmp, 'private'), os.path.join(self.tmp, 'private', 'goals'), self.tmp, home,
                  os.path.join(home, '.ssh'), '/', '/etc', os.path.join(self.tmp, 'my-vault')):
            self.assertIsNotNone(gf.refused(p), p)
            with self.assertRaises(cs.SettingsError):
                gf.link(self.gid, p, 'arthur')
        os.makedirs(os.path.join(self.tmp, 'docs'))
        self.assertIsNone(gf.refused(os.path.join(self.tmp, 'docs')))

    def test_hidden_home_and_replaced_links(self):
        home = Path(self.tmp, 'Home')
        hidden = home / '.new-login' / 'account'
        hidden.mkdir(parents=True)
        alias = Path(self.tmp, 'alias')
        alias.symlink_to(hidden)
        with patch.dict(os.environ, HOME=str(home)):
            for path in (alias, hidden, str(hidden).swapcase()):
                self.assertIn('hidden', gf.refused(str(path)))
            self.assertTrue(gf.refused(str(Path(self.tmp, 'PRIVATE'))))
        notes = home / 'notes'
        notes.mkdir()
        f = notes / 'a'
        f.write_text('hello')
        e = gf.link(self.gid, str(notes), 'owner')['files'][0]
        self.assertEqual(gf.read_original(self.gid, e['id'])['text'], 'hello')
        with patch.object(gf, 'manifest', return_value={'files': [e], 'links': []}):
            self.assertRaises(cs.SettingsError, gf.read_original, self.gid, e['id'])
        f.rename(notes / 'b')
        f.symlink_to(notes / 'b')
        self.assertRaises(cs.SettingsError, gf.read_original, self.gid, e['id'])
        notes.rename(home / 'other')
        notes.symlink_to(home / 'other')
        (notes / 'a').replace(notes / 'old')
        (notes / 'a').write_text('outside')
        self.assertRaises(cs.SettingsError, gf.read_original, self.gid, e['id'])

    def test_limits_and_summaries_by_hash(self):
        for i in range(60):
            gf.add(self.gid, f'f{i}.txt', f'file {i}'.encode(), 'arthur', 'a fairly long one-line description of this file')
        goals.patch_settings(self.gid, {'limits': {'file_list': 500, 'summary': 100, 'per_talk': 1000}}, 'arthur', 'test')
        lst = gf.file_list(self.gid)
        self.assertLessEqual(goals.tokens(lst), 500)
        self.assertRegex(lst.splitlines()[-1], r'^… and \d+ more files$')
        asked = []
        n = gf.summarize(self.gid, ask=lambda p: asked.append(p) or 'word ' * 500)
        self.assertEqual((n, len(asked)), (60, 60))
        fid = gf.manifest(self.gid)['files'][0]['id']
        s = gf.summary(self.gid, fid)
        self.assertLessEqual(s['tokens'], 100)
        self.assertFalse(s['stale'])
        self.assertRaises(cs.SettingsError, gf.summary, self.gid, fid, loaded=990)
        self.assertEqual(gf.summarize(self.gid, ask=lambda p: asked.append(p) or 'x'), 0)
        ids = [e['id'] for e in gf.manifest(self.gid)['files']]
        self.assertEqual([e['id'] for e in gf.quest_files(self.gid, {'files': ids[:5]})], ids[:3])
        self.assertEqual(gf.quest_files(self.gid, {}), [])

    def test_pdf_becomes_text(self):
        if not shutil.which('pdftotext'):
            self.skipTest('poppler not installed')
        pdf = (b'%PDF-1.1\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj '
               b'3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 100]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj '
               b'4 0 obj<</Length 41>>stream\nBT /F1 12 Tf 10 50 Td (Hello PDF) Tj ET\nendstream endobj '
               b'5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj trailer<</Root 1 0 R>>\n%%EOF')
        e = gf.add(self.gid, 'x.pdf', pdf, 'arthur')
        self.assertIn('Hello PDF', gf.read_original(self.gid, e['id'])['text'])

    def test_vendor_boundary_for_builder_reviewer_and_pick(self):
        import quest_runner as qr
        goals.patch_settings(self.gid, {'vendors': ['codex']}, 'arthur', 'test')
        self.assertEqual(gf.vendor_allowed(self.gid, 'claude'), (False, 'goal_vendor_not_allowed'))
        self.assertEqual(gf.vendor_allowed(self.gid, 'Codex'), (True, None))
        task, cfg, st = {'id': 'q1', 'goal': self.gid}, {'ladder': {'vendors': ['claude', 'codex']}}, {'history': []}
        with patch.object(qr, '_crew_pick', return_value=('claude', 'sonnet')), patch.object(qr, '_ranked', return_value=[(0, 'gpt-x')]), \
                patch.object(qr, '_note_once') as note:
            self.assertEqual(qr._crew(task, cfg, st), ('codex', 'gpt-x'))
            self.assertIn('goal_vendor_not_allowed', note.call_args[0][2])
        with patch.object(qr, 'review_chain', side_effect=lambda impl, m, q, c: (None, [(v, 'no quota') for v in q if not q[v]])):
            st = {'history': [], 'built_by': ['codex', 'gpt-x'], 'source': 'adopted'}
            qr._reviewer(st, {'claude': True, 'codex': True}, task, cfg)
            self.assertIn('claude (goal_vendor_not_allowed)', st['history'][-1]['detail'])
        import decide
        os.makedirs(os.path.join(self.tmp, 'state'))
        with patch.object(decide, 'STATE', os.path.join(self.tmp, 'state')), patch.object(decide, '_pick', return_value={}) as p, \
                patch.object(decide, 'rjson', return_value={'agents': [{'agent': 'claude'}, {'agent': 'codex'}]}):
            decide.pick('chore', log=False, goal=self.gid)
            self.assertIn('claude', p.call_args[0][2])
            self.assertEqual(p.call_args[0][5]['skipped'], {'claude': 'goal_vendor_not_allowed'})

    def test_drive_copy_off_leaves_nothing(self):
        gf.add(self.gid, 'secret-plan.txt', b'x', 'arthur')
        other = goals.create('Share the cookbook', 'arthur')['id']
        goals.patch_settings(other, {'drive_copy': True}, 'arthur', 'test')
        text = gf.drive_text()
        self.assertIn('Share the cookbook', text)
        self.assertNotIn('Plan the trip', text)
        self.assertNotIn('secret-plan', text)
        goals.patch_settings(other, {'drive_copy': False}, 'arthur', 'test')
        self.assertEqual(gf.drive_text(), '')

    def test_api_add_list_summary_original_remove(self):
        import base64
        from avalon import api_tokens as tk, api_v1
        _api.switch_all()
        ctx = {'tokens': os.path.join(self.tmp, 'tokens.json')}
        self.enterContext(patch('time.time', return_value=1_000_000_000))
        secret = tk.create('t', ['goals:read', 'goals:write'], {'core': ['hub-web/']}, path=ctx['tokens'])[1]
        call = lambda m, p, b=None: api_v1.handle(m, f'/api/v1/goals/{self.gid}{p}', {'Authorization': f'Bearer {secret}'},
                                                  json.dumps(b).encode() if b is not None else b'', True, lambda: False, ctx)
        code, e = call('POST', '/files', {'name': 'n.txt', 'content_base64': base64.b64encode(b'note').decode()})
        self.assertEqual(code, 201)
        self.assertIn('n.txt', call('GET', '/files')[1]['list'])
        self.assertEqual(call('GET', f'/files/{e["id"]}/summary')[1]['summary'], '')
        self.assertEqual(call('GET', f'/files/{e["id"]}/original')[1]['text'], 'note')
        self.assertEqual(call('POST', '/files/link', {'path': os.path.join(self.tmp, 'docs')})[0], 403)
        self.assertEqual(call('DELETE', f'/files/{e["id"]}')[1]['files'], [])
        self.assertEqual(call('GET', '/files/nope/original')[0], 404)


if __name__ == '__main__':
    unittest.main()

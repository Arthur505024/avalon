"""avalon update: releases come from a faked GitHub response (no network); update/rollback in a temp install."""
import _util  # noqa: F401  replaces HOME first
import contextlib, io, json, os, subprocess, tempfile, unittest
from unittest.mock import patch

import avalon_update as au

ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
       'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout.strip()


def fake_github(releases=(), tags=()):
    calls = []
    def fetch(url):
        calls.append(url)
        return [dict(r) for r in (releases if '/releases' in url else tags)]
    fetch.calls = calls
    return fetch


REL = [{'tag_name': 'v0.2.0', 'name': 'v0.2.0', 'body': 'new board column'},
       {'tag_name': 'v0.1.1', 'name': 'v0.1.1', 'body': 'fix a crash'},
       {'tag_name': 'v0.3.0-rc1', 'name': 'rc', 'body': '', 'prerelease': True},
       {'tag_name': 'v0.9.0', 'name': 'draft', 'body': '', 'draft': True},
       {'tag_name': 'v0.1.0', 'name': 'v0.1.0', 'body': 'first'}]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, 'origin')
        os.makedirs(self.origin)
        sh(self.origin, 'git', 'init', '-q', '-b', 'main')
        for tag in ('v0.1.0', 'v0.1.1', 'v0.2.0'):
            with open(os.path.join(self.origin, 'VERSION'), 'w') as f:
                f.write(tag)
            sh(self.origin, 'git', 'add', 'VERSION')
            sh(self.origin, 'git', 'commit', '-qm', tag)
            sh(self.origin, 'git', 'tag', tag)
        self.core = os.path.join(self.tmp, 'core')
        sh(self.tmp, 'git', 'clone', '-q', self.origin, self.core)
        sh(self.core, 'git', 'reset', '-q', '--hard', 'v0.1.0')    # on branch main, tracking origin/main
        self.config = os.path.join(self.tmp, 'update.json')
        os.environ['AVALON_GITHUB_REPO'] = 'example/avalon'
        self.addCleanup(os.environ.pop, 'AVALON_GITHUB_REPO', None)

    def version(self):
        with open(os.path.join(self.core, 'VERSION')) as f:
            return f.read()

    def run_main(self, argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = au.main(argv, core=self.core, config=self.config, **kw)
        return rc, out.getvalue()


class CheckTest(Base):
    def test_check_lists_newer_published_releases_only(self):
        fetch = fake_github(REL)
        rc, out = self.run_main(['--check'], fetch=fetch)
        self.assertEqual((rc, 'you have v0.1.0; newer: v0.2.0, v0.1.1' in out, 'new board column' in out), (0, True, True))
        self.assertTrue('rc1' not in out and 'v0.9.0' not in out)
        self.assertEqual(self.version(), 'v0.1.0')    # --check changes nothing
        self.assertTrue(all(u.startswith('https://api.github.com/repos/example/avalon/') for u in fetch.calls))

    def test_tags_only_without_any_release(self):
        for rel, tags in (([], [{'name': 'v0.1.0'}, {'name': 'nightly'}]),     # no releases: tags are read
                          ([{'tag_name': 'v0.2.0', 'prerelease': True}], [{'name': 'v0.2.0'}])):    # pre-release only
            rc, out = self.run_main(['--check'], fetch=fake_github(rel, tags))
            self.assertEqual((rc, out.strip()), (0, 'up to date (v0.1.0)'))

    def test_offline_changes_nothing(self):
        def offline(url):
            raise OSError('no route')
        rc, out = self.run_main(['--check'], fetch=offline)
        self.assertEqual((rc, 'nothing changed' in out), (1, True))

    def test_slug_from_github_origin(self):
        os.environ.pop('AVALON_GITHUB_REPO')
        sh(self.core, 'git', 'remote', 'set-url', 'origin', 'git@github.com:someone/avalon.git')
        self.assertEqual(au.repo_slug(self.core), 'someone/avalon')


class UpdateTest(Base):
    ok = staticmethod(lambda core: (True, 'fake ok'))
    bad = staticmethod(lambda core: (False, 'fake health failed'))

    def test_update_switches_to_newest(self):
        rc, out = self.run_main(['--yes'], fetch=fake_github(REL), doctor=self.ok, health=self.ok)
        self.assertEqual(rc, 0)
        self.assertEqual(self.version(), 'v0.2.0')
        self.assertIn('switched v0.1.0 -> v0.2.0', out)
        self.assertEqual(sh(self.core, 'git', 'branch', '--show-current'), 'main')
        sh(self.core, 'git', 'pull', '-q', '--ff-only')    # what re-running install.sh does

    def test_one_update_at_a_time_and_stale_target_skipped(self):
        inner = []
        def health(core):    # a second update while this one is checking: refused, not interleaved
            inner.append(au.update(core, 'v0.2.0', say=lambda m: inner.append(m), doctor=self.ok, health=self.ok))
            return False, 'fake health failed'
        self.assertFalse(au.update(self.core, 'v0.1.1', say=lambda m: None, doctor=self.ok, health=health))
        self.assertEqual((inner, self.version()), (['another avalon update is running; nothing changed', False], 'v0.1.0'))
        self.assertTrue(au.update(self.core, 'v0.2.0', say=lambda m: None, doctor=self.ok, health=self.ok))
        self.assertTrue(au.update(self.core, 'v0.1.1', say=lambda m: None, doctor=self.ok, health=self.bad))
        self.assertEqual(self.version(), 'v0.2.0')    # an older queued target does not undo the newer update

    def test_failed_health_rolls_back(self):
        before = sh(self.core, 'git', 'rev-parse', 'HEAD')
        seen = []
        def health(core):
            seen.append(open(os.path.join(core, 'VERSION')).read())    # the check ran against the new version
            return False, 'fake health failed'
        rc, out = self.run_main(['--yes', '--to', 'v0.2.0'], fetch=fake_github(REL), doctor=self.ok, health=health)
        self.assertEqual((rc, seen), (1, ['v0.2.0']))
        self.assertEqual(self.version(), 'v0.1.0')
        self.assertEqual(sh(self.core, 'git', 'rev-parse', 'HEAD'), before)
        self.assertIn('still on v0.1.0', out)    # it was never switched: the check runs in a folder of its own
        self.assertEqual(os.listdir(os.path.join(self.core, '.git', 'worktrees')) if os.path.isdir(os.path.join(self.core, '.git', 'worktrees')) else [], [])

    def test_failed_doctor_rolls_back_to_branch(self):
        rc, _ = self.run_main(['--yes'], fetch=fake_github(REL), doctor=self.bad, health=self.ok)
        self.assertEqual(rc, 1)
        self.assertEqual((self.version(), sh(self.core, 'git', 'branch', '--show-current')), ('v0.1.0', 'main'))

    def write_server(self, body):
        os.makedirs(os.path.join(self.core, 'hub-web'))
        with open(os.path.join(self.core, 'hub-web', 'server.py'), 'w') as f:
            f.write(body)

    def test_health_starts_new_site_on_spare_port(self):
        self.write_server('import http.server as h, os\n'
                          'class H(h.BaseHTTPRequestHandler):\n'
                          '    def do_GET(self): self.send_response(401); self.end_headers()\n'
                          "h.HTTPServer(('127.0.0.1', int(os.environ['HUB_WEB_PORT'])), H).serve_forever()\n")
        ok, msg = au.health_check(self.core)
        self.assertTrue(ok, msg)
        self.assertIn('401 on a spare port', msg)

    def test_health_fails_when_new_site_does_not_start(self):
        self.write_server('raise SystemExit(3)\n')    # also: not the port of a running (old) site
        self.assertEqual(au.health_check(self.core), (False, 'health: new site exited with 3 before answering'))

    def test_auto_patch_is_opt_in_and_patch_only(self):
        fetch = fake_github(REL)
        rc, out = self.run_main(['--auto'], fetch=fetch, doctor=self.ok, health=self.ok)
        self.assertEqual((rc, self.version(), fetch.calls), (0, 'v0.1.0', []))    # off by default: not even a check
        self.run_main(['--auto-patch', 'on'])
        with open(self.config) as f:
            self.assertEqual(json.load(f), {'auto_patch': True})
        rc, out = self.run_main(['--auto'], fetch=fetch, doctor=self.ok, health=self.ok)
        self.assertEqual((rc, self.version()), (0, 'v0.1.1'))    # not the minor release v0.2.0

    def test_bin_avalon_routes_update(self):
        p = subprocess.run([os.path.join(_util.CORE, 'bin', 'avalon'), 'update', '--help'], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        self.assertIn('avalon update', p.stdout)


if __name__ == '__main__':
    unittest.main()

import _util  # noqa: F401  (makes HOME a temporary folder)
import contextlib, importlib.util, io, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(_util.CORE, 'orchestration', 'sim'))
import host_coupling as hc
import paths

BOT, DOMAIN = 'Sample-Bot', 'example.org'     # made-up names: the real ones are in paths.py's host settings
SRV = '/' + 'srv/agents/core'


class HostCouplingTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        files = {
            'orchestration/a.py': (
                f'"""Docstring mentions {SRV}."""\n'
                'import subprocess\n'
                f"BASE = '{SRV}'          # comment about bwrap\n"
                "def f():\n"
                "    subprocess.run(['systemctl', '--user', 'restart', 'x.service'])\n"
                "    return open('/proc/loadavg').read(), '~" + "hub'\n"),
            'skills/s/run.sh': f'#!/bin/sh\n# {BOT} lives here\nsed -i "s/a/b/" f\ndate -d yesterday\nsed -i \'\' x\n',
            'hub-web/conf.json': f'{{"url": "https://hub.{DOMAIN}/"}}\n',
            'tests/notes.md': f'{BOT} and {SRV}\n',
            'orchestration/node_modules/skip.py': f"X = '{SRV}'\n",
        }
        for rel, body in files.items():
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w') as f:
                f.write(body)
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_TRADING_BOT': BOT.lower(), 'AVALON_ORIGIN': f'https://hub.{DOMAIN}'}))
        self.hits = hc.scan(self.root)

    def find(self, file, line, name):
        got = [h for h in self.hits if h['file'] == file and h['line'] == line and h['name'] == name]
        self.assertTrue(got, (file, line, name))
        return got[0]

    def test_classes_and_destinations(self):
        self.assertEqual(self.find('orchestration/a.py', 1, 'srv')['class'], 'comment')
        h = self.find('orchestration/a.py', 3, 'srv')
        self.assertEqual((h['class'], h['dest']), ('data', 'paths'))
        self.assertEqual(self.find('orchestration/a.py', 3, 'bubblewrap')['class'], 'comment')
        h = self.find('orchestration/a.py', 5, 'systemd')
        self.assertEqual((h['class'], h['dest']), ('live', 'os'))
        self.assertEqual(self.find('orchestration/a.py', 6, 'proc')['class'], 'live')
        self.assertEqual(self.find('orchestration/a.py', 6, 'account')['dest'], 'plugin')
        self.assertEqual(self.find('skills/s/run.sh', 2, 'bot')['class'], 'comment')
        self.assertEqual(self.find('skills/s/run.sh', 3, 'sed -i')['class'], 'live')
        self.find('skills/s/run.sh', 4, 'date -d')
        self.assertFalse([h for h in self.hits if h['file'] == 'skills/s/run.sh' and h['line'] == 5])  # the BSD form does not count
        self.assertEqual(self.find('hub-web/conf.json', 1, DOMAIN)['class'], 'data')
        self.assertEqual(self.find('tests/notes.md', 1, 'bot')['class'], 'comment')
        self.assertFalse([h for h in self.hits if 'node_modules' in h['file']])

    def test_names_that_are_not_set_give_no_rule(self):
        with mock.patch.dict(os.environ, {'AVALON_TRADING_BOT': '', 'AVALON_ORIGIN': ''}), \
                mock.patch.dict(paths.DEFAULTS, {'TRADING_BOT': '', 'ORIGIN': ''}):
            hits = hc.scan(self.root)
        self.assertEqual({h['category'] for h in self.hits} - {h['category'] for h in hits}, {'bot', 'domain'})
        self.assertEqual([h for h in self.hits if h['category'] not in ('bot', 'domain')], hits)

    def test_domain_of_the_site(self):
        for origin, want in (('https://site.example.org/x', ('example.org',)), ('https://example.org', ('example.org',)),
                             ('http://127.0.0.1:8790', ()), ('http://localhost:8790', ()), ('http://[::1]:8790', ()), ('', ())):
            with mock.patch.object(paths, 'get', return_value=origin):
                self.assertEqual(hc.site_domains(), want, origin)

    def test_this_host_finds_its_own_names(self):
        bot, origin = paths.DEFAULTS['TRADING_BOT'], paths.DEFAULTS['ORIGIN']
        if not (bot and origin):
            self.skipTest('no host settings (orchestration/paths_host.py) in this copy')
        with mock.patch.dict(os.environ, {'AVALON_TRADING_BOT': '', 'AVALON_ORIGIN': ''}):
            found = {c: rx for c, _, rx, _ in hc.rules() if c in ('bot', 'domain')}
        self.assertTrue(found['bot'].search(f'/x/{bot.upper()}/y'))
        self.assertTrue(found['domain'].search(origin))

    def test_summary_and_top(self):
        s = hc.summary(self.hits)
        self.assertEqual(s['total'], len(self.hits))
        self.assertEqual(sum(s['by_class'].values()), s['total'])
        t = hc.top(self.hits)
        self.assertTrue(t and all(h['class'] == 'live' for h in t))
        self.assertEqual(t[0]['name'], 'systemd')   # systemd comes before /proc and sed
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(hc.main(['--root', self.root, '--top', '3']), 0)
        self.assertIn('orchestration/a.py:5', out.getvalue())


class GuardNames(unittest.TestCase):
    """heal.py keeps every agent away from the protected service of this host; its name comes from paths.py only."""

    def heal(self, name):
        with mock.patch.dict(os.environ, {'AVALON_TRADING_BOT': ''}), mock.patch.dict(paths.DEFAULTS, {'TRADING_BOT': name}):
            spec = importlib.util.spec_from_file_location('heal_named', os.path.join(_util.CORE, 'orchestration', 'heal.py'))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        return mod

    def refused(self, name, word):
        h = self.heal(name)
        added = {'a.py': {'added': 1, 'deleted': 0, 'lines_added': [f'x = "{word}"'], 'lines_deleted': []}}
        return [bool(h.forbidden_path(p)) for p in (f'{word}/run.py', f'/srv/{word.upper()}/a', f'status/{word}.md')] + [bool(h.forbidden_added(added))]

    def test_with_a_name(self):
        self.assertEqual(self.refused('sample-bot', 'sample-bot'), [True] * 4)
        self.assertEqual(self.refused('sample-bot', 'sampleXbot'), [False] * 4)      # the name is text, not a pattern

    def test_without_a_name_only_the_name_is_free(self):
        self.assertEqual(self.refused('', 'sample-bot'), [False] * 4)
        h = self.heal('')
        for p in ('trading/run.py', 'policies/a.md', 'skills/vault/x', 'orchestration/secretscan.py'):
            self.assertTrue(h.forbidden_path(p), p)

    def test_this_host(self):
        name = paths.DEFAULTS['TRADING_BOT']
        if not name:
            self.skipTest('no host settings (orchestration/paths_host.py) in this copy')
        self.assertEqual(self.refused(name, name), [True] * 4)


if __name__ == '__main__':
    unittest.main()

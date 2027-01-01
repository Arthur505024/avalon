"""install.sh run a second time without options: it updates the install that is there, with its folder, state and port."""
import _util  # noqa: F401
import json, os, plistlib, re, shlex, subprocess, unittest

import test_install_script
UNIT = {'Linux': '.config/systemd/user/avalon-site.service', 'Darwin': 'Library/LaunchAgents/dev.avalon.site.plist'}


class SecondRun(unittest.TestCase):
    _t = test_install_script.InstallScript
    setUp, repo, run_raw, calls, files, plists = _t.setUp, _t.repo, _t.run_raw, _t.calls, _t.files, _t.plists

    def test_finds_folder_state_and_port_again(self):
        for system, unit in UNIT.items():
            with self.subTest(system=system):
                d = os.path.join(self.home, system, "R&D it's \"q\"")
                conf = os.path.join(self.home, '.config/avalon/paths.json')
                if os.path.exists(conf):
                    os.remove(conf)
                r = self.run_raw('--dir', d, '--port', '8791', system=system)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(conf) as f:
                    known = json.load(f)
                with open(os.path.join(self.home, unit)) as f:
                    before = f.read()
                if system == 'Linux':                              # systemd refuses quotes in the path of the program itself
                    line = [l for l in before.splitlines() if l.startswith('ExecStart=')][0]
                    self.assertEqual(shlex.split(line[len('ExecStart='):]), ['/usr/bin/env', d + '/venv/bin/python3', d + '/core/hub-web/server.py'])
                    self.assertIn(f'WorkingDirectory={d}/core\n', before)
                again = self.run_raw(system=system)
                self.assertEqual(again.returncode, 0, again.stderr)
                with open(os.path.join(self.home, unit)) as f:
                    self.assertEqual(f.read(), before)             # was: new code in ~/.local/share/avalon on port 8790
                self.assertFalse(os.path.exists(os.path.join(self.home, '.local/share/avalon')))
                self.assertIn(known['STATE'] + '/local-token', again.stdout)
                self.assertNotIn('+ write', again.stdout)

    def test_port_of_an_install_without_services_is_found_again(self):
        self.assertEqual(self.run_raw('--no-services', '--port', '8791').returncode, 0)
        for system in UNIT:                                        # services work here, but nobody asked for them
            r = self.run_raw(system=system)
            self.assertIn('port: 8791', r.stdout)
            self.assertNotRegex(self.calls(), 'enable|bootstrap')
            self.assertIn('.config/avalon/site-port', self.files())
        self.run_raw('--services')
        self.assertIn('enable --now', self.calls())

    def test_same_folder_written_another_way_is_the_same_install(self):
        first, link = os.path.join(self.home, 'one'), os.path.join(self.home, 'link')
        self.assertEqual(self.run_raw('--dir', first).returncode, 0)
        os.symlink(first, link)
        for name in (first + '/', link):
            r = self.run_raw('--dir', name)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn('+ write', r.stdout)

    def test_another_folder_stops_before_changing_anything(self):
        first = os.path.join(self.home, 'one')
        self.assertEqual(self.run_raw('--dir', first).returncode, 0)
        before = self.files()
        r = self.run_raw('--dir', os.path.join(self.home, 'two'))
        self.assertEqual((r.returncode, self.files()), (1, before))
        self.assertIn(f'already set up in {first}', r.stderr)
        self.assertIn('without --dir', r.stderr)

    def test_broken_paths_file_stops(self):
        self.assertEqual(self.run_raw('--dir', os.path.join(self.home, 'one')).returncode, 0)
        with open(os.path.join(self.home, '.config/avalon/paths.json'), 'a') as f:
            f.write(',')
        before = self.files()
        r = self.run_raw()
        self.assertEqual((r.returncode, self.files()), (1, before))
        self.assertIn('paths.json cannot be read', r.stderr)


# launchd as it behaves: bootout returns before the service is gone. It is known for GONE_AFTER more calls of print, and refused while it is known.
# The first REFUSE bootstraps of each service fail too. sleep only counts
LAUNCHD = r'''
echo "launchctl $*" >> "LOG"
job="${2##*/}"; [ "$1" != bootstrap ] || { job="${3##*/}"; job="${job%.plist}"; }
S="STATE/$job"; add() { echo x >> "$1"; [ "$(grep -c x "$1")" -le "$2" ]; }
case "$1" in
  print) [ -e "$S.loaded" ] || exit 113
         [ ! -e "$S.leaving" ] || add "$S.prints" GONE_AFTER || { rm -f "$S.loaded" "$S.leaving" "$S.prints"; exit 113; } ;;
  bootout) [ -e "$S.loaded" ] || { echo "Boot-out failed: 3: No such process" >&2; exit 3; }; : > "$S.leaving" ;;
  bootstrap) if [ -e "$S.loaded" ] || add "$S.refused" REFUSE; then
           echo "Bootstrap failed: 5: Input/output error" >&2; echo "Try again as another user." >&2; exit 5; fi
         : > "$S.loaded" ;;
esac'''
SERVICES = ('scheduler', 'usage', 'quest-events', 'site')


class MacServices(unittest.TestCase):
    _t = test_install_script.InstallScript
    setUp, repo, run_raw, calls, files, plists = _t.setUp, _t.repo, _t.run_raw, _t.calls, _t.files, _t.plists

    def launchd(self, gone_after=0, refuse=0):
        self.state = os.path.join(self.tmp, 'launchd')
        os.makedirs(self.state, exist_ok=True)
        for f in os.listdir(self.state):
            if f.endswith('.refused'):
                os.remove(os.path.join(self.state, f))
        body = LAUNCHD.replace('LOG', self.log).replace('STATE', self.state).replace('GONE_AFTER', str(gone_after)).replace('REFUSE', str(refuse))
        test_install_script._stub(self.bin, 'launchctl', body)
        test_install_script._stub(self.bin, 'sleep', f'echo "sleep $*" >> "{self.log}"')

    def loaded(self):
        return sorted(f[len('dev.avalon.'):-len('.loaded')] for f in os.listdir(self.state)
                      if f.endswith('.loaded') and not os.path.exists(os.path.join(self.state, f[:-len('loaded')] + 'leaving')))

    def install(self, *args, **env):
        if os.path.exists(self.log):
            os.remove(self.log)
        r = self.run_raw(*args, system='Darwin', **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_services_come_back_after_a_change(self):
        self.launchd()
        self.install()
        self.assertEqual(self.loaded(), sorted(SERVICES))
        self.launchd(gone_after=2, refuse=1)
        out = self.install('--port', '8791')
        self.assertEqual(self.loaded(), sorted(SERVICES), out)
        self.assertNotIn('! launchd did not take', out)
        self.assertFalse(os.path.exists(os.path.join(self.home, '.config/avalon/site-port')))
        calls = self.calls()
        for name in SERVICES:
            self.assertEqual(len(re.findall(rf'bootstrap .*/dev.avalon.{name}.plist', calls)), 2)
        self.assertEqual(calls.count('sleep 1\n'), 4 * 3)            # two while it is still known, one between the tries

    def test_launchd_that_always_refuses(self):
        self.launchd(refuse=99)
        out = self.install()
        self.assertEqual(self.loaded(), [])
        for name in SERVICES:
            said = f'! launchd did not take dev.avalon.{name}. launchctl said: Bootstrap failed: 5: Input/output error Try again as another user.'
            self.assertIn(said, out)
            self.assertEqual(len(re.findall(rf'bootstrap .*/dev.avalon.{name}.plist', self.calls())), 3)
        self.assertIn('scheduler.py tick; sleep 60', out)             # as before: exit 0, and how to start by hand
        self.assertIn('.config/avalon/site-port', self.files())

    def test_the_wait_for_the_old_service_ends(self):
        self.launchd()
        self.install()
        self.launchd(gone_after=10 ** 6)
        out = self.install('--port', '8791')
        self.assertNotIn('= running', out)                            # it still runs with the old settings
        self.assertEqual(out.count('! launchd did not take'), 4)
        self.assertEqual(self.calls().count('sleep 1\n'), 4 * (10 + 2))
        self.launchd()
        out = self.install()                                          # the files are right, but launchd still has the old settings
        self.assertNotIn('+ write', out)
        self.assertEqual((self.calls().count('launchctl bootout'), self.loaded()), (4, sorted(SERVICES)))
        self.assertEqual([self.install().count('= running'), self.calls().count('launchctl bootout')], [4, 0])

    def test_a_run_cut_off_after_the_plist_was_written(self):
        self.launchd()
        self.install()
        stub = os.path.join(self.bin, 'launchctl')
        with open(stub) as f:
            works = f.read()
        test_install_script._stub(self.bin, 'launchctl', '[ "$1 ${2##*/}" != "bootout dev.avalon.scheduler" ] || { kill -9 $PPID; exit 1; }\n' + works)
        r = self.run_raw('--port', '8791', system='Darwin')
        self.assertEqual((r.returncode, self.plists()['scheduler']['HUB_WEB_PORT']), (-9, '8791'), r.stdout + r.stderr)
        self.launchd()
        out = self.install('--port', '8791')
        self.assertIn('dev.avalon.scheduler.plist\n+ launchctl bootout', out)
        self.assertRegex(out, '= unchanged .*dev.avalon.scheduler.plist')
        for name in SERVICES:
            self.assertRegex(self.calls(), rf'bootout .*/dev.avalon.{name}\n(.*\n)+?.*bootstrap .*/dev.avalon.{name}.plist')
        self.assertEqual(self.loaded(), sorted(SERVICES))
        self.assertEqual([f for f in self.files() if 'restart-' in f], [])

    def test_calls_inside_this_mac_do_not_go_to_the_proxy(self):
        self.launchd()
        ask = 'import urllib.request as u; print(*(bool(u.proxy_bypass_environment(h)) for h in ("127.0.0.1:8790", "localhost:8790", "example.invalid")))'
        proxy = 'http://proxy.example.invalid:1'
        local = '127.0.0.1,localhost'
        for more, want in (({}, {'NO_PROXY': local}), ({'NO_PROXY': 'a.invalid, localhost,'}, {'NO_PROXY': 'a.invalid,localhost,127.0.0.1'}),
                           ({'no_proxy': 'b.invalid'}, {'no_proxy': 'b.invalid,' + local}), ({'NO_PROXY': '*'}, {'NO_PROXY': '*'})):
            with self.subTest(more=more):
                for f in self.files():
                    if f.endswith('.plist'):
                        os.remove(os.path.join(self.home, f))
                out = self.install(HTTP_PROXY=proxy, **more)
                self.assertEqual('= 127.0.0.1 and localhost added' in out, more != want)
                for name in ('scheduler', 'usage', 'site'):
                    env = self.plists()[name]
                    self.assertEqual({k: v for k, v in env.items() if k.lower() == 'no_proxy'}, want)
                    r = subprocess.run(['python3', '-c', ask], env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(r.stdout.split(), ['True', 'True', str(want == {'NO_PROXY': '*'})], r.stderr)
                self.assertNotIn('+ write', self.install())           # from a terminal without a proxy: nothing changes

    def test_proxy_and_certificate_settings_reach_the_services(self):
        self.launchd()
        plain = self.install()
        before = self.plists()
        self.assertNotRegex(plain, '(?i)proxy|certificate')
        self.assertEqual([set(e) - {'HUB_WEB_PORT', 'PATH', 'AVALON_AUTOMATION'} for e in before.values()], [set()] * 4)
        cert = os.path.join(self.tmp, 'R&D <ca> \u00e9.pem')
        open(cert, 'w').close()
        net = {'HTTPS_PROXY': 'http://hidden-word.example.invalid:1/?a=1&b=<2>', 'HTTP_PROXY': 'http://hidden-word:2', 'ALL_PROXY': 'socks5://hidden-word:3',
               'NO_PROXY': '127.0.0.1,localhost,.hidden-word', 'NODE_EXTRA_CA_CERTS': cert, 'SSL_CERT_FILE': cert, 'REQUESTS_CA_BUNDLE': cert,
               'CLAUDE_CODE_CERT_STORE': 'system,bundled'}
        net.update({k.lower(): v + '0' for k, v in net.items() if k.endswith('PROXY')})
        dry = self.install('--dry-run', **net)
        self.assertEqual((self.plists(), self.calls()), (before, ''))
        out = self.install(**net)
        for text in (dry, out):
            self.assertIn('= proxy and certificate settings of this terminal, given to the scheduler, usage and site services: '
                          'HTTPS_PROXY, HTTP_PROXY, ALL_PROXY, NO_PROXY, https_proxy, http_proxy, all_proxy, no_proxy, '
                          'NODE_EXTRA_CA_CERTS, SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CLAUDE_CODE_CERT_STORE\n', text)
            self.assertNotRegex(text, 'hidden-word|R&D|system,bundled')
        self.assertEqual(self.plists(), {n: {**e, **(net if n != 'quest-events' else {})} for n, e in before.items()})
        for name in SERVICES:
            self.assertEqual(os.stat(os.path.join(self.home, f'Library/LaunchAgents/dev.avalon.{name}.plist')).st_mode & 0o777, 0o600)
        self.assertNotIn('+ write', self.install(**net))              # nothing changed: no service is restarted for it

        out = self.install(HTTP_PROXY='', https_proxy='http://other.example.invalid:9')      # another terminal: one is new, the others are missing
        kept = [n for n in net if n != 'https_proxy']
        said = [l for l in out.splitlines() if l.startswith('= kept from the earlier install')]
        self.assertEqual((len(said), set(said[0].split(': ')[1].split(', '))), (1, set(kept)))
        self.assertEqual(self.plists()['site'], {**before['site'], **net, 'https_proxy': 'http://other.example.invalid:9'})
        self.assertNotIn('hidden-word', out)

    def test_what_is_not_given_to_the_services(self):
        self.launchd()
        self.install()
        before = self.plists()
        out = self.install(HTTPS_PROXY='http://' + 'me:hidden-word' + '@proxy.example.invalid:1', all_proxy='hidden-word@proxy.example.invalid', SSL_CERT_FILE='/hidden-word.pem',
                           NODE_EXTRA_CA_CERTS='', HTTP_PROXY='http://hidden-word\n<key>')
        self.assertEqual(self.plists(), before)
        self.assertNotIn('+ write', out)
        for line in ('it has a user name or password in it: HTTPS_PROXY, all_proxy', 'the file does not exist: SSL_CERT_FILE',
                     'it has characters that a plist cannot hold: HTTP_PROXY'):
            self.assertEqual(out.count(f'! not given to the services, {line}\n'), 1, out)
        self.assertNotIn('hidden-word', out)

    def test_an_address_put_in_by_hand_is_kept_for_the_owner_only(self):
        self.launchd()
        self.install()
        plist = os.path.join(self.home, 'Library/LaunchAgents/dev.avalon.scheduler.plist')
        with open(plist, 'rb') as f:
            data = plistlib.load(f)
        gone, there = os.path.join(self.tmp, 'gone.pem'), os.path.join(self.tmp, 'there.pem')
        open(there, 'w').close()
        value = 'http://' + 'me:hidden-word' + '@proxy.example.invalid:1'
        data['EnvironmentVariables'].update(HTTPS_PROXY=value, SSL_CERT_FILE=gone, REQUESTS_CA_BUNDLE=there)
        for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
            with open(plist, 'wb') as f:
                plistlib.dump(data, f, fmt=fmt)
            os.chmod(plist, 0o644)
            out = self.install(REQUESTS_CA_BUNDLE=gone)               # what this terminal has cannot be used: the earlier one stays
            env = self.plists()
            self.assertEqual([env['scheduler'].get(k) for k in ('HTTPS_PROXY', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE')], [value, gone, there])
            self.assertNotIn('HTTPS_PROXY', env['usage'])
            self.assertIn('no value to give: HTTPS_PROXY, SSL_CERT_FILE, REQUESTS_CA_BUNDLE\n', out)
            self.assertIn('the file does not exist: REQUESTS_CA_BUNDLE\n', out)
            self.assertIn('! kept from the earlier install, but the file is not there now: SSL_CERT_FILE\n', out)
            self.assertNotIn('hidden-word', out)
            self.assertEqual(os.stat(plist).st_mode & 0o777, 0o600)
        os.chmod(plist, 0o644)                                        # the same text, written by an earlier version
        self.assertIn(f'= unchanged {plist}', self.install())
        self.assertEqual(os.stat(plist).st_mode & 0o777, 0o600)
        with open(plist, 'w') as f:
            f.write('<plist')
        self.assertIn('no earlier settings were kept from it: dev.avalon.scheduler.plist\n', self.install())
        self.assertEqual(set(self.plists()['scheduler']), {'HUB_WEB_PORT', 'PATH'})

    def test_a_password_put_in_by_hand_is_not_lost_to_the_plain_address_of_the_terminal(self):
        self.launchd()
        plain, value = 'http://proxy.example.invalid:1', 'http://' + 'me:hidden-word' + '@proxy.example.invalid:1'
        self.install(HTTPS_PROXY=plain)
        plist = os.path.join(self.home, 'Library/LaunchAgents/dev.avalon.site.plist')
        with open(plist, 'rb') as f:
            data = plistlib.load(f)
        data['EnvironmentVariables']['HTTPS_PROXY'] = value
        with open(plist, 'wb') as f:
            plistlib.dump(data, f)
        out = self.install(HTTPS_PROXY=plain, HTTP_PROXY=plain)
        env = self.plists()
        self.assertEqual([env[n]['HTTPS_PROXY'] for n in ('scheduler', 'usage', 'site')], [plain, plain, value])
        self.assertEqual(env['site']['HTTP_PROXY'], plain)
        self.assertIn('you put it in by hand, with a user name or password in it: HTTPS_PROXY\n', out)
        self.assertNotIn('hidden-word', out)

    def test_the_port_is_found_in_a_plist_that_was_changed_by_hand(self):
        """PlistBuddy writes one line for each key, plutil and defaults can write the binary form."""
        self.launchd()
        self.install('--port', '8791')
        plist = os.path.join(self.home, UNIT['Darwin'])
        with open(plist, 'rb') as f:
            data = plistlib.load(f)
        for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
            with self.subTest(fmt=fmt):
                with open(plist, 'wb') as f:
                    plistlib.dump(data, f, fmt=fmt)
                self.assertIn('port: 8791\n', self.install())
                self.assertEqual(self.plists()['site']['HUB_WEB_PORT'], '8791')

    def test_the_documented_way_to_remove_a_setting(self):
        self.launchd()
        self.install(HTTP_PROXY='http://proxy.example.invalid:1')
        with open(os.path.join(test_install_script._util.CORE, 'docs/install.md'), encoding='utf-8') as f:
            doc = f.read().split('**To remove one,**')[1]
        rm, again = [l.strip() for l in doc.split('```')[1].splitlines()[1:3]]
        subprocess.run(['sh', '-c', rm], env={'HOME': self.home, 'PATH': os.environ['PATH']}, check=True)
        self.launchd(gone_after=2)
        out = self.install(*again.split('install.sh ')[1].split())
        self.assertNotIn('HTTP_PROXY', out)
        self.assertEqual({k for e in self.plists().values() for k in e}, {'HUB_WEB_PORT', 'PATH', 'AVALON_AUTOMATION'})
        self.assertEqual(self.loaded(), sorted(SERVICES))


if __name__ == '__main__':
    unittest.main()

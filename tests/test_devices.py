"""Device records of hub-web/server.py: parse_ua (User-Agent → kind / system / browser), device_key, note_device, devices_public.
State files always go to a temporary folder."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, stat, subprocess, tempfile, unittest
from unittest import mock

import avalon.devices as dev

UA = {
    'mac_safari': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15',
    'mac_chrome': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'mac_firefox': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:133.0) Gecko/20100101 Firefox/133.0',
    'iphone_safari': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1',
    'iphone_homescreen': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
    'iphone_chrome': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1',
    'iphone_edge': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 EdgiOS/131.2903.68 Mobile/15E148 Safari/605.1.15',
    'iphone_firefox': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) FxiOS/133.0 Mobile/15E148 Safari/605.1.15',
    'ipad_old': 'Mozilla/5.0 (iPad; CPU OS 12_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/12.1 Mobile/15E148 Safari/604.1',
    'android_chrome': 'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
    'android_tablet': 'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'android_samsung': 'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36',
    'win_chrome': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'win_edge': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0',
    'win_firefox': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0',
    'win_opera': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 OPR/115.0.0.0',
    'linux_firefox': 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0',
    'chromebook': 'Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'claude_desktop': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Claude/0.9.3 Chrome/130.0.0.0 Electron/33.0.0 Safari/537.36',
}


class TestParseUA(unittest.TestCase):
    def check(self, name, kind, os_, browser, touch=False):
        self.assertEqual(dev.parse_ua(UA[name], touch=touch), {'kind': kind, 'os': os_, 'browser': browser}, name)

    def test_mac(self):
        self.check('mac_safari', 'computer', 'macOS', 'Safari')
        self.check('mac_chrome', 'computer', 'macOS', 'Chrome')
        self.check('mac_firefox', 'computer', 'macOS', 'Firefox')

    def test_ipad_pretends_to_be_mac(self):
        self.check('mac_safari', 'tablet', 'iPadOS', 'Safari', touch=True)
        self.check('ipad_old', 'tablet', 'iPadOS', 'Safari')

    def test_iphone(self):
        self.check('iphone_safari', 'phone', 'iOS', 'Safari')
        self.check('iphone_homescreen', 'phone', 'iOS', 'Safari')
        self.check('iphone_chrome', 'phone', 'iOS', 'Chrome')
        self.check('iphone_edge', 'phone', 'iOS', 'Edge')
        self.check('iphone_firefox', 'phone', 'iOS', 'Firefox')

    def test_android(self):
        self.check('android_chrome', 'phone', 'Android', 'Chrome')
        self.check('android_tablet', 'tablet', 'Android', 'Chrome')
        self.check('android_samsung', 'phone', 'Android', 'Other')

    def test_windows_linux_chromeos(self):
        self.check('win_chrome', 'computer', 'Windows', 'Chrome')
        self.check('win_edge', 'computer', 'Windows', 'Edge')
        self.check('win_firefox', 'computer', 'Windows', 'Firefox')
        self.check('win_opera', 'computer', 'Windows', 'Other')
        self.check('linux_firefox', 'computer', 'Linux', 'Firefox')
        self.check('chromebook', 'computer', 'ChromeOS', 'Chrome')

    def test_claude_app(self):
        self.check('claude_desktop', 'computer', 'macOS', 'Claude app')

    def test_garbage(self):
        for ua in ('', None, 'curl/8.5.0', 'x' * 5000):
            d = dev.parse_ua(ua)
            self.assertEqual(set(d), {'kind', 'os', 'browser'})
            self.assertEqual(d['browser'], 'Other')

    def test_key(self):
        self.assertEqual(dev.device_key(dev.parse_ua(UA['mac_safari'])), 'macos-computer-safari')
        self.assertEqual(dev.device_key(dev.parse_ua(UA['claude_desktop'])), 'macos-computer-claude-app')


NODE = shutil.which('node') or next((p for p in (os.path.expanduser(_util.PATH_DEFAULTS['OWNER_HOME'] + '/.local/node/bin/node'), '/usr/bin/node') if os.path.exists(p)), None)


@unittest.skipUnless(NODE, 'node not installed')
class TestSameRulesInBrowser(unittest.TestCase):
    """uaDevice / devKey in index.src.html must give the same keys as parse_ua / device_key, or the page cannot recognise "This device"."""
    @_util.skipUnless('hub-web/index.src.html')
    def test_parity(self):
        src = open(f'{_util.CORE}/hub-web/index.src.html').read()
        fn = src[src.index('function uaDevice'):src.index('const HERE =')]
        table = open(f'{_util.CORE}/hub-web/i18n/index/strings.en.json', encoding='utf-8').read()   # the page reads its words from the English table
        js = 'const T = ' + table + ';\n' + fn + '\nconst U=' + json.dumps(UA) + ';const o={};for(const k in U){o[k]=[uaDevice(U[k],false),devKey(uaDevice(U[k],false)),devKey(uaDevice(U[k],true))]};console.log(JSON.stringify(o))'
        out = json.loads(subprocess.run([NODE, '-e', js], capture_output=True, text=True, timeout=20).stdout)
        for k, ua in UA.items():
            p = dev.parse_ua(ua)
            self.assertEqual(out[k], [p, dev.device_key(p), dev.device_key(dev.parse_ua(ua, touch=True))], k)


class TestDeviceStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for p in (mock.patch.object(dev, 'DEVICES_FILE', f'{self.tmp}/state/devices.json'), mock.patch.object(dev, '_dev_seen', {})):
            p.start()
            self.addCleanup(p.stop)

    def read(self):
        return json.load(open(dev.DEVICES_FILE))

    def test_only_coarse_fields_and_mode_600(self):
        k = dev.note_device(UA['iphone_homescreen'], 'v=1;app=1', now=1000)
        self.assertEqual(k, 'ios-phone-safari')
        rec = self.read()[k]
        self.assertEqual(set(rec), {'kind', 'os', 'browser', 'app', 'first_seen', 'last_seen'})
        self.assertTrue(rec['app'])
        self.assertNotIn('Mozilla', json.dumps(self.read()))
        self.assertEqual(stat.S_IMODE(os.stat(dev.DEVICES_FILE).st_mode), 0o600)
        self.assertEqual([f for f in os.listdir(os.path.dirname(dev.DEVICES_FILE)) if f.endswith('.tmp')], [])

    def test_touch_hint_makes_ipad(self):
        self.assertEqual(dev.note_device(UA['mac_safari'], 'v=1;touch=1', now=1000), 'ipados-tablet-safari')
        self.assertEqual(dev.note_device(UA['mac_safari'], 'v=1', now=1000), 'macos-computer-safari')

    def test_throttle_and_first_seen(self):
        dev.note_device(UA['win_chrome'], 'v=1', now=1000)
        dev.note_device(UA['win_chrome'], 'v=1', now=1030)        # within one minute: not written
        self.assertEqual(self.read()['windows-computer-chrome']['last_seen'], 1000)
        dev.note_device(UA['win_chrome'], 'v=1', now=1100)
        rec = self.read()['windows-computer-chrome']
        self.assertEqual((rec['first_seen'], rec['last_seen']), (1000, 1100))

    def test_public_sorted_recent_limited(self):
        now = 100 * 86400
        names = ['mac_safari', 'iphone_safari', 'win_chrome', 'android_chrome', 'linux_firefox', 'chromebook', 'win_edge']
        for i, n in enumerate(names):
            dev.note_device(UA[n], 'v=1', now=now - 1000 + i * 100)
        dev.note_device(UA['mac_firefox'], 'v=1', now=now - 40 * 86400)   # older than 30 days: not listed
        rows = dev.devices_public(now=now)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[0]['key'], 'windows-computer-edge')
        self.assertEqual([r['last_seen'] for r in rows], sorted((r['last_seen'] for r in rows), reverse=True))
        self.assertNotIn('macos-computer-firefox', [r['key'] for r in rows])

    def test_missing_or_bad_file(self):
        self.assertEqual(dev.devices_public(), [])
        os.makedirs(os.path.dirname(dev.DEVICES_FILE))
        open(dev.DEVICES_FILE, 'w').write('[1,2]')
        self.assertEqual(dev.devices_public(), [])
        dev.note_device(UA['mac_safari'], 'v=1', now=1000)
        self.assertIn('macos-computer-safari', self.read())


if __name__ == '__main__':
    unittest.main()

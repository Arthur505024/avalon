"""skills/browser/record-demo: a short scenario (2 s, the script's minimum) in demo mode writes one non-empty WebM per
viewport and reports no JS error or horizontal scroll. The length only sets how long each frame is held; every frame,
both viewports and the rules page are still played (12-11: was 5 s, cut to keep the suite fast)."""
import _util
import paths
import json
import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(_util.CORE, 'skills', 'browser', 'record-demo')
EBML = b'\x1a\x45\xdf\xa3'      # every WebM (Matroska) file starts with the EBML header; its DocType says webm


class RecordDemo(unittest.TestCase):
    def test_short_scenario_writes_video(self):
        if not os.path.isdir(os.path.join(paths.ROOT, 'tools', 'browser', 'ms-playwright')):
            self.skipTest('no browser on this host')
        out = tempfile.mkdtemp(prefix='record-demo-')
        self.addCleanup(shutil.rmtree, out, True)
        r = subprocess.run([SCRIPT, out, '2'], capture_output=True, text=True, timeout=150)
        res = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertTrue(res['ok'], res)
        self.assertEqual(r.returncode, 0)
        webms = [f for f in res['files'] if f.endswith('.webm')]
        self.assertEqual(len(webms), 2)
        self.assertEqual(sorted(os.path.basename(f) for f in webms), ['demo-1280x800.webm', 'demo-390x844.webm'])
        for f in webms:
            self.assertGreater(os.path.getsize(f), 0, f)
            with open(f, 'rb') as fh:
                head = fh.read(64)
            self.assertTrue(head.startswith(EBML) and b'webm' in head, f)


if __name__ == '__main__':
    unittest.main()

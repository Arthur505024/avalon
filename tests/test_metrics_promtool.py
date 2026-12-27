import _util  # noqa: F401  replaces HOME first
import shutil
import subprocess
import unittest

import server

ST = {
    'agents': [{'agent': 'a', 'connected': True, 'busy': {}, 'inbox': 0,
                'providers': [{'provider': 'p', 'logged_in': True, 'expires_ts': 1}]}],
    'usage': {'p1': {'five_hour': {'used_pct': 10, 'resets_at': 5}, 'checked_at': 1},
              'p2': {'seven_day': {'used_pct': 20, 'resets_at': 6}, 'checked_at': 2}},
    'services': [], 'issues': [],
}


class MetricsPromtoolTest(unittest.TestCase):
    def test_help_type_once_and_values_kept(self):
        out = server.metrics_text(ST)
        for kind in ('HELP', 'TYPE'):
            names = [l.split(' ')[2] for l in out.splitlines() if l.startswith('# %s ' % kind)]
            self.assertEqual(len(names), len(set(names)), kind)
        self.assertIn('hub_quota_used_ratio{provider="p1",account="p1",plan="unknown",window="five_hour"} 0.1\n', out)
        self.assertIn('hub_quota_used_ratio{provider="p2",account="p2",plan="unknown",window="seven_day"} 0.2\n', out)

    @unittest.skipUnless(shutil.which('promtool'), 'promtool is not installed; skipping promtool check metrics')
    def test_promtool_check_metrics(self):
        r = subprocess.run(['promtool', 'check', 'metrics'], input=server.metrics_text(ST),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main()

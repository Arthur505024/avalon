import unittest

from avalon.metrics import metrics_text


class MetricsTextTest(unittest.TestCase):
    def test_formats_agent_and_quota_samples(self):
        output = metrics_text({
            'agents': [{
                'agent': 'demo',
                'connected': True,
                'busy': {'provider-a': False},
                'inbox': 2,
                'providers': [],
            }],
            'usage': {'provider-a': {'five_hour': {'used_pct': 25}}},
            'services': [],
            'issues': [],
        })
        self.assertTrue(output.startswith(
            '# HELP hub_agent_connected Agent is reachable through Remote Control (1/0)\n'
            '# TYPE hub_agent_connected gauge\n'
            'hub_agent_connected{agent="demo"} 1\n'
        ))
        self.assertIn('hub_agent_busy{agent="demo",provider="provider-a"} 0\n', output)
        self.assertIn('hub_quota_used_ratio{provider="provider-a",account="provider-a",plan="unknown",window="five_hour"} 0.25\n', output)
        self.assertTrue(output.endswith('hub_issues 0\n'))

    def test_quota_series_for_every_vendor_window_and_labels(self):
        w = lambda pct, ts: {'used_pct': pct, 'resets_at': ts, 'checked_at': 50}
        output = metrics_text({
            'agents': [], 'services': [], 'issues': [],
            'usage': {},
            'quota_usage': {
                'claude': {'checked_at': 60, 'five_hour': w(10, 100), 'seven_day': w(20, 200), 'fable_week': w(30, 300)},
                'codex': {'checked_at': 60, 'five_hour': w(40, 400), 'seven_day': w(50, 500)},
                'grok': {'checked_at': 60, 'seven_day': w(60, 600)},
                'agclaude': {'checked_at': 60, 'five_hour': w(70, 700)},
                'gemini': {'checked_at': 60, 'five_hour': w(0, 800), 'seven_day': {'used_pct': None}},
            },
            'plan_labels': {'claude': {'account': 'claude', 'plan': 'Plan "A"'}, 'codex': {'account': 'codex', 'plan': 'Plus'}},
        })
        self.assertIn('hub_quota_used_ratio{provider="claude",account="claude",plan="Plan \\"A\\"",window="fable_week"} 0.3\n', output)
        self.assertIn('hub_quota_used_ratio{provider="codex",account="codex",plan="Plus",window="seven_day"} 0.5\n', output)
        self.assertIn('hub_quota_used_ratio{provider="grok",account="grok",plan="unknown",window="seven_day"} 0.6\n', output)
        self.assertIn('hub_quota_resets_timestamp_seconds{provider="agclaude",account="agclaude",plan="unknown",window="five_hour"} 700\n', output)
        self.assertIn('hub_quota_read_timestamp_seconds{provider="agclaude",account="agclaude",plan="unknown",window="five_hour"} 50\n', output)
        # 0% still gives a series; a window that cannot be read gives none (it is not 0)
        self.assertIn('provider="gemini",account="gemini",plan="unknown",window="five_hour"} 0.0\n', output)
        self.assertNotIn('provider="gemini",account="gemini",plan="unknown",window="seven_day"', output)
        self.assertNotIn('window="fable_week"} 0', output.replace('0.3', ''))

    def test_omits_unknown_values_and_keeps_zero_counts(self):
        lines = metrics_text({
            'agents': [{
                'agent': 'demo',
                'connected': False,
                'busy': {'provider-a': None},
                'inbox': 0,
                'providers': [{'provider': 'provider-a', 'logged_in': None}],
            }],
            'usage': {},
            'services': [],
            'issues': [],
        }).splitlines()
        self.assertFalse(any(line.startswith('hub_agent_busy{') for line in lines))
        self.assertFalse(any(line.startswith('hub_agent_login_up{') for line in lines))
        self.assertIn('hub_agent_inbox_pending{agent="demo"} 0', lines)
        self.assertIn('hub_backlog_tasks{state="todo"} 0', lines)


class MetricQuotasTest(unittest.TestCase):
    def test_reads_codex_grok_agclaude_cache_and_skips_unreadable(self):
        import json, os, sys, tempfile
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'skills', 'dispatch'))
        import vendors
        with tempfile.TemporaryDirectory() as d:
            def put(n, o):
                with open(f'{d}/{n}', 'w') as f:
                    json.dump(o, f)
            put('codex.json', {'checked_at': 9, 'windows': [{'name': '5h', 'used_pct': 12.5, 'resets_at': 100}, {'name': 'week', 'used_pct': None}]})
            put('grok.json', {'checked_at': 9, 'windows': [{'name': 'week', 'used_pct': 3, 'resets_at': 200}]})
            put('antigravity.json', {'checked_at': 9, 'windows': [
                {'name': '5h', 'used_pct': 1, 'group': 'gemini'}, {'name': 'week (Claude/GPT via Antigravity)', 'used_pct': 44, 'resets_at': 300, 'group': 'other'}]})
            q = vendors.metric_quotas(d)
        self.assertEqual(q['codex'], {'five_hour': {'used_pct': 12.5, 'resets_at': 100, 'checked_at': 9}})
        self.assertEqual(q['grok']['seven_day']['used_pct'], 3)
        self.assertEqual(list(q['agclaude']), ['seven_day'])
        self.assertEqual(q['agclaude']['seven_day']['used_pct'], 44)

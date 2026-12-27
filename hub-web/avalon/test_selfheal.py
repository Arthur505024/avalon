import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from avalon import selfheal


class SelfHealTests(unittest.TestCase):
    def setUp(self):
        self.unit = 'avalon-example.service'
        self.enterContext(patch.object(selfheal, 'HEAL_UNITS', [(self.unit, 'Example')]))
        self.enterContext(patch.dict(selfheal._heal, clear=True))
        self.enterContext(patch.dict(selfheal._heal_gaveup, clear=True))
        self.audit = self.enterContext(patch.object(selfheal, 'audit'))

    def test_restarts_after_each_gap_and_gives_up_at_limit(self):
        restarts = []

        def run(args, **kwargs):
            command = args[2]
            if command == 'restart':
                restarts.append(args[-1])
            return SimpleNamespace(stdout={'is-active': 'failed', 'is-enabled': 'enabled'}.get(command, ''),
                                   returncode=0)

        start = 10_000
        second = start + selfheal.HEAL_GAP[1]
        third = second + selfheal.HEAL_GAP[2]
        for now, expected in ((start, 1), (second - 1, 1), (second, 2), (third - 1, 2)):
            with self.subTest(now=now):
                selfheal.self_heal(now=now, run=run, wait=0)
                self.assertEqual(restarts, [self.unit] * expected)
                self.assertNotIn(self.unit, selfheal._heal_gaveup)

        selfheal.self_heal(now=third, run=run, wait=0)
        self.assertEqual(selfheal._heal_gaveup, {self.unit: 'Example'})
        selfheal.self_heal(now=third + 1, run=run, wait=0)
        self.assertEqual(restarts, [self.unit] * selfheal.HEAL_MAX)
        self.assertEqual(self.audit.call_count, selfheal.HEAL_MAX)

    def test_successful_restart_records_healing_and_invalidates_state(self):
        results = iter(('failed', 'enabled', '', 'active'))

        def run(args, **kwargs):
            return SimpleNamespace(stdout=next(results), returncode=0)

        with patch.object(selfheal, '_healed', []) as healed, patch.dict(selfheal._cache, t=42):
            selfheal.self_heal(now=10_000, run=run, wait=0)
            self.assertEqual(healed[0]['text'], 'Example had stopped; restarted it and it is running again')
            self.assertEqual(selfheal._cache['t'], 0)
        self.audit.assert_called_once_with(
            'avalon', 'self-heal', {'unit': self.unit, 'attempt': 1}, True,
            'Example was failed; restarted, running again',
        )

    def test_healed_recent_filters_and_sorts_events(self):
        events = [{'ts': 6399, 'text': 'old'}, {'ts': 6400, 'text': 'boundary'},
                  {'ts': 9999, 'text': 'recent'}]
        with (patch.object(selfheal, '_healed', events),
              patch.object(selfheal.time, 'time', return_value=10_000),
              patch.object(selfheal, 'open', side_effect=FileNotFoundError, create=True),
              patch.object(selfheal, 'read_json', return_value=None)):
            self.assertEqual(selfheal.healed_recent(hours=1), [events[2], events[1]])


class SelfHealIntegrationTests(unittest.TestCase):
    def run_probe(self, script):
        web = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                [sys.executable, '-c', script],
                cwd=web,
                env={'HOME': home, 'AVALON_CORE': str(web.parent), 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
                     'GIT_CONFIG_NOSYSTEM': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_incidents_state_without_server(self):
        result = self.run_probe("""
import json
import sys
from unittest.mock import patch
from avalon import selfheal

with patch('time.time', return_value=10_000):
    incidents = selfheal.incidents_state()
print(json.dumps({
    'incidents': incidents,
    'heal_loaded': 'heal' in sys.modules,
    'server_loaded': 'server' in sys.modules,
}))
""")
        self.assertIsInstance(result['incidents'], list)
        self.assertIs(result['heal_loaded'], True)
        self.assertIs(result['server_loaded'], False)

    def test_server_reexports_shared_objects(self):
        names = ('_sched', '_heal', '_heal_gaveup', '_healed', '_healed_lock',
                 '_healed_add', 'HEAL_UNITS', 'HEAL_MAX', 'HEAL_GAP', 'HEALING_LABEL',
                 'healed_recent', 'healing_now', 'incidents_state', '_unit_active',
                 'schedules', 'self_heal', 'audit')
        results = self.run_probe(f"""
import json
import server
from avalon import selfheal, util

results = {{name: getattr(server, name) is getattr(selfheal, name) for name in {names!r}}}
results['_cache'] = server._cache is selfheal._cache is util._state_cache
print(json.dumps(results))
""")
        for name in (*names, '_cache'):
            with self.subTest(name=name):
                self.assertIs(results[name], True)

"""Trace points: off, on without the package, on with it. When off or not installed, OpenTelemetry is never imported and nothing changes."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import builtins, importlib.util, json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import observability as obs
import quest_runner as qr

REAL_IMPORT = builtins.__import__
HAVE_SDK = importlib.util.find_spec('opentelemetry') is not None and importlib.util.find_spec('opentelemetry.sdk') is not None


class Base(unittest.TestCase):
    def setUp(self):
        obs._SDK.clear()
        self.tmp = tempfile.mkdtemp()
        self.cfg = os.path.join(self.tmp, 'observability.json')
        mock.patch.object(obs, 'CONFIG', self.cfg).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(obs._SDK.clear)
        self.imported = []
        with_marker = os.path.join(os.path.expanduser(paths.DEFAULTS['STATE']), obs.MARKER)
        if os.path.exists(with_marker):
            os.remove(with_marker)

    def conf(self, **kw):
        with open(self.cfg, 'w') as f:
            json.dump(dict({'endpoint': 'http://127.0.0.1:9/v1/traces', 'timeout_s': 1, 'venv': self.tmp}, **kw), f)

    def block_otel(self, fail=False):
        """Record imports of opentelemetry; with fail=True they fail, as if it were not installed."""
        def imp(name, *a, **k):
            if name.startswith('opentelemetry'):
                self.imported.append(name)
                if fail:
                    raise ImportError(f'No module named {name!r}')
            return REAL_IMPORT(name, *a, **k)
        mock.patch('builtins.__import__', imp).start()

    def run_card(self):
        st = {'id': 'q1', 'started': 1_800_000_000, 'step': 'build', 'round': 1, 'grade': 'simple'}
        obs.begin(st)
        obs.step(st, {'step': 'build', 'round': 1, 'actor': 'claude', 'started': 1_800_000_000, 'ended': 1_800_000_060,
                      'seconds': 60, 'outcome': 'ok'})
        st['ledger'] = {'equiv_usd_total': 0.5, 'steps': [{'step': 'build', 'round': 1, 'ts': 1_800_000_001, 'seconds': 50,
                        'provider': 'claude', 'model': 'm1', 'tokens': {'input': 10, 'output': 20, 'cache_read': 5}, 'equiv_usd': 0.5}]}
        obs.close(st, 1_800_000_100)
        return st


class Off(Base):
    def test_off_by_default_no_import_no_state_change(self):
        self.block_otel()
        for c in (None, {'enabled': False}):      # no settings file / explicitly off
            if c is not None:
                self.conf(**c)
            st = self.run_card()
            self.assertNotIn('trace', st)
            self.assertEqual(obs.warnings(), [])
            self.assertEqual(self.imported, [])

    def test_launch_passes_traceparent_only_when_stored(self):
        envs = []
        with mock.patch.object(qr, 'Popen', side_effect=lambda *a, **k: envs.append(k['env']) or mock.Mock(pid=1)):
            os.environ['TRACEPARENT'] = '00-' + 'a' * 32 + '-' + 'b' * 16 + '-01'   # the outer one is not passed on
            try:
                qr.launch({'id': 'q1', 'step': 'build', 'round': 1}, ['true'])
                tp = '00-' + '1' * 32 + '-' + '2' * 16 + '-01'
                qr.launch({'id': 'q1', 'step': 'build', 'round': 1, 'trace': {'traceparent': tp}}, ['true'])
            finally:
                os.environ.pop('TRACEPARENT')
        self.assertNotIn('TRACEPARENT', envs[0])
        self.assertEqual(envs[1]['TRACEPARENT'], tp)

    def test_dispatch_forwards_valid_traceparent(self):
        with open(os.path.join(_util.CORE, 'skills', 'dispatch', 'dispatch')) as f:
            src = f.read()
        self.assertIn("env['TRACEPARENT'] = tp", src)


class EnabledMissing(Base):
    def test_one_warning_and_unchanged(self):
        self.conf(enabled=True)
        self.block_otel(fail=True)
        st = self.run_card()
        self.assertNotIn('trace', st)
        w = obs.warnings(1_800_000_000)
        self.assertEqual(len(w), 1)
        self.assertEqual((w[0]['action'], w[0]['step']), ('warn', 'observability'))
        obs._SDK.clear()                          # the next process (the next tick) does not warn again either
        self.assertEqual(obs.warnings(), [])


@unittest.skipUnless(HAVE_SDK, 'OpenTelemetry SDK not installed')
class EnabledWithSdk(Base):
    def test_one_trace_per_card_with_genai_attributes(self):
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        self.conf(enabled=True)
        sdk = obs._load()
        mem = InMemorySpanExporter()
        sdk['provider'].add_span_processor(SimpleSpanProcessor(mem))
        st = self.run_card()
        tid, sid = obs.TP_RE.fullmatch(st['trace']['traceparent']).groups()
        spans = {s.name: s for s in mem.get_finished_spans()}
        self.assertEqual(set(spans), {'step build', 'invoke_agent builder', 'invoke_workflow quest'})
        self.assertEqual({f'{s.context.trace_id:032x}' for s in spans.values()}, {tid})
        root = spans['invoke_workflow quest']
        self.assertEqual(f'{root.context.span_id:016x}', sid)
        self.assertIsNone(root.parent)
        self.assertEqual(f'{spans["step build"].parent.span_id:016x}', sid)
        self.assertEqual((spans['step build'].start_time, spans['step build'].end_time), (1_800_000_000 * 10 ** 9, 1_800_000_060 * 10 ** 9))
        a = spans['invoke_agent builder'].attributes
        self.assertEqual((a['gen_ai.request.model'], a['gen_ai.provider.name'], a['gen_ai.usage.input_tokens'],
                          a['gen_ai.usage.output_tokens'], a['avalon.cost.equiv_usd']), ('m1', 'anthropic', 15, 20, 0.5))


class Metrics(Base):
    """Metrics: the `metrics` switch (off by default); when on, each tick ends with an atomic write of <STATE>/metrics/avalon.prom."""
    GAUGES = {'avalon_slots_used': 1, 'avalon_slots_limit': 2, 'avalon_queue_length': 3,
              'avalon_last_tick_timestamp_seconds': 1_800_000_100}

    def prom(self):
        return os.path.join(obs.metrics_dir(), 'avalon.prom')

    def setUp(self):
        super().setUp()
        import shutil
        shutil.rmtree(obs.metrics_dir(), ignore_errors=True)

    def tick(self):
        obs.record_tick([{'id': 'q1', 'action': 'start'}, {'id': 'q2', 'action': 'merge'},
                         {'id': 'q3', 'action': 'park', 'cause': 'test_fail'}, {'id': 'q4', 'action': 'park', 'cause': 'quota'},
                         {'id': 'q5', 'action': 'wait'}])
        return obs.write_metrics(self.GAUGES)

    def test_off_writes_nothing(self):
        for c in (None, {'enabled': True}):          # no settings file / only tracing on
            if c is not None:
                self.conf(**c)
                self.block_otel(fail=True)
            self.run_card()
            self.assertIsNone(self.tick())
            self.assertFalse(os.path.exists(obs.metrics_dir()))

    def test_on_writes_counters_histogram_gauges(self):
        self.conf(metrics=True)
        self.block_otel()
        self.run_card()
        self.tick()
        self.tick()                                  # second tick: counters add up and do not go back to zero
        with open(self.prom()) as f:
            text = f.read()
        self.assertEqual(self.imported, [])          # metrics alone do not load OpenTelemetry
        for line in ('avalon_quest_starts_total{kind="start"} 2', 'avalon_quest_merges_total 2',
                     'avalon_quest_parks_total{cause="test_fail"} 2', 'avalon_quest_parks_total{cause="quota"} 2',
                     'avalon_step_duration_seconds_bucket{step="build",le="30"} 0',
                     'avalon_step_duration_seconds_bucket{step="build",le="60"} 1',
                     'avalon_step_duration_seconds_bucket{step="build",le="+Inf"} 1',
                     'avalon_step_duration_seconds_sum{step="build"} 60.0', 'avalon_step_duration_seconds_count{step="build"} 1',
                     'avalon_tokens_total{provider="claude",model="m1",type="input"} 10',
                     'avalon_tokens_total{provider="claude",model="m1",type="cache_read"} 5',
                     'avalon_api_equivalent_usd_total{provider="claude",model="m1"} 0.5',
                     'avalon_slots_used 1', 'avalon_slots_limit 2', 'avalon_queue_length 3',
                     '# TYPE avalon_step_duration_seconds histogram', '# TYPE avalon_slots_used gauge'):
            self.assertIn(line + '\n', text)
        self.assertEqual(sorted(os.listdir(obs.metrics_dir())), ['avalon.prom', 'counters.json', 'counters.json.lock'])

    def test_reclose_after_park_counts_ledger_once(self):
        """Closed again after a park: the ledger returns the first entry, so tokens and dollars are not added twice."""
        import quest_ledger
        self.conf(metrics=True)
        sd = os.path.join(self.tmp, 'state')
        os.makedirs(sd)
        led = {'id': 'q9', 'since': 1_800_000_000, 'until': 1_800_000_100, 'steps': [
            {'provider': 'claude', 'model': 'm1', 'tokens': {'input': 10}, 'equiv_usd': 0.5}]}
        with open(os.path.join(sd, 'quest-events.jsonl'), 'w') as f:
            f.write(json.dumps({'id': 'q9', 'field': 'ledger', 'ledger': led}) + '\n')
        for until in (1_800_000_100, 1_800_009_000):       # closed once by the park, once more after it was opened again
            st = {'id': 'q9', 'ledger': quest_ledger.record_close('q9', 1_800_000_000, until, state_dir=sd)}
            obs.close(st, until)
        obs.write_metrics({})
        with open(self.prom()) as f:
            text = f.read()
        self.assertIn('avalon_tokens_total{provider="claude",model="m1",type="input"} 10\n', text)
        self.assertIn('avalon_api_equivalent_usd_total{provider="claude",model="m1"} 0.5\n', text)

    def test_atomic_rename(self):
        self.conf(metrics=True)
        seen = []
        real = os.replace
        with mock.patch.object(obs.os, 'replace', side_effect=lambda a, b: (seen.append((a, b)), real(a, b))):
            self.tick()
        tmp, dst = seen[-1]
        self.assertEqual(dst, self.prom())
        self.assertEqual(os.path.dirname(tmp), obs.metrics_dir())
        self.assertFalse(tmp.endswith('.prom'))

    def test_label_escaping(self):
        text = obs.render({'parks': {'a"b\\c\nd': 1}}, {})
        self.assertIn('avalon_quest_parks_total{cause="a\\"b\\\\c\\nd"} 1', text)

    @unittest.skipUnless(shutil.which('promtool'), 'promtool not installed')
    def test_promtool_check_metrics(self):
        self.conf(metrics=True)
        self.run_card()
        self.tick()
        with open(self.prom()) as f:
            r = subprocess.run(['promtool', 'check', 'metrics'], stdin=f, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_scheduler_tick_writes_file_only_when_on(self):
        import scheduler
        cfg = _util.fixture_config('scheduler.json', load=True)
        now = 1_800_000_000
        tasks = [{'id': 'go', 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'source': 'arthur', 'added': now - 3600,
                  'contract': {'done_when': 'done', 'allowed_paths': ['file.py'], 'verify': 'test'}},
                 {'id': 'next', 'status': 'todo', 'priority': 'P2', 'grade': 'simple', 'source': 'arthur', 'added': now - 3600}]
        backlog = os.path.join(self.tmp, 'tasks.json')
        with open(backlog, 'w') as f:
            json.dump({'tasks': tasks}, f)
        snap = {'quests': scheduler._quests(tasks), 'running': [], 'unmerged_count': 0, 'quota_ok': {'claude': True},
                'quota_waste': False, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'deploy_busy': False, 'now': now, 'data_at': now - 60,
                'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}
        state = os.path.join(self.tmp, 'state')
        os.makedirs(state)
        for on in (False, True):
            self.conf(metrics=on)
            with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(state, n)), \
                 mock.patch.object(scheduler, 'BACKLOG', backlog), \
                 mock.patch.object(scheduler, 'build_snapshot', return_value=json.loads(json.dumps(snap))), \
                 mock.patch.object(scheduler, 'load_config', return_value=cfg), \
                 mock.patch.object(qr, 'advance_all', return_value=[]), mock.patch.object(qr, 'active', return_value=[]), \
                 mock.patch.object(qr, 'start', return_value={'id': 'go', 'action': 'start', 'step': 'build', 'reason': 'x'}), \
                 mock.patch.object(scheduler, 'adoptable', return_value=[]), \
                 mock.patch.object(scheduler, 'quota_gate', return_value=None):
                scheduler.tick()
            self.assertEqual(os.path.exists(self.prom()), on)
        with open(self.prom()) as f:
            text = f.read()
        for line in ('avalon_quest_starts_total{kind="start"} 1', 'avalon_slots_used 1', 'avalon_queue_length 1',
                     f'avalon_slots_limit {scheduler.slot_cap(cfg, "P2", "wip_live")}', f'avalon_last_tick_timestamp_seconds {now}'):
            self.assertIn(line + '\n', text)

    @_util.skipUnless('host/observability/install.sh')
    def test_node_exporter_reads_metrics_dir(self):
        with open(os.path.join(_util.CORE, 'host', 'observability', 'install.sh')) as f:
            src = f.read()
        self.assertIn('--collector.textfile.directory=%s', src)
        self.assertIn('"$STATE/metrics"', src)


if __name__ == '__main__':
    unittest.main()

"""Span attributes of a sample card, built without the OpenTelemetry SDK: every name comes from the table, and no text of a prompt or reply."""
import _util  # noqa: F401  replaces HOME first
import json, os, re, tempfile, unittest
from unittest import mock

import observability as obs
import quest_runner as qr

NOW = 1_800_000_000
SECRET = 'PROMPT-TEXT please build the page'
ST = {'id': 'q1', 'started': NOW, 'step': 'done', 'round': 2, 'grade': 'simple', 'prompt': SECRET, 'title': SECRET,
      'trace': {'traceparent': '00-' + '1' * 32 + '-' + '2' * 16 + '-01'}}
TOKENS = {'input': 10, 'output': 20, 'thinking': 3, 'cache_read': 500, 'cache_write': 40}


def call(**kw):
    return dict({'step': 'build', 'round': 1, 'ts': NOW + 1, 'seconds': 50, 'exit': 0, 'provider': 'claude', 'plan': 'max', 'model': 'm1',
                 'model_source': 'reported', 'tokens': TOKENS, 'equiv_usd': 0.5, 'task': SECRET, 'reply': SECRET}, **kw)


def row(step):
    return {'step': step, 'round': 1, 'actor': 'claude', 'started': NOW, 'ended': NOW + 60, 'seconds': 60, 'outcome': 'ok',
            'summary': SECRET, 'notes': [SECRET], 'log': f'/x/{SECRET}/q1.{step}.r1.{NOW}.log'}


class GenAi(unittest.TestCase):
    def setUp(self):
        self.cfg = os.path.join(tempfile.mkdtemp(), 'observability.json')
        mock.patch.object(obs, 'CONFIG', self.cfg).start()
        self.addCleanup(mock.patch.stopall)
        self.conf(enabled=True)

    def conf(self, **kw):
        with open(self.cfg, 'w') as f:
            json.dump(kw, f)

    def attrs(self, **kw):
        return obs.attributes(obs.call_facts(ST, call(**kw)))

    def card(self):
        """Run the real step() and close() of a card with a stand-in for the span writer -> {span name: attributes}."""
        spans = {}
        st = dict(ST, ledger={'equiv_usd_total': 0.7, 'steps': [call(), call(step='review', provider='codex'), call(step='plan')]})
        sdk = {'provider': mock.Mock()}
        with mock.patch.object(obs, '_load', return_value=sdk), \
             mock.patch.object(obs, '_span', side_effect=lambda sdk, st, name, a, b, attrs, root=False: spans.update({name: attrs})):
            for s in ('build', 'test', 'deploy', 'merge'):
                obs.step(st, row(s))
            obs.close(st, NOW + 100)
        return spans

    def test_model_call(self):
        self.assertEqual(self.attrs(), {
            'gen_ai.operation.name': 'invoke_agent', 'gen_ai.provider.name': 'anthropic', 'gen_ai.agent.name': 'builder',
            'gen_ai.response.model': 'm1', 'gen_ai.usage.input_tokens': 550, 'gen_ai.usage.output_tokens': 23,
            'gen_ai.usage.cache_read.input_tokens': 500, 'gen_ai.usage.cache_write.input_tokens': 40,
            'avalon.quest.id': 'q1', 'avalon.step': 'build', 'avalon.round': 1, 'avalon.seconds': 50, 'avalon.exit': 0,
            'avalon.provider': 'claude', 'avalon.model': 'm1', 'avalon.model_source': 'reported', 'avalon.plan': 'max',
            'avalon.usage.input_tokens': 10, 'avalon.usage.output_tokens': 20, 'avalon.usage.thinking_tokens': 3,
            'avalon.usage.cache_read_tokens': 500, 'avalon.usage.cache_write_tokens': 40, 'avalon.cost.equiv_usd': 0.5})

    def test_model_goes_by_its_source(self):
        for src, want in (('reported', 'response'), ('requested', 'request'), ('config', 'request'), (None, 'request'), ('default', None)):
            a = self.attrs(model_source=src)
            self.assertEqual([k for k in ('request', 'response') if f'gen_ai.{k}.model' in a], [want] if want else [], src)

    def test_unknown_values_give_no_attribute(self):
        a = self.attrs(tokens={'cache_read': 5}, equiv_usd=None, model=None, provider='other', step='research')
        for k in ('gen_ai.usage.input_tokens', 'gen_ai.usage.output_tokens', 'gen_ai.response.model', 'avalon.cost.equiv_usd'):
            self.assertNotIn(k, a)
        self.assertEqual((a['gen_ai.provider.name'], a['gen_ai.agent.name']), ('other', 'research'))

    def test_card_spans_follow_the_table_and_hold_no_text(self):
        spans = self.card()
        self.assertEqual(set(spans), {'step build', 'step merge', 'execute_tool test', 'execute_tool deploy', 'invoke_agent builder',
                                      'invoke_agent reviewer', 'invoke_agent planner', 'invoke_workflow quest'})
        names = [n for _, n in obs.ATTRIBUTES]
        self.assertEqual(len(names), len(set(names)))
        for name, a in spans.items():
            self.assertLessEqual(set(a), set(names), name)
            self.assertEqual(a['avalon.quest.id'], 'q1')
            if 'gen_ai.operation.name' in a:
                self.assertEqual(name, f'{a["gen_ai.operation.name"]} {a.get("gen_ai.agent.name") or a.get("gen_ai.tool.name")}')
        self.assertNotIn('PROMPT-TEXT', json.dumps(spans))
        self.assertEqual(spans['invoke_workflow quest'], {'gen_ai.operation.name': 'invoke_workflow', 'gen_ai.agent.name': 'quest',
                                             'avalon.quest.id': 'q1', 'avalon.quest.grade': 'simple', 'avalon.quest.final_step': 'done',
                                             'avalon.round': 2, 'avalon.cost.equiv_usd': 0.7, 'avalon.seconds': 100})
        self.assertEqual({k for k in spans['step build'] if k.startswith('gen_ai.')}, set())

    def test_only_a_started_command_is_a_tool_run(self):
        """A deploy step can end before deploy.sh starts: the merge was undone, or the tests before it failed. Logs are named by the real launch()."""
        def log(step, at):
            st = {'id': 'q1', 'step': step, 'round': 1}
            with mock.patch.object(qr, 'Popen', return_value=mock.Mock(pid=1)), mock.patch.object(qr, 'born', return_value=None):
                qr.launch(st, ['true'], now=at)
            return st['log']
        tests = {'history': [{'step': 'deploy', 'event': 'deploy-tests', 'ts': NOW}]}
        for why, path, st, ran in (('started', log('deploy', NOW), {}, True), ('log of the step before', log('verify', NOW), {}, False),
                                   ('log of an earlier deploy', log('deploy', NOW - 9), {}, False), ('no log', None, {}, False),
                                   ('only the tests before it', log('deploy', NOW), tests, False),
                                   ('tests, then deploy.sh', log('deploy', NOW + 9), tests, True)):
            f = obs.step_facts(dict(ST, **st), dict(row('deploy'), log=path))
            self.assertEqual(obs.span_name(f, 'step deploy'), 'execute_tool deploy' if ran else 'step deploy', why)
            self.assertEqual('gen_ai.tool.name' in obs.attributes(f), ran, why)

    def test_switch_removes_only_gen_ai(self):
        on = self.attrs()
        self.conf(enabled=True, gen_ai=False)
        self.assertEqual(self.attrs(), {k: v for k, v in on.items() if k.startswith('avalon.')})
        self.assertEqual(set(self.card()), {'step build', 'step test', 'step deploy', 'step merge', 'build m1', 'review m1', 'plan m1', 'quest q1'})

    def test_shipped_settings_and_docs(self):
        with open(os.path.join(_util.CORE, 'orchestration', 'observability.json')) as f:
            c = json.load(f)
        self.assertEqual((c['enabled'], c['gen_ai']), (False, True))
        with open(os.path.join(_util.CORE, 'docs', 'tracing.md')) as f:
            doc = f.read()
        for name in [n for _, n in obs.ATTRIBUTES if n.startswith('gen_ai.')] + [obs.GENAI_SPEC['version'], *obs.PROVIDERS, *obs.PROVIDERS.values()]:
            self.assertIn(name, doc)
        checked = obs.GENAI_SPEC['checked']              # the page says the same as the table: compared on that day, or not yet
        self.assertTrue(checked is None or re.fullmatch(r'\d{4}-\d\d-\d\d', checked))
        self.assertIn('not yet been compared' if checked is None else checked, doc)


if __name__ == '__main__':
    unittest.main()

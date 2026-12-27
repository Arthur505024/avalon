import _util  # HOME is isolated before importing the application.
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import conductor_ledgers
import model_matrix as mm

server = _util.load('rules_matrix_server', f'{_util.CORE}/hub-web/server.py')


class RulesMatrixApiTest(unittest.TestCase):
    def setUp(self):
        self.real = Path(self.enterContext(tempfile.TemporaryDirectory()))    # stands in for the production state dir
        self.site = Path(self.enterContext(tempfile.TemporaryDirectory()))    # the web server's STATE_DIR
        self.enterContext(patch.object(mm, 'STATE', self.real))
        self.enterContext(patch.object(server, 'STATE_DIR', str(self.site)))
        self.test_mode = False
        catalogue = {'vendors': {
            'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'},
                       'models': {'sonnet': {'id': 'claude-sonnet-5-5'}}, 'unranked': [],
                       'efforts': ['low', 'high'], 'source': 'list-price', 'as_of': 1700000000},
            'codex': {'roles': {'strong': 'sol'}, 'unranked': [], 'efforts': ['medium'], 'source': 'examined', 'as_of': 1700000500},
        }, 'note': None}
        self.enterContext(patch.object(mm.model_catalogue, 'resolve', return_value=catalogue))
        self.tuned = self.real / 'model-matrix.tuned.json'
        self.tuned.write_text(json.dumps({'grades': {'dev': {'claude': {'role': 'strongest', 'effort': 'high'}}}}))
        self.mine = self.real / 'model-matrix.mine.json'

    def get(self, user='owner'):
        handler = Mock(path='/api/quest-matrix')
        handler.who.return_value = (user, True)
        with patch.object(server, 'TEST_MODE', self.test_mode):
            server.Handler.do_GET(handler)
        status, payload, _ = handler._send.call_args.args
        return status, json.loads(payload)

    def post(self, path, body=None, user='owner', origin=None, raw=None):
        raw = raw if raw is not None else json.dumps(body).encode()
        handler = Mock(path=path, rfile=io.BytesIO(raw),
                       headers={'Origin': origin or server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(raw))})
        handler.who.return_value = (user, True)
        with patch.object(server, 'TEST_MODE', self.test_mode):
            server.Handler.do_POST(handler)
        status, payload, _ = handler._send.call_args.args
        return status, json.loads(payload)

    def cell(self, grade, vendor, **body):
        return self.post('/api/quest-matrix/cell', dict(grade=grade, vendor=vendor, **body))

    def test_get_shape(self):
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {'grades', 'vendors', 'cells', 'mine_count', 'catalogue_as_of'})
        self.assertEqual(body['grades'], ['simple', 'dev', 'heavy', 'long', 'design'])
        vendors = {v['id']: v for v in body['vendors']}
        self.assertEqual(list(vendors), ['claude', 'agclaude', 'codex', 'gemini', 'grok', 'local'])
        self.assertEqual(vendors['claude'], {'id': 'claude', 'connected': True, 'roles': {
            'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'},
            'unranked': [], 'efforts': ['low', 'high'], 'source': 'list-price',
            'aliases': dict.fromkeys(['fable', 'opus', 'sonnet', 'haiku']), 'versions': []})
        self.assertFalse(vendors['gemini']['connected'])
        self.assertEqual(body['catalogue_as_of'], 1700000500)
        self.assertEqual(body['mine_count'], 0)
        dev = body['cells']['dev']['claude']
        self.assertEqual(dev, {'value': 'strongest', 'effort': 'high', 'layer': 'tuned', 'resolved_model': 'fable',
                               'default': {'value': 'strongest', 'effort': 'high', 'layer': 'tuned'}})
        self.assertEqual(body['cells']['simple']['claude']['default']['layer'], 'shipped')
        self.assertEqual(self.get(user='local')[0], 403)

    def test_alias_shows_the_version_it_last_reported(self):
        now = 1700000000

        def run(ago, model, asked=None, to='claude', source='reported', seconds=60, recorded=True):
            conductor_ledgers.append(f'{self.site}/{conductor_ledgers.DISPATCH_LOG}', {
                'ts': now - ago, 'to': to, 'mode': 'work', 'model': model, 'model_source': source, 'seconds': seconds})
            if recorded:
                conductor_ledgers.append(f'{self.site}/{conductor_ledgers.LEDGER}', {
                    'ts': now - ago + int(seconds) + 1, 'to': to, 'mode': 'work', 'model': asked, 'seconds': seconds})
        run(9500, 'claude-haiku-5-4', 'haiku')
        run(9000, 'claude-opus-5-4', 'opus')
        run(8000, 'claude-opus-5-5-20000101', 'opus', source='resolved:matrix:shipped[dev] (no-card)')
        run(7000, 'claude-opus-5-6', 'claude-opus-5-6')       # asked for by its exact name
        run(6000, 'claude-opus-5-6', 'opus', to='agclaude')
        run(5500, 'claude-haiku-5-5', 'fable')                # another alias that ended up on haiku
        run(5000, 'claude-sonnet-5-6', 'claude-sonnet-5-6', source='requested')     # nothing reported
        run(4500, 'claude-opus-5-6', source='resolved:matrix:mine[dev] (no-card)')  # Talk on a pinned square, timed out: no name in the ledger
        run(4000, 'haiku', 'haiku', source='requested')
        run(3000, 'claude-opus-5-6', recorded=False)          # not in the ledger at all
        run(2000, 'claude-opus-5-6', 'claude-opus-5-6', seconds=60)     # two at once: each goes with its own ledger row
        run(1995, 'claude-fable-5-1', 'fable', seconds=55)
        vendors = {v['id']: v for v in self.get()[1]['vendors']}
        self.assertEqual(vendors['claude']['aliases'], {
            'opus': {'version': '5.5', 'model': 'claude-opus-5-5-20000101', 'ts': now - 8000},
            'fable': {'version': '5.1', 'model': 'claude-fable-5-1', 'ts': now - 1995}, 'sonnet': None,
            'haiku': {'version': '5.4', 'model': 'claude-haiku-5-4', 'ts': now - 9500}})
        self.assertEqual((vendors['agclaude']['aliases'], vendors['codex']['aliases'], vendors['codex']['versions']), ({}, {}, []))

    def test_picker_labels_match_what_is_saved(self):
        """Run the page's own naming code: aliases carry the last version, only exact versions read as pinned."""
        page = Path(f'{_util.CORE}/hub-web/quest.html').read_text(encoding='utf-8')
        code = page[page.index('  const effortName = '):page.index('  function pinIcon()')]
        script = """const tr = (k, p) => k === 'models.pinned' ? p.name + ', pinned' : p ? p.name : k, roleName = r => r;
const title = s => /^[a-z]+$/.test(s) ? s[0].toUpperCase() + s.slice(1) : s;
""" + code + """
const v = {roles: {strong: 'opus'}, efforts: [], aliases: {opus: {version: '5.5'}, haiku: null}, versions: [{id: 'claude-opus-5-6', alias: 'opus', version: '5.6'}]};
const own = {roles: {strong: 'claude-opus-5-5'}, efforts: ['low', 'high'], aliases: {}, versions: [{id: 'claude-opus-5-5-high', alias: 'opus', version: '5.5', effort: 'high'}]};
console.log(JSON.stringify([{r: 'strong'}, {m: 'opus'}, {m: 'haiku'}, {m: 'claude-opus-5-6'}].map(p => [say(v, p), pinned(v, p)])
  .concat([[nameOf(own, 'claude-opus-5-5-high'), takesEffort(own, {m: 'claude-opus-5-5-high'})], [nameOf(own, 'claude-opus-5-5'), takesEffort(own, {r: 'strong'})]])));"""
        node = shutil.which('node') or f"{_util.PATH_DEFAULTS['OWNER_HOME']}/.local/node/bin/node"
        if not shutil.which(node):
            self.skipTest('node is not installed')
        out = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [['Opus · 5.5', False], ['Opus · 5.5', False], ['Haiku', False], ['Opus 5.6, pinned', True],
                                                  ['Opus 5.5 high', False], ['Opus 5.5', True]])

    def test_set_default_and_reset(self):
        status, body = self.cell('simple', 'claude', value='fast', effort='low')
        self.assertEqual((status, body['cell']['layer'], body['cell']['resolved_model']), (200, 'mine', 'haiku'))
        got = self.get()[1]
        self.assertEqual(got['cells']['simple']['claude']['layer'], 'mine')
        self.assertEqual(got['cells']['simple']['claude']['resolved_model'], 'haiku')
        self.assertEqual(got['cells']['simple']['claude']['default'], {'value': 'mid', 'effort': None, 'layer': 'shipped'})
        self.assertEqual(got['mine_count'], 1)
        self.assertEqual(self.cell('simple', 'claude', value='default')[1]['cell']['layer'], 'shipped')
        self.assertEqual(self.get()[1]['cells']['simple']['claude']['resolved_model'], 'sonnet')

        self.cell('dev', 'claude', value=None)
        self.cell('heavy', 'codex', value={'model': 'sol'}, effort='medium')
        self.assertEqual(self.get()[1]['cells']['dev']['claude']['layer'], 'mine')
        tuned = self.tuned.read_bytes()
        self.assertEqual(self.post('/api/quest-matrix/reset', raw=b''), (200, {'ok': True, 'cleared': 2}))
        self.assertEqual(self.tuned.read_bytes(), tuned)
        got = self.get()[1]
        self.assertEqual((got['mine_count'], got['cells']['dev']['claude']['layer']), (0, 'tuned'))

    def test_writes_need_identity_and_origin(self):
        body = dict(grade='simple', vendor='claude', value='fast')
        self.assertEqual(self.post('/api/quest-matrix/cell', body, user='local')[0], 403)
        self.assertEqual(self.post('/api/quest-matrix/cell', body, origin='https://evil.example')[0], 403)
        self.assertEqual(self.post('/api/quest-matrix/reset', {}, user='local')[0], 403)
        self.assertFalse(self.mine.exists())

    def test_invalid_values_are_400_and_change_nothing(self):
        self.cell('simple', 'claude', value='fast')
        before = self.mine.read_bytes()
        for body in (dict(grade='nope', vendor='claude', value='fast'),
                     dict(grade='simple', vendor='nope', value='fast'),
                     dict(grade='simple', vendor='claude', value='genius'),
                     dict(grade='simple', vendor='claude', value='fast', effort='max'),
                     dict(grade='simple', vendor='claude', value=None, effort='low'),
                     dict(grade='simple', vendor='claude', value={'model': 'gpt-imaginary'}),
                     dict(grade='simple', vendor='claude'), [1]):
            status, out = self.post('/api/quest-matrix/cell', body)
            self.assertEqual(status, 400, body)
            self.assertFalse(out['ok'])
            self.assertTrue(out['msg'])
        self.assertEqual(self.post('/api/quest-matrix/cell', raw=b'{bad')[0], 400)
        self.assertEqual(self.mine.read_bytes(), before)

    def test_test_site_never_touches_the_real_mine_file(self):
        self.test_mode = True
        audit = self.enterContext(patch.object(server, 'audit'))
        self.assertEqual(self.cell('simple', 'claude', value='fast')[0], 200)
        self.assertFalse(self.mine.exists())
        self.assertTrue((self.site / 'quest-test/model-matrix.mine.json').exists())
        got = self.get()[1]
        self.assertEqual(got['cells']['simple']['claude']['layer'], 'mine')
        self.assertEqual(got['cells']['dev']['claude']['layer'], 'tuned')
        self.assertEqual(self.post('/api/quest-matrix/reset', {})[1]['cleared'], 1)
        self.assertEqual(sorted(p.name for p in self.real.iterdir()), ['model-matrix.tuned.json'])
        audit.assert_not_called()     # writes of the test site do not reach the live audit log


if __name__ == '__main__':
    unittest.main()

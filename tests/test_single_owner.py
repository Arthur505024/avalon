import _util  # noqa: F401  (makes HOME a temporary folder)
import contextlib, io, json, os, sys, tempfile, unittest

sys.path.insert(0, os.path.join(_util.CORE, 'orchestration', 'sim'))
import single_owner as so

FILES = {
    'orchestration/board.py': '''"""The card waits for you; needs_arthur is explained here."""
import json, time
LAYERS = ('default', 'mine')
def owner_rule(task):       # needs_owner in a comment
    return task.get('needs_arthur') or task.get('owner') == 'arthur' or task.get('needs_owner')
def paused(task):
    return task.get('paused_reason') == 'paused by the owner'
def decide(pid, owner=False):
    if owner is not True:
        raise PermissionError('not allowed')
def set_mode(value, who='owner'):
    return registry('approval_mode', value, who)
''',
    'orchestration/acts.py': '''import json, time
from board import set_mode
def note(step):
    return {'ts': time.time(), 'step': step, 'event': 'merged'}
def noted(step, who):
    return {'ts': time.time(), 'step': step, 'event': 'merged', 'by': who}
def spread(row):
    return {'ts': 1, 'event': 'merged', **row}
def log(row):
    with open('/tmp/x.jsonl', 'a') as f:
        f.write(json.dumps(row))
def log_with_name(row, who):
    with open('/tmp/x.jsonl', 'a') as f:
        f.write(json.dumps(dict(row, who=who)))
def locked():
    return open('/tmp/x.lock', 'a')
def answer_card(qid, answer):
    return qid, answer
def answer_named(qid, answer, who):
    return qid, answer, who
set_mode('auto')
set_mode('auto', 'person-1')
set_mode('auto', who='person-1')
def tell(text):
    notify_owner(text)
''',
    'orchestration/waits.py': '''def waiting_for(task, step):
    return {'kind': 'confirm', 'step': 'deploy'} if step == 'confirm' else None
def listing(items, groups):
    for it in items:
        groups['needs_you' if it['needs'] else 'running'].append(it)
def planned(reviewer, w):
    verdict = reviewer[1](w)
    if verdict != 'approve':
        return 'owner'
def reviewed(verdict, blockers):
    if verdict == 'REJECT':
        return 'rejected'
    return [] if verdict == 'REJECT' and blockers else None       # the review of a card, no approval
def save(qid, rec):
    os.replace(decision_path(qid) + '.tmp', decision_path(qid))
def defaults():
    return {'mode': 'enforce', 'owner': 'owner', 'accounts': []}
def account(conf, to):
    return next((x for x in conf.get('accounts') or [] if x.get('vendor') == to), {})
''',
    'orchestration/spawn.py': '''def spawn(st, goal, agreed):
    now_mode = goal.get('mode')
    mode = agreed if now_mode == agreed else 'manual'
    if mode == 'auto':
        return 'opened'
    return mode == 'live'
''',
    'hub-web/wait.html': "const W = {deploy: tr('ask.deploy'), other: tr('a.b')};\nconst step = 'confirm';\n",
    'hub-web/i18n/wait/strings.en.json': '{"ask.deploy": "confirm before deploy", "a.b": "A", "drop.it": "Confirm remove"}\n',
    'hub-web/board.html': '''const mine = c => owes(c.raw, true);
const waits = [...S.parked.filter(mine), ...otherWaits.map(c => [c, 0])];
const label = tr('hero.needs_you');
''',
    'hub-web/server.py': "def post(user, req):\n    if user == 'local':\n        return 403\n    return req.get('who') or 'owner'\n",
    'hub-web/index.src.html': "<p>${t('x')}</p>\n<b>Waiting for you</b>\nconst red = c.level === 'bad';\n",
    'hub-web/index.html': '<b>Waiting for you</b>\n',
    'hub-web/quest.html': ("const T = {'hold.you': \"Waits for you\", 'a.b': \"A\", 'c.d': \"C\"};\n"
                           "// ════════ page modules: built\nneeds_owner\n// ════════ /page modules ════════\nif(raw.needs_owner) go();\n"),
    'hub-web/i18n/quest/strings.en.json': '{"hold.you": "Waits for you", "a.b": "A", "c.d": "C"}\n',
    'hub-web/i18n/quest/strings.zh-TW.json': '{"hold.you": "在等你", "a.b": "A", "c.d": "C"}\n',
    'hub-web/reviews/old.md': 'needs_arthur\n',
    'orchestration/tests/test_x.py': "X = 'needs_arthur'\n",
    'orchestration/broken.py': "def (:\n    needs_owner\n",
    'docs/a.md': 'needs_arthur\n',
}


class SingleOwnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        for rel, body in FILES.items():
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'w', encoding='utf-8') as f:
                f.write(body)
        self.hits = so.scan(self.root)

    def at(self, file, name, classes=('live', 'data')):
        return sorted({h['line'] for h in self.hits if (h['file'], h['name']) == (file, name) and h['class'] in classes})

    def line(self, file, text):
        return next(i for i, x in enumerate(FILES[file].split('\n'), 1) if text in x)

    def test_fields_rules_and_approval(self):
        f = 'orchestration/board.py'
        used = self.line(f, "task.get('needs_arthur')")
        for name in ('needs_arthur', 'needs_owner', 'owner name'):
            self.assertEqual(self.at(f, name), [used], name)
        self.assertEqual(self.at(f, 'needs_arthur', ('comment',)), [1])
        self.assertEqual(self.at(f, 'needs_owner', ('comment',)), [self.line(f, '# needs_owner')])
        self.assertEqual(self.at(f, 'owner pause'), [self.line(f, 'paused by the owner')])
        self.assertEqual(self.at(f, 'owner layer'), [self.line(f, 'LAYERS')])
        self.assertEqual(self.at(f, 'owner check'), [self.line(f, 'owner=False'), self.line(f, 'owner is not True')])
        self.assertEqual(self.at(f, 'approval mode'), [self.line(f, 'approval_mode')])
        self.assertEqual(self.at('hub-web/server.py', 'local is not the owner'), [2])
        self.assertEqual(self.at('hub-web/server.py', 'fixed actor'), [4])
        self.assertEqual(self.at('orchestration/broken.py', 'needs_owner'), [2])      # a file that Python cannot read is still searched

    def test_actions_without_who(self):
        f = 'orchestration/acts.py'
        self.assertEqual(self.at(f, 'record without who'), [self.line(f, "'event': 'merged'}")])
        self.assertEqual(self.at(f, 'log without who'), [self.line(f, 'def log(row)') + 1])
        self.assertEqual(self.at(f, 'answer without who'), [self.line(f, 'def answer_card')])
        self.assertEqual(self.at(f, 'call without who'), [self.line(f, "set_mode('auto')")])
        self.assertEqual(self.at(f, 'one recipient'), [self.line(f, 'notify_owner')])

    def test_who_sees_a_wait_as_theirs(self):
        f, name = 'orchestration/waits.py', 'sorted as yours'
        self.assertEqual(self.at(f, name), [1, 2, self.line(f, "groups['needs_you'")])
        self.assertEqual(self.at('hub-web/board.html', name), [1, 2])                 # the key of a text is no sorting

    def test_verdicts_answers_and_accounts(self):
        f = 'orchestration/waits.py'
        self.assertEqual(self.at(f, 'model verdict'), [self.line(f, "!= 'approve'"), self.line(f, "== 'REJECT':")])
        self.assertEqual(self.at(f, 'stored answer'), [self.line(f, 'os.replace')])
        self.assertEqual(self.at(f, 'account of the owner'), [self.line(f, "'owner': 'owner'"), self.line(f, "conf.get('accounts')")])

    def test_confirm_before_deploy_is_found_in_the_table_and_on_the_page(self):
        name = 'answer text'
        self.assertEqual([h['key'] for h in self.hits if h['name'] == name and h['key']], ['ask.deploy'])      # "Confirm remove" is a second click
        self.assertEqual(self.at('hub-web/wait.html', name), [1])                     # the step name in line 2 is no text
        self.assertIn('card.answer', so.meaning({'name': name})[0])

    def test_a_mode_that_changed_after_the_approval(self):
        self.assertEqual(self.at('orchestration/spawn.py', 'approval mode'), [2, 3, 4])

    def test_texts_are_counted_once(self):
        name = 'text to the owner'
        self.assertEqual([h['key'] for h in self.hits if h['file'].endswith('quest/strings.en.json')], ['hold.you'])
        self.assertEqual(self.at('hub-web/i18n/quest/strings.en.json', name), [1])
        self.assertEqual(self.at('hub-web/quest.html', name, ('copy',)), [1])
        self.assertEqual(self.at('hub-web/i18n/quest/strings.zh-TW.json', name, ('translation',)), [1])
        self.assertEqual(self.at('hub-web/index.src.html', name), [2])
        self.assertEqual(self.at('hub-web/index.src.html', 'red and yours'), [3])
        self.assertEqual(self.at('hub-web/quest.html', 'needs_owner'), [5])           # not line 3: that part is built
        self.assertEqual({h['file'] for h in self.hits} & {'hub-web/index.html', 'hub-web/reviews/old.md', 'orchestration/tests/test_x.py', 'docs/a.md'}, set())

    def test_every_name_has_a_role_and_a_change(self):
        for name in {n for _, n, *_ in so.PATTERNS} | set(so.ACTOR):
            role, change = so.meaning({'name': name})
            self.assertTrue(role and change, name)

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(so.main(['--root', self.root, *args]), 0)
        return out.getvalue()

    def test_output(self):
        total = json.loads(self.run_main())
        self.assertEqual(total['places'], sum(total['places_by_name'].values()))
        self.assertEqual(json.loads(self.run_main('--json'))['summary'], total)
        text = self.run_main('--list')
        self.assertIn(f'- orchestration/board.py:{self.line("orchestration/board.py", "paused by the owner")}\n', text)
        self.assertIn('- hub-web/i18n/quest/strings.en.json:1(hold.you)', text)
        self.assertNotIn('zh-TW', text)


if __name__ == '__main__':
    unittest.main()

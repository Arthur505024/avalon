"""What the program says calls its owner 'the owner'. Records written before 2026-12-25 name a person; they keep their text and count as before."""
import _util  # noqa: F401
import ast, inspect, json, os, re, shutil, subprocess, tempfile, unittest
from unittest import mock

import capacity
import drive_research
import heal
import language
import model_matrix
import public_export
import quest_board
import quest_options
import quest_requests
import quest_runner as qr
import rescue
import scheduler
from sim import parked_causes
from steps import plan_kind

NOW = 1_800_000_000
OLD, NEW = 'Arthur', 'the owner'
NAME = re.compile('arthur', re.I)
CJK = re.compile(r'[　-鿿＀-￯]')

# Codes stored in records and settings: data, never shown as a sentence. Renaming them is a migration of its own.
CODES = {'arthur', 'needs_arthur', 'for_arthur', 'handed_to_arthur', 'arthur_needed', 'arthur_reason', 'arthur_now', 'arthur_enough'}
# Words in records from before the change: only ever compared with, next to the new ones.
OLD_WORDS = {'Arthur', 'paused by arthur', 'paused by Arthur', 'waits for arthur', 'waiting for arthur', 'needs Arthur: ', '需要Arthur決定', r'\bArthur\b'}
ELSEWHERE = {     # one text each: what it is, or the quest that takes it out
    ('hub-web/quality/shots.py', 'memory/arthur-design-taste.md'): 'the name of a file',
    ('orchestration/sim/host_coupling.py', 'arthurz'): 'a domain the check looks for',
    ('hub-web/server.py', r'press run\b|arthur|'): 'a pattern that reads old tasks',
    ('skills/dispatch/dispatch', '「arthur」這個來源只給'): 'names the stored code',
    ('orchestration/heal.py', '"arthur_needed": "",'): 'the field of the answer is the stored code',
}


def strings(source):
    """Every string constant of a Python file with its line, without docstrings."""
    tree = ast.parse(source)
    doc = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    return [(n.lineno, n.value) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc]


def named(path, text):
    """The text with everything that may hold the name taken out: does a name remain?"""
    if text in CODES | OLD_WORDS:
        return False
    for (file, part), _ in ELSEWHERE.items():
        if file == path:
            text = text.replace(part, '')
    if path == 'orchestration/heal.py':
        text = re.sub(r'"arthur_reason": ""', '', text)
    return bool(NAME.search(text))


class NoName(unittest.TestCase):
    def test_exported_python_files_say_the_owner(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        found, files = [], 0
        for path, (_, data) in public_export.worktree_tree(root).items():
            is_python = path.endswith('.py') or '.' not in os.path.basename(path) and data[:80].startswith(b'#!') and b'python' in data[:80]
            if not is_python or '/tests/' in '/' + path:
                continue
            files += 1
            found += [f'{path}:{line}: {text[:100]!r}' for line, text in strings(data.decode()) if named(path, text)]
        self.assertGreater(files, 100)
        self.assertEqual(found, [], "say 'the owner' (a stored code goes into CODES)")

    def test_the_check_sees_a_name_and_only_in_strings(self):
        source = '"""Arthur wrote this."""\nx = 1  # Arthur\ndef f(who):\n    """For Arthur."""\n    return f"sent back by Arthur: {who}", "arthur"\n'
        self.assertEqual([(n, s) for n, s in strings(source) if named('a.py', s)], [(5, 'sent back by Arthur: ')])
        self.assertTrue(named('a.py', 'arthur via cli') and named('orchestration/heal.py', 'handed to Arthur'))


    def test_the_site_answers_as_owner(self):
        # the code 'arthur' is allowed above, but not as the one who answers: that ends up in the record and in the park reason
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        calls = []
        for path in ('hub-web/server.py', 'hub-web/avalon/decisions.py', 'orchestration/quest_requests.py'):
            with open(os.path.join(root, path), encoding='utf-8') as f:
                calls += [n for n in ast.walk(ast.parse(f.read())) if isinstance(n, ast.Call) and getattr(n.func, 'attr', getattr(n.func, 'id', '')) == 'answer_owner']
        self.assertTrue(calls)
        self.assertFalse([n.lineno for n in calls for a in n.args if isinstance(a, ast.Constant) and NAME.search(str(a.value))])


class OldRecordsCountAsBefore(unittest.TestCase):
    """The same record twice, once with the old and once with the new words: every reader gives the same answer."""

    def same(self, fn):
        old, new = fn(OLD), fn(NEW)
        self.assertEqual(old, new)
        return new

    def test_a_paused_card_is_the_owners_everywhere(self):
        for write in ('Paused by {}', 'paused by {}'):
            card = lambda who: {'id': 'a', 'status': 'paused', 'paused_reason': write.format(who)}   # noqa: E731, B023
            self.assertIs(self.same(lambda w: scheduler._owner_paused(card(w))), True)
            self.assertIs(self.same(lambda w: heal._owner_paused(card(w))), True)
            self.assertEqual(self.same(lambda w: quest_board._owner_wait(card(w))), 'owner-paused')
            self.assertEqual(self.same(lambda w: quest_board._reason_short(card(w)['paused_reason'])), 'paused by you')
            self.assertIs(self.same(lambda w: rescue.held(card(w))), True)
            self.assertEqual(self.same(lambda w: quest_options.waiting_for(card(w), None, None)), {'kind': 'paused', 'by': None})
            self.assertEqual(self.same(lambda w: qr.failure_cause(card(w)['paused_reason'])[0]), 'guard')
            old = {'added': NOW - 90 * 86400, 'priority': 'P3', 'status': 'paused', 'state': 'parked', 'source': 'improve'}
            self.assertIsNone(self.same(lambda w: scheduler._overdue(dict(old, paused_reason=card(w)['paused_reason']), {'now': NOW}, {})))   # never expires
            self.assertIsNotNone(scheduler._overdue(dict(old, paused_reason='tests failed'), {'now': NOW}, {}))

    def test_rescue_leaves_a_parked_run_alone(self):
        def kind(who):
            return rescue.classify({'id': 'a', 'history': [{'event': 'park', 'ts': NOW, 'detail': f'parked at round 1: paused by {who}'}]})[0]
        self.assertEqual(self.same(kind), 'paused')

    def test_the_branch_of_a_paused_card_is_not_counted(self):
        def note(who):
            quests = {'a': {'state': 'parked', 'paused': True, 'paused_reason': f'paused by {who}', 'status': 'paused'}}
            return scheduler.drain_branches([('avalon/wt-1', NOW)], {'wt-1': ('parked', 'a')}, quests, NOW)
        self.assertEqual(self.same(note), (0, {'paused by the owner': 1}))
        self.assertEqual(self.same(lambda w: scheduler.drain_note({f'paused by {w}': 2})), 'not counted: 2 paused by the owner')   # a saved snapshot

    def test_the_simulator_reads_both(self):
        for text in ('paused by {}', 'visual change merged and tested; waits for {} before deploy', 'waiting for {} before deploy'):
            self.assertTrue(any(p in text.format(OLD).lower() for p in parked_causes.OWNER_TXT), text)
            self.assertTrue(any(p in text.format(NEW) for p in parked_causes.OWNER_TXT), text)

    def test_a_confirmed_card_gets_no_second_row(self):
        row = {'step': 'confirm', 'outcome': 'ok', 'summary': 's'}
        self.assertEqual(quest_board._owner_rows({'confirmed_at': NOW, 'stages': [dict(row, actor='Arthur')]}), [])
        self.assertEqual(quest_board._owner_rows({'confirmed_at': NOW, 'stages': [dict(row, actor='owner')]}), [])
        added = quest_board._owner_rows({'confirmed_at': NOW, 'stages': [dict(row, actor='auto')]})
        self.assertEqual([(r['actor'], r['summary']) for r in added], [('owner', 'confirmed by the owner')])

    def test_old_rows_keep_their_text(self):
        old = {'step': 'confirm', 'round': 1, 'actor': 'Arthur', 'started': NOW, 'ended': NOW, 'seconds': 0, 'outcome': 'ok',
               'summary': 'confirmed by Arthur', 'log': None}
        rows = quest_requests._owner_stage({'stages': [old]}, 'sent_back', NOW + 9, 'too wide')['stages']
        self.assertEqual((rows[0], rows[1]['actor'], len(rows)), (old, 'owner', 2))

    def test_an_open_disk_incident_still_goes_to_the_owner(self):
        self.assertEqual([m for m in capacity.OWNER_MARKS if m in 'disk grows; needs Arthur: journal'], ['needs Arthur: '])
        self.assertIn(capacity.NEEDS_ARTHUR, capacity.OWNER_MARKS)

    def test_both_headings_of_a_research_file(self):
        self.assertEqual(self.same(lambda w: drive_research.split(f'## 需要{"主人" if w == NEW else w}決定\n- 要不要換?\n')), [('owner', '要不要換?')])


    def test_a_card_from_an_old_disk_incident_says_the_owner(self):
        detail = 'disk full in ~9.0 days; needs Arthur: most growth is outside hub'
        inc = {'id': 'i1', 'title': 'Capacity forecast', 'check_key': 'capacity', 'status': 'open', 'history': [],
               'evidence': json.dumps({'detail': detail})}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(heal, 'BACKLOG', os.path.join(tmp, 'tasks.json')):
            heal.wjson(heal.BACKLOG, {'tasks': []})
            heal.hand_capacity({}, inc, NOW)
            with open(heal.BACKLOG, encoding='utf-8') as f:
                card, = json.load(f)['tasks']
        self.assertEqual(inc['status'], 'handed_to_arthur')
        for text in (card['title'], card['note'], card['needs_arthur']['because'], card['blocked_on']['text'], *map(str, inc['handoff'].values())):
            self.assertIsNone(NAME.search(text), text)
        self.assertIn('needs the owner: most growth', card['needs_arthur']['because'])
        self.assertIn('needs Arthur: ', inc['evidence'])                  # the old record keeps its text


class NewWords(unittest.TestCase):
    def test_nobody_signs_a_model_choice_by_name(self):
        for fn in (model_matrix.set_auto, model_matrix.set_cell, model_matrix.clear_cell, model_matrix.reset_mine):
            self.assertEqual(inspect.signature(fn).parameters['who'].default, 'owner')

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_timeline_tells_confirmed_rejected_and_sent_back_apart(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'hub-web/quest.html'), encoding='utf-8') as f:
            page = f.read()
        code = page[page.index('const stageText = '):page.index('const stages = (D.stages')]
        rows = [{'step': 'confirm', 'actor': a, 'outcome': o} for a, o in
                (('owner', 'ok'), ('owner', 'reject'), ('owner', 'fail'), ('owner', 'sent_back'), ('auto', 'ok'), ('owner', None))]
        js = ("const tr = k => k, dur = () => '', cap1 = x => x, dots = (...a) => a.filter(Boolean).join(' / ');\n" + code
              + f'\nconsole.log(JSON.stringify({json.dumps(rows)}.map(stageText)));')
        out = subprocess.run(['node', '-e', js], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), ['confirmed.by.you / owner', 'act.reject / owner', 'act.reject / owner', 'send.back / owner',
                                                  'status.closed', 'waiting.for.you.to.confirm / owner'])

    def test_owner_answers_before_deploy(self):
        for answer, row, act in (('confirm', 'confirmed by the owner', 'The owner confirmed the visual change; deploy next'),
                                 ('reject', 'rejected by the owner: too wide', 'The owner rejected the visual change before deploy: too wide')):
            ans = {'answer': answer, 'reason': 'too wide'}
            who, summary, _ = qr._stage_detail({'id': 'a'}, {'step': 'confirm', 'log': None, 'owner': ans}, 'ok', '')
            self.assertEqual((who, summary), ('owner', row))
            with mock.patch.multiple(qr, _note=mock.DEFAULT, save=mock.DEFAULT), \
                    mock.patch('steps.post_confirm._undo_merge', side_effect=lambda st, why, *a, **k: {'reason': why}):
                self.assertEqual(qr._step_confirm({'id': 'a', 'step': 'confirm'}, ans, NOW)['reason'], act)

    def test_plan_prompt_follows_the_work_language_and_asks_for_a_brief_the_owner_can_read(self):
        task = {'id': 'q1', 'title': 'Plan it', 'note': 'n', 'contract': {'done_when': 'ok'}}
        for work, iface, want in (('en', 'en', 'plain English for the owner'), ('en', 'zh-TW', 'plain Traditional Chinese for the owner'), ('zh-TW', 'zh-TW', '寫給主人看')):
            with mock.patch.object(language, 'work_language', return_value=work), mock.patch.object(language, 'interface_language', return_value=iface):
                text = plan_kind.plan_prompt(task, {'id': 'q1', 'round': 2, 'fail': 'no JSON'})
            self.assertIn(want, text)
            self.assertIsNone(NAME.search(text))
            self.assertEqual(bool(CJK.search(text)), work == 'zh-TW', text)
            self.assertIn('\nPLAN_BEGIN\n{"cards": [', text)
            self.assertTrue(text.rstrip().endswith('no JSON'))

    def test_decision_card_follows_both_languages(self):
        from avalon import card_writer
        zh, en = '備份無法讀取。', 'The backup cannot be read.'
        def card(text, title):  # noqa: E306
            return {'title': title, 'what_happened': text, 'why_you': text, 'recommended': {'index': 0, 'reason': text},
                    'options': [{'label': title[:12], 'effect': text, 'act': a} for a in ('x', 'y')]}
        for work, iface, good, bad, says in (('en', 'zh-TW', card(zh, '備份'), card(en, 'Backup'), ('in Traditional Chinese', 'at most 30 characters')),
                                            ('en', 'en', card(en, 'The backup has not been readable since Monday'), 'x', ('in English', 'at most 60 characters')),
                                            ('en', 'ja', card('バックアップを読めません。', 'やめる'), card(en, 'Backup'), ('in Japanese', 'at most 30 characters')),
                                            ('zh-TW', 'zh-TW', card(zh, '備份'), card(zh, '字' * 31), ('用繁體中文替主人', '最多30字'))):
            with mock.patch.object(language, 'work_language', return_value=work), mock.patch.object(language, 'interface_language', return_value=iface), \
                    mock.patch.object(card_writer, 'dispatch', side_effect=[json.dumps(bad), json.dumps(good)]) as asked:
                got = card_writer.write({'options': [{'act': 'x'}, {'act': 'y'}]}, {}, 'fallback')
            self.assertEqual((got['decision'], asked.call_count), (good, 2))
            for call in asked.call_args_list:
                self.assertIsNone(NAME.search(call.args[0]))
                for part in says:
                    self.assertIn(part, call.args[0])
                self.assertEqual(bool(CJK.search(call.args[0])), work == 'zh-TW')


if __name__ == '__main__':
    unittest.main()

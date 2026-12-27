"""orchestration/drive_research.py: fake cloud listing and downloads (a fixed sample summary), temporary tasks.json; no network, no clock."""
import _util  # noqa: F401
import datetime, fcntl, json, os, shutil, tempfile, unittest
from unittest import mock

import drive, drive_research as dr

NOW = 1_796_000_000       # fixed time; the routing does not read the clock, dates come only from file names
D = datetime.datetime.fromtimestamp(NOW, datetime.timezone(datetime.timedelta(hours=8)))
DAY, ISO = D.strftime('%Y%m%d'), D.strftime('%Y-%m-%d')
SUMMARY = f'{DAY}-17-每6小時整理-排程器研究.md'
SUMMARY2 = f'{DAY}-23-六小時整理-雲端.md.txt'
HOURLY = f'{DAY}-18-單題研究-快取.md'
BODY = '''前言不收
## 最值得知道的 3 件事
1. 卡 aaaa1111 的逾時跟上游 API 限流有關
2. 一般觀察:夜間佇列變長
## 已確認的發現
- 已完成卡 dddd4444 的做法可行
- 擱置卡 bbbb2222 缺的資料在官方文件第 3 節
## 可直接開卡
- 加一個快取層
## 需要 Arthur 決定
- 要不要把研究頻率降到每 12 小時
- 卡 cccc3333 的方向二選一
## 已確認的發現(續)
- 卡 494acc345cc207e3 的重試次數要加倍
'''
SECRET = 'sk-' + 'ant-' + 'A' * 24
BODY2 = f'## 已確認的發現\n- 洩漏樣本 {SECRET}\n- 第二份的一般發現\n'
TASKS = [{'id': 'aaaa1111', 'status': 'todo', 'note': '原本的說明'},
         {'id': 'bbbb2222', 'status': 'paused'},
         {'id': 'cccc3333', 'status': 'todo', 'note': 'x'},
         {'id': 'dddd4444', 'status': 'done', 'note': '已完成'},
         {'id': '494acc345cc207e3', 'status': 'queued', 'note': 'q'}]


class T(unittest.TestCase):
    def setUp(self):
        self.d = d = tempfile.mkdtemp(prefix='avalon_research_')
        self.addCleanup(shutil.rmtree, d, True)
        json.dump({'tasks': TASKS}, open(f'{d}/tasks.json', 'w'), ensure_ascii=False)
        self.files = {SUMMARY: BODY, HOURLY: '## 已確認的發現\n- 不該收\n'}
        self.pulled = []

        def pull(rel, local, max_bytes=None):
            self.pulled.append(rel)
            open(local, 'w', encoding='utf-8').write(self.files[rel.split('/', 1)[1]])
            return True
        for p in (mock.patch.multiple(dr, BACKLOG=f'{d}/tasks.json', DIR=f'{d}/s/research', SEEN=f'{d}/s/research/seen.json',
                                      INDEX=f'{d}/s/index.jsonl', OWNER=f'{d}/s/owner.jsonl', OFF_FILE=f'{d}/off'),
                  mock.patch.object(drive, 'available', return_value=(True, 'ok')),
                  mock.patch.object(drive, 'ls', side_effect=lambda rel: [{'name': n, 'size': 10} for n in self.files]),
                  mock.patch.object(drive, 'pull', side_effect=pull),
                  mock.patch.object(drive, '_log')):
            p.start()
            self.addCleanup(p.stop)

    def tasks(self):
        return {t['id']: t for t in json.load(open(dr.BACKLOG))['tasks']}

    def rows(self, p):
        return [json.loads(l) for l in open(p, encoding='utf-8')] if os.path.exists(p) else []

    def snapshot(self):
        return {p: open(p, 'rb').read() for p in (dr.BACKLOG, dr.INDEX, dr.OWNER, dr.SEEN) if os.path.exists(p)}

    def test_routes_by_section_and_card(self):
        r = dr.tick()
        self.assertEqual((r['files'], self.pulled), ([SUMMARY], [f'research/{SUMMARY}']))   # research on a single question is not collected
        t = self.tasks()
        self.assertTrue(t['aaaa1111']['note'].startswith(f'[研究 {ISO} 17時] 排程器研究／top3:'))
        self.assertTrue(t['aaaa1111']['note'].endswith('\n原本的說明'))
        self.assertIn('官方文件第 3 節', t['bbbb2222']['note'])                              # added to a parked card too, which had no note
        self.assertIn('cccc3333', t['cccc3333']['note'].splitlines()[0])                     # a decision that names a card goes to that card
        self.assertEqual(t['dddd4444']['note'], '已完成')                                      # a finished card stays as it is
        self.assertTrue(t['494acc345cc207e3']['note'].startswith('[研究 '))                   # a 16-digit card id
        self.assertEqual(len(t), 5)                                                            # opens no card
        self.assertEqual([x['text'] for x in self.rows(dr.OWNER)],                            # decisions that name a card also go into the list
                         ['要不要把研究頻率降到每 12 小時', '卡 cccc3333 的方向二選一'])
        idx = self.rows(dr.INDEX)
        self.assertEqual([(x['section'], x['text']) for x in idx],
                         [('top3', '一般觀察:夜間佇列變長'), ('confirmed', '已完成卡 dddd4444 的做法可行'), ('cards', '加一個快取層')])
        self.assertEqual({(x['date'], x['title']) for x in idx}, {(ISO, '排程器研究')})
        self.assertNotIn('前言', json.dumps(idx, ensure_ascii=False))

    def test_rerun_changes_nothing_and_only_unseen(self):
        dr.tick()
        before = self.snapshot()
        r = dr.tick()
        self.assertEqual((r['files'], self.snapshot()), ([], before))
        self.files[SUMMARY2] = BODY2                                                           # only a new file is collected
        r = dr.tick()
        self.assertEqual((r['files'], r['secret'], r['index']), ([SUMMARY2], 1, 1))
        self.assertNotIn(SECRET, json.dumps(self.rows(dr.INDEX)))
        for n in os.listdir(dr.DIR):                                                           # the stored full text is masked too
            self.assertNotIn(SECRET, open(f'{dr.DIR}/{n}', encoding='utf-8').read())
        self.assertIn('第二份的一般發現', open(self.rows(dr.INDEX)[-1]['source'], encoding='utf-8').read())
        self.assertEqual(self.rows(dr.INDEX)[-1]['title'], '雲端')

    def test_route_redo_is_idempotent(self):
        """Interrupted midway (not recorded as seen) and done again: no duplicate pointer and no duplicate list entry."""
        dr.route(SUMMARY, BODY, 'L')
        before = self.snapshot()
        self.assertEqual(dr.route(SUMMARY, BODY, 'L'), {'cards': 0, 'owner': 0, 'index': 0, 'secret': 0})
        self.assertEqual(self.snapshot(), before)

    def test_off_or_unavailable(self):
        open(dr.OFF_FILE, 'w').close()
        self.assertEqual(dr.tick(), {'ran': False})
        os.remove(dr.OFF_FILE)
        drive.available.return_value = (False, 'x')
        self.assertEqual(dr.tick(), {'ran': False})
        self.assertEqual(self.pulled, [])

    def test_content_is_data(self):
        body = '## 可直接開卡\n- $(touch /tmp/pwn) `ls ~` __import__("os")\n'
        r = dr.route(SUMMARY, body, 'L')
        self.assertEqual(r['index'], 1)
        self.assertIn('$(touch', self.rows(dr.INDEX)[0]['text'])
        self.assertEqual(len(self.tasks()), 5)

    def test_backlog_mode_kept(self):
        self.addCleanup(os.umask, os.umask(0o027))
        for mode in (0o600, 0o644):
            os.chmod(dr.BACKLOG, mode)
            json.dump({'tasks': TASKS}, open(dr.BACKLOG, 'w'), ensure_ascii=False)
            dr.route(SUMMARY, BODY, f'L{mode}')
            self.assertEqual(os.stat(dr.BACKLOG).st_mode & 0o777, mode)

    def test_tick_and_append_hold_locks(self):
        """Both locks are held during the work, so another tick must wait and cannot check for duplicates before the append."""
        held = []

        def busy(path):                                  # the non-blocking lock cannot be taken, so someone holds it
            with open(path, 'a') as f, self.assertRaises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        real_pull, real_keys = drive.pull.side_effect, dr._jsonl_keys
        drive.pull.side_effect = lambda *a, **k: held.append(busy(f'{dr.DIR}/tick.lock')) or real_pull(*a, **k)
        with mock.patch.object(dr, '_jsonl_keys', side_effect=lambda p: held.append(busy(f'{p}.lock')) or real_keys(p)):
            dr.tick()
        self.assertTrue(len(held) == 3 and all(held))                                          # 1 download + 2 lists

    def test_parse_name(self):
        self.assertEqual(dr.parse_name(SUMMARY), (ISO, '17', '排程器研究'))
        self.assertIsNone(dr.parse_name(HOURLY))
        self.assertIsNone(dr.parse_name('../每6小時整理-x.md'))


if __name__ == '__main__':
    unittest.main()

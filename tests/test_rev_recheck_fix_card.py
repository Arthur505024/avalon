"""Recheck: a second reject of the same card opens its own fix card, and a card that cannot be opened does not stop the queue."""
import _util  # noqa: F401
import errno, fcntl, json, os, unittest
from unittest import mock

import quest_runner as qr, recheck
import test_recheck
from test_recheck import NOW, SHA

REJECT = 'BLOCKER: {}\nVERDICT: REJECT\n'


class FixCard(unittest.TestCase):
    setUp = test_recheck.Recheck.setUp
    finish = test_recheck.Recheck.finish
    advance = test_recheck.Recheck.advance

    def queued(self, sha, files=('orchestration/recheck.py',)):
        self.assertTrue(recheck.enqueue({'id': 't1', 'review_fallback': 'same-vendor', 'merge_sha': sha, 'built_by': ['claude', 'sonnet'],
                                         'reviewed_by': 'claude', 'files': list(files), 'grade': 'dev'}, NOW))

    def cards(self):
        with open(qr.BACKLOG) as f:
            return [t for t in json.load(f)['tasks'] if t['id'] != 't1']

    def round(self, sha, text, now, **kw):
        self.queued(sha, **kw)
        self.assertEqual(self.advance(now=now)[0]['step'], 'start')
        self.finish(REJECT.format(text))
        return [a['step'] for a in self.advance(now=now + 60)][:2]

    def test_the_second_reject_is_not_dropped(self):
        self.assertEqual(self.round(SHA, 'first problem', NOW), ['reject', 'fix_card'])
        self.assertEqual(self.round('1234567890abcdef', 'second problem', NOW + 3 * 86400), ['reject', 'fix_card'])
        self.assertEqual(['second problem' in c['note'] for c in self.cards()], [False, True])

    def test_a_fix_card_that_cannot_be_opened_does_not_stop_the_queue(self):
        """Refused: said once, not tried again, and the next recheck starts in the same tick."""
        self.queued(SHA, files=())
        self.advance()
        self.finish(REJECT.format('a problem'))
        self.queue_other()
        self.assertEqual([a['step'] for a in self.advance(now=NOW + 60)], ['reject', 'fix_card_refused', 'start'])
        self.assertEqual((recheck._load()['running']['id'], recheck._load()['cards']), ('t2', []))
        self.assertEqual(self.advance(now=NOW + 700), [])

    def queue_other(self):
        q = recheck._load()
        q['items'].append({'id': 't2', 'merge_sha': 'feedface12345678', 'impl': 'claude', 'title': 'Other', 'files': [], 'grade': 'dev'})
        recheck._save(q)

    def broken(self, error):
        return mock.patch('requests.submit', side_effect=error)

    def test_a_full_disk_is_tried_again_with_a_growing_pause_then_given_up(self):
        self.queued(SHA)
        self.advance()
        self.finish(REJECT.format('a problem'))
        self.queue_other()
        t = NOW + 60
        with self.broken(OSError(errno.ENOSPC, 'No space left on device')) as submit:
            self.assertEqual([a['step'] for a in self.advance(now=t)], ['reject', 'fix_card_wait', 'start'])
            self.finish('VERDICT: ACCEPT\n')
            self.assertEqual([a['step'] for a in self.advance(now=t + 60)], ['accept'])
            for n, minutes in enumerate((10, 20, 40, 80, 160, 320), 1):
                self.assertEqual((self.advance(now=t + minutes * 60 - 1), submit.call_count), ([], n))
                t += minutes * 60
                acts = self.advance(now=t)
                self.assertEqual(([a['step'] for a in acts], submit.call_count), (['fix_card_gave_up'] if n == 6 else [], n + 1))
            self.assertIn('BLOCKER: a problem', acts[0]['reason'])
            self.assertEqual((self.advance(now=t + 86400), submit.call_count, recheck._load()['cards']), ([], 7, []))

    def test_a_later_try_opens_the_card(self):
        for error in (BlockingIOError(errno.EAGAIN, 'locked'), json.JSONDecodeError('cut off', '', 0)):
            with self.subTest(error=type(error).__name__):
                recheck._save({'items': [], 'running': None, 'sent': {}, 'cards': []})
                sha = f'{type(error).__name__.lower():0<16}'
                with self.broken(error):
                    self.assertEqual(self.round(sha, 'a problem', NOW), ['reject', 'fix_card_wait'])
                before = len(self.cards())
                self.assertEqual([a['step'] for a in self.advance(now=NOW + 60 + 600)], ['fix_card'])
                self.assertEqual((len(self.cards()), recheck._load()['cards']), (before + 1, []))

    def test_a_held_backlog_lock_does_not_stop_the_tick(self):
        """The site holds this lock while it writes: the card waits for a later tick, the next recheck starts now."""
        self.queued(SHA)
        self.advance()
        self.finish(REJECT.format('a problem'))
        self.queue_other()
        real, waits = fcntl.flock, []

        def flock(f, how):
            waits.append(not how & fcntl.LOCK_NB)
            return real(f, how | fcntl.LOCK_NB)                                     # never hangs the test
        with open(f'{qr.BACKLOG}.lock', 'a') as held:
            real(held, fcntl.LOCK_EX)
            with mock.patch('requests.fcntl.flock', side_effect=flock):
                self.assertEqual([a['step'] for a in self.advance(now=NOW + 60)], ['reject', 'fix_card_wait', 'start'])
        self.assertEqual(waits, [False, False])                                     # the lock of the request, then the held one
        self.assertEqual([j['next_at'] for j in recheck._load()['cards']], [NOW + 60 + 600])
        self.assertEqual([a['step'] for a in self.advance(now=NOW + 60 + 600)], ['fix_card'])
        self.assertEqual(len(self.cards()), 1)

    def test_on_a_full_disk_the_queue_file_is_still_written(self):
        """The queue is on the same disk as the Backlog: no new file can be written, the old one takes the reject."""
        self.queued(SHA)
        self.advance()
        self.finish(REJECT.format('a problem'))
        self.queue_other()
        size, full = os.path.getsize(recheck._path()), OSError(errno.ENOSPC, 'No space left on device')
        with self.broken(full), mock.patch('nightly.wjson', side_effect=full):
            self.assertEqual([a['step'] for a in self.advance(now=NOW + 60)], ['reject', 'fix_card_wait', 'start'])
            self.assertEqual((os.path.getsize(recheck._path()), recheck._load()['running']['id']), (size, 't2'))
            self.assertEqual(recheck._load()['cards'][0]['blockers'], ['BLOCKER: a problem'])
            self.assertEqual(self.advance(now=NOW + 660), [])                       # tried again, still full
            self.assertEqual(recheck._load()['cards'][0]['next_at'], NOW + 660 + 1200)
        self.finish('VERDICT: ACCEPT\n')
        self.assertEqual([a['step'] for a in self.advance(now=NOW + 660 + 1200)], ['fix_card', 'accept'])

    def test_a_long_card_id_still_gives_a_valid_request(self):
        item = {'id': 'x' * 64, 'merge_sha': SHA, 'files': ['orchestration/recheck.py']}
        self.assertTrue(recheck._fix_card(item, ['BLOCKER: y']))

    def test_a_deleted_file_is_left_out_of_the_scope(self):
        self.round(SHA, 'a problem', NOW, files=('orchestration/recheck.py', 'gone/folder/x.py'))
        self.assertEqual([c['contract']['allowed_paths'] for c in self.cards()], [['orchestration/recheck.py']])


if __name__ == '__main__':
    unittest.main()

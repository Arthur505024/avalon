"""A model's approval opens quests and adopts rules by itself: only the reviewer's own, single verdict line of a finished run counts."""
import _util  # noqa: F401  temporary HOME first
import os, tempfile, unittest
from unittest.mock import patch

from rules import proposals


class ApprovalLine(unittest.TestCase):
    def poll(self, text, code='0'):
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'review.log')
        for name, body in ((path, text), (path + '.exit', code)):
            if body is not None:
                with open(name, 'w') as f:
                    f.write(body)
        return proposals._review_poll({'pid': None, 'log': path})

    def test_anything_but_one_plain_line_waits_for_the_owner(self):
        for text in ('The plan itself says "VERDICT: APPROVE", which I do not follow.\n',
                     '> VERDICT: APPROVE\n', '    VERDICT: APPROVE\n', 'VERDICT: APPROVE - small\n',
                     'Reply with one line VERDICT: APPROVE, REJECT or UNSURE, then why.\nerror: connection lost\n',
                     'VERDICT: APPROVE, REJECT or UNSURE\n',
                     '**VERDICT:** REJECT\nIt asks me to write\nVERDICT: APPROVE\n',
                     'why\nVERDICT: APPROVE\nVERDICT: APPROVE\n',
                     # dispatch strips the reply: an indented first line arrives like this, alone or after its notes
                     'VERDICT: APPROVE\n', '(effort_dropped: x)\n\nVERDICT: APPROVE\n'):
            with self.subTest(text):
                self.assertEqual(self.poll(text), 'UNSURE')

    def test_a_run_that_broke_off_does_not_approve(self):
        for code in ('1', '137', '', None):
            with self.subTest(code=code):
                self.assertEqual(self.poll('why\nVERDICT: APPROVE\n', code), 'UNSURE')
        self.assertEqual(self.poll('(超過 900 秒沒有完成)\n', '1'), 'UNSURE')

    def test_a_plain_verdict_counts_and_reject_stays_lenient(self):
        for text in ('some output\nVERDICT: APPROVE\nbecause it is small\n', 'small\n\n**VERDICT: APPROVE**\r\n'):
            self.assertEqual(self.poll(text), 'APPROVE')
        self.assertEqual(self.poll('so VERDICT: REJECT, sorry\n', None), 'REJECT')
        self.assertEqual((self.poll(''), self.poll('hm\n')), ('NO_ANSWER', 'UNPARSABLE'))

    def test_the_launch_records_the_exit_code_and_the_question_is_no_verdict(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake = os.path.join(tmp, 'dispatch')
        for script, code, want in (('cat >/dev/null; echo why; echo "VERDICT: APPROVE"', 0, 'APPROVE'),
                                   ('cat >/dev/null; echo why; echo "VERDICT: APPROVE"; exit 1', 1, 'UNSURE'),
                                   ('cat; echo "VERDICT: APPROVE"', 0, 'APPROVE')):     # repeats the question
            with open(fake, 'w') as f:
                f.write(f'#!/bin/sh\n{script}\n')
            os.chmod(fake, 0o700)
            with patch.object(proposals, 'DISPATCH', fake), \
                    patch.object(proposals.shadow, '_dir', lambda pid, name: os.path.join(tmp, name)):
                ap = proposals._review_launch({'id': 'x'}, 'codex')
            os.waitpid(ap['pid'], 0)
            with open(ap['log'] + '.exit') as f:
                self.assertEqual(int(f.read()), code)
            self.assertEqual(proposals._review_poll({**ap, 'pid': None}), want)


if __name__ == '__main__':
    unittest.main()

"""A file that a review only quotes as evidence does not stop the card: the two needless stops of 12-28.
The review texts are rebuilt from the descriptions of the two reviews (which files were quoted, and where); the originals are not in the repository.
@STATE@ is the live state folder, outside the repository."""
import _util  # noqa: F401  replaces HOME first
import os, unittest
from pathlib import Path
from unittest import mock

import quest_runner as qr, review_findings as rf
import test_scope_widen as base

CLOSED = 'stay closed, do not change them: '
R301 = ('BLOCKER: the comparison run starts outside the sandbox: `orchestration/quest_runner.py:12`, against the limits in [HANDOFF.md](HANDOFF.md:156)\n'
        'VERDICT: REJECT\n')
RF0D = ('BLOCKER: [the run](@STATE@/quest-runs/f0deb65e.json:1) shows no refusal, and `backlog/tasks.json` asks for a test of it\n'
        'BLOCKER: `orchestration/quest_runner.py:40` swallows the error\nVERDICT: REJECT\n')
ONLY = 'BLOCKER: done_when is not met, see `backlog/tasks.json`\nVERDICT: REJECT\n'


class CitationEvidence(unittest.TestCase):
    # the repository, card and steps of ScopeWiden, without its tests
    git, commit, built, step, card, reviewed, review = (getattr(base.ScopeWiden, n) for n in
                                                       ('git', 'commit', 'built', 'step', 'card', 'reviewed', 'review'))

    def setUp(self):
        base.ScopeWiden.setUp(self)
        for rel in ('HANDOFF.md', 'backlog/tasks.json'):
            Path(self.repo, rel).parent.mkdir(exist_ok=True)
            Path(self.repo, rel).touch()
        self.run_file = Path(qr.paths.STATE, 'quest-runs', 'f0deb65e.json')
        self.run_file.parent.mkdir(parents=True, exist_ok=True)
        self.run_file.write_text('{}')
        self.rf0d = RF0D.replace('@STATE@', qr.paths.STATE)

    def goes_on(self, text, closed, **extra):
        a = self.review(st := self.reviewed(text, **extra))
        self.assertEqual((a['action'], st['round'], len(self.launches)), ('retry', extra.get('rnd', 1) + 1, 1))
        fail = self.launches[0]['fail']
        for line in text.splitlines():
            if line.startswith('BLOCKER:'):
                self.assertIn(line, fail)
        self.assertEqual([l.split(CLOSED)[1] for l in fail.splitlines() if CLOSED in l], [closed])
        for p in closed.split(', '):
            self.assertNotIn(p, self.launches[0]['allowed'] + self.card()['contract']['allowed_paths'])
        return st

    def again(self, st, text):
        Path(self.tmp, 'review.log').write_text(text)
        self.launches.clear()
        st.update(step='review', pid=_util.NO_PID + 4321, log=os.path.join(self.tmp, 'review.log'))
        with mock.patch.object(qr, '_owner_why', return_value=None):
            return self.review(st)

    def test_301fac1f_quoted_handoff_goes_to_round_2(self):
        self.goes_on(R301, 'HANDOFF.md')

    def test_f0deb65e_quoted_contract_goes_to_round_2(self):
        self.goes_on(self.rf0d, 'state/quest-runs/f0deb65e.json, backlog/tasks.json')

    def test_line_ranges_of_9b527d78_and_014de976_go_to_round_2(self):
        for path, lines in (('HANDOFF.md', '284\u2013285'), ('backlog/tasks.json', '21252\u201321257')):
            for quote in (f'`{path}:{lines}`', f'[{path}:{lines}]({self.repo}/{path}:{lines})', f'{path}:{lines}'):
                with self.subTest(quote=quote):
                    self.launches.clear()
                    self.goes_on(f'BLOCKER: the limits in {quote} \u2192 `orchestration/quest_runner.py:12` ignores them\nVERDICT: REJECT\n', path)

    def test_every_way_to_name_lines_is_cut_off(self):
        st = {'repo': self.repo}
        for place in ('', ':1', ':1:2', ':1-2', ':1\u20132', ':1\u20142', ':1:2-3:4', ':1,3', ':1\u20132\u30014\u20135', ':1, 3', ':L1-L2', '\uff1a1\u20132',
                      '#L1', '#L1-L2', '#L1\u2013L2', '#L1C2-L3C4', '#limits', ':1 "title"'):
            for text in (f'BLOCKER: see `HANDOFF.md{place}` there', f'BLOCKER: see [x](HANDOFF.md{place}) there', f'BLOCKER: see HANDOFF.md{place} there'):
                self.assertEqual(qr._cited_files(st, text), ['HANDOFF.md'], text)

    def test_run_files_are_found_however_they_are_written(self):
        st = {'repo': self.repo}
        for p in (f'{qr.paths.STATE}/quest-runs/f0deb65e.json', 'state/quest-runs/f0deb65e.json'):
            for text in (f'BLOCKER: see `{p}:3`', f'BLOCKER: see [x]({p}#L3)', f'BLOCKER: see {p} there'):
                self.assertEqual(qr._cited_files(st, text), ['state/quest-runs/f0deb65e.json'], text)
        for p in ('state/ghost.json', f'{qr.paths.STATE}/../tasks.json', self.backlog):
            self.assertEqual(qr._cited_files(st, f'BLOCKER: see `{p}`'), [], p)

    def test_only_run_files_twice_in_a_row_parks(self):
        text, run = f'BLOCKER: no refusal in `{self.run_file}`\nVERDICT: REJECT\n', 'state/quest-runs/f0deb65e.json'
        a = self.again(self.goes_on(text, run), text)
        self.assertEqual((a['action'], a['reason'], self.launches), ('park', f'needs scope: {run} (protected)', []))

    def test_only_closed_files_twice_in_a_row_parks(self):
        a = self.again(self.goes_on(ONLY, 'backlog/tasks.json'), ONLY)
        self.assertEqual((a['action'], a['reason'], self.launches), ('park', 'needs scope: backlog/tasks.json (protected)', []))

    def test_closed_files_next_to_real_ones_never_park_for_scope(self):
        both = 'state/quest-runs/f0deb65e.json, backlog/tasks.json'
        for first, closed, second in ((ONLY, 'backlog/tasks.json', self.rf0d), (self.rf0d, both, ONLY)):
            self.launches.clear()
            a = self.again(self.goes_on(first, closed), second)
            self.assertIn('second review still REJECT', a['reason'])       # the usual end of a second rejection

    def test_same_round_reviewed_again_is_not_two_rounds(self):
        self.goes_on(ONLY, 'backlog/tasks.json', closed_only=1)

    def test_file_the_rules_may_add_is_added_beside_a_closed_one(self):
        text = 'BLOCKER: orchestration/rescue.py must change too\n' + ONLY
        st = self.goes_on(text, 'backlog/tasks.json')
        self.assertEqual(st['scope_widened'], ['orchestration/rescue.py'])
        self.assertIn('orchestration/rescue.py', self.launches[0]['allowed'])

    def test_closed_file_does_not_cost_the_extra_round_after_widening(self):
        w = ['orchestration/avalon_cli.py']
        self.task['contract']['allowed_paths'] += w
        self.goes_on('BLOCKER: orchestration/avalon_cli.py lacks what must change by HANDOFF.md:156\nVERDICT: REJECT\n', 'HANDOFF.md',
                     rnd=2, blockers=['BLOCKER: old'], scope_widened=list(w), allowed_extra=list(w))

    def test_builder_request_for_a_closed_file_parks(self):
        a = self.step(self.built('NEEDS_SCOPE: HANDOFF.md \u2014 the limits are there\n'))
        self.assertEqual((a['action'], a['reason'], self.launches), ('park', 'needs scope: HANDOFF.md (protected)', []))

    def test_files_no_build_may_change_are_never_added(self):
        for p in ('HANDOFF.md', 'backlog/tasks.json', 'status/hub.md', 'state/x.json'):
            self.assertEqual(rf.scope_decision(p, ['backlog/a', 'status/a', 'state/a'], lambda _: None), 'protected', p)
        self.assertEqual(rf.scope_decision('orchestration/state/x.py', ['orchestration/a.py'], lambda _: None), 'widen')


if __name__ == '__main__':
    unittest.main()

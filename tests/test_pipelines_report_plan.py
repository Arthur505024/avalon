"""Report checker (docs/report-format.md): citations found in references/, numbers reproduced by their scripts."""
import _util  # noqa: F401
import os, tempfile, unittest
import quest_runner as qr


class CheckReport(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.repo, 'references'))
        os.makedirs(os.path.join(self.repo, 'scripts'))
        with open(os.path.join(self.repo, 'references', 'paper.txt'), 'w') as f:
            f.write('Section 4.1 Method\nThe loss is given by\nEquation (3.2): L = sum of squares.\n')
        open(os.path.join(self.repo, 'scripts', 'fit.py'), 'w').close()
        self.runs = []
        self.out = {'scripts/fit.py': 'rmse=0.4213\nn: 120\n'}

    def run_fake(self, path, repo):
        self.runs.append(path)
        return self.out[path]

    def check(self, text):
        return qr.check_report(text, self.repo, run=self.run_fake)

    def test_passing_report(self):
        text = ('## 1. Results\nAs in {cite: equation (3.2)} and {cite:Section  4.1}, the error is '
                '{num:0.42|scripts/fit.py#rmse} over {num:120|scripts/fit.py#n} samples; see `fit.py --k 5`.\n')
        self.assertEqual(self.check(text), [])
        self.assertEqual(self.runs, ['scripts/fit.py'])          # one re-run per script

    def test_missing_citation(self):
        self.assertEqual(self.check('Per {cite:Equation (9.9)}.'), ['citation not found in references/: Equation (9.9)'])
        with open(os.path.join(self.repo, 'references', 'paper.txt'), 'w') as f:
            f.write('Section 4.10 Results\n')
        self.assertEqual(self.check('{cite:Section 4.1}'), ['citation not found in references/: Section 4.1'])

    def test_number_with_no_script(self):
        probs = self.check('Error {num:0.42} and {num:3|scripts/gone.py#k}; also 17 runs.')
        self.assertEqual(probs, ['number 0.42 names no script and output key',
                                 'number 3: script scripts/gone.py not in the repo', 'number 17 has no script marker'])
        self.assertEqual(self.runs, [])
        self.assertEqual(self.check('RMSE was 0.42.'), ['number 0.42 has no script marker'])

    def test_rerun_gives_different_number(self):
        self.out['scripts/fit.py'] = '{"rmse": 0.51}'
        self.assertEqual(self.check('Error {num:0.42|scripts/fit.py#rmse}.'),
                         ['number 0.42: re-running scripts/fit.py gives rmse=0.51'])
        self.out['scripts/fit.py'] = 'rmse=0.002\n'
        self.assertEqual(self.check('{num:1e-3|scripts/fit.py#rmse}'),
                         ['number 1e-3: re-running scripts/fit.py gives rmse=0.002'])
        self.out['scripts/fit.py'] = 'rmse=0.00104\n'
        self.assertEqual(self.check('{num:1.0e-3|scripts/fit.py#rmse}'), [])

    def test_failed_rerun_and_missing_key(self):
        def boom(path, repo):
            raise RuntimeError('exit 1: bad')
        self.assertEqual(qr.check_report('{num:1|scripts/fit.py#x}', self.repo, run=boom),
                         ['number 1: re-running scripts/fit.py failed (exit 1: bad)'])
        self.assertEqual(self.check('{num:1|scripts/fit.py#x}'), ['number 1: scripts/fit.py printed no x'])


from test_quest_runner import NOW, Base, mock, task  # noqa: E402
import json, pipelines, quest_board, shutil, subprocess  # noqa: E402
from steps import report as report_steps  # noqa: E402
GOOD = 'REPORT_BEGIN\n## Result\nThe loss follows {cite:Equation (3.2)}.\nREPORT_END\n'
BAD = 'REPORT_BEGIN\nAs shown in {cite:Equation (9.9)}.\nREPORT_END\n'


class ReportKind(Base):
    """report kind end to end with fake models: compute -> check-report -> review -> deliver."""
    def setUp(self):
        super().setUp()
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        os.makedirs(os.path.join(self.repo, 'references'))
        with open(os.path.join(self.repo, 'references', 'paper.txt'), 'w') as f:
            f.write('Equation (3.2): L = sum of squares.\n')
        p = mock.patch.object(qr, 'MAIN', self.repo)            # core project repo = this temp project
        p.start()
        self.addCleanup(p.stop)
        self.t = task(kind='report')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [self.t]}, f)
        qr.start(self.t, self.cfg, NOW)

    def go(self, rc=None, out=''):
        rc is None or self.finish('t1', rc, out)
        a, st = self.step(self.t), qr.load('t1')
        return a, st and st['step']

    def checked(self):
        """The checker was launched detached (not run under the lock): run it for real, then let the runner read it."""
        self.assertIn('report_check.py', self.launches[-1]['sh'])
        subprocess.run(['bash', '-c', self.launches[-1]['sh']], cwd=self.launches[-1]['cwd'], check=True)
        return self.go()

    def test_pipeline_is_valid_report_family(self):
        p = pipelines.PIPELINES['report']
        self.assertEqual((pipelines.validate(p), p['family']), ([], 'report'))
        self.assertEqual(pipelines.steps_using('model', 'report'), ('compute', 'review'))
        self.assertFalse({'merge', 'push', 'deploy'} & set(p['steps']))

    def test_happy_path_delivers_under_reports(self):
        self.assertEqual(qr.load('t1')['step'], 'compute')
        self.assertIn('--mode read', self.launches[-1]['sh'])
        self.assertEqual(self.go(0, GOOD)[1], 'check-report')
        self.assertEqual(self.go()[0]['action'], 'advance')      # checker launched, tick returns at once
        self.assertEqual(self.checked()[1], 'review')            # citation found in references/
        a, step = self.go()
        self.assertEqual((a['action'], step), ('advance', 'review'))
        self.assertIn('{cite:Equation (3.2)}', self.stdin_of('t1'))  # the reviewer gets the report text
        self.assertEqual(self.go(0, 'VERDICT: ACCEPT')[1], 'deliver')
        a, step = self.go()
        self.assertEqual((a['action'], step), ('close', None))
        with open(os.path.join(self.repo, 'reports', 't1.md')) as f:
            self.assertIn('{cite:Equation (3.2)}', f.read())
        with open(self.backlog) as f:
            card = json.load(f)['tasks'][0]
        self.assertEqual((card['report'], card['status']), ('reports/t1.md', 'done'))
        quest = {'id': 't1', 'priority': 'P1', 'grade': 'simple', 'after': [], 'excl': []}
        self.assertEqual(quest_board._card(card, quest, 'closed', {}, False)['report'], 'reports/t1.md')
        self.assertFalse(any(c[:2] == ['dispatch', 'wt'] or 'merge' in c for c in self.cmds))   # no worktree merge

    def test_check_report_failure_retries_then_parks(self):
        self.go(0, BAD), self.go()
        a, step = self.checked()
        self.assertEqual((a['action'], step, qr.load('t1')['round']), ('advance', 'compute', 2))
        self.assertIn('Equation (9.9)', self.stdin_of('t1'))   # the rewrite gets the problem list
        self.go(0, BAD), self.go()
        self.assertEqual(self.checked()[0]['action'], 'park')
        self.assertFalse(os.path.exists(os.path.join(self.repo, 'reports')))

    def test_review_reject_goes_back_to_compute(self):
        self.go(0, GOOD), self.go(), self.checked(), self.go()
        a, step = self.go(0, 'BLOCKER: the summary overstates the result\nVERDICT: REJECT')
        self.assertEqual((step, qr.load('t1')['round']), ('compute', 2))
        self.assertIn('overstates', self.stdin_of('t1'))
        self.go(0, GOOD), self.go(), self.checked(), self.go()
        self.assertEqual(self.go(0, 'VERDICT: ACCEPT')[1], 'deliver')

    def test_cite_text_like_busy_slot_is_a_problem_not_a_wait(self):
        self.go(0, 'REPORT_BEGIN\nPer {cite:test slot busy}.\nREPORT_END\n'), self.go()
        self.assertEqual((self.checked()[1], qr.load('t1')['round']), ('compute', 2))

    def test_send_back_words_reach_the_rewrite(self):
        self.t['origin_words'] = ['退回:請補上與前期的比較']
        self.go(0, 'no report')
        self.assertIn('請補上與前期的比較', self.stdin_of('t1'))

    def test_failed_redeliver_keeps_previous_report(self):
        os.makedirs(os.path.join(self.repo, 'reports'))
        with open(os.path.join(self.repo, 'reports', 't1.md'), 'w') as f:
            f.write('OLD REPORT\n')
        self.go(0, GOOD), self.go(), self.checked(), self.go(), self.go(0, 'VERDICT: ACCEPT')
        def full(fd, *a, **k):
            os.close(fd)
            raise OSError(28, 'No space left on device')
        with mock.patch.object(report_steps.os, 'fdopen', side_effect=full):
            self.assertEqual(self.go()[0]['action'], 'park')
        self.assertEqual(open(os.path.join(self.repo, 'reports', 't1.md')).read(), 'OLD REPORT\n')
        self.assertEqual(os.listdir(os.path.join(self.repo, 'reports')), ['t1.md'])


from test_quest_runner import CARD, plan_text  # noqa: E402
from steps import plan_kind  # noqa: E402
BRIEF = {'what': '加一個匯出按鈕', 'why': '要能帶走資料', 'steps': ['加按鈕', '接上匯出', '寫說明'], 'see': ['任務頁有匯出按鈕'], 'scope': '只動任務頁'}
ONE, TWO = dict(CARD, title='Add the export button', brief=BRIEF), dict(CARD, title='Document the export', brief=BRIEF)


class PlanKind(Base):
    """plan kind end to end with fake models: plan -> check-plan -> approve -> spawn (independent cards)."""
    def setUp(self):
        super().setUp()
        self.t = task(kind='plan')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [self.t, task(id='old1', title='Existing work')]}, f)
        self.mode = 'manual'
        p = mock.patch('rules.proposals._mode', side_effect=lambda: self.mode)
        p.start()
        self.addCleanup(p.stop)
        qr.start(self.t, self.cfg, NOW)
        self.t['project'] = 'side'

    def go(self, rc=None, out=''):
        rc is None or self.finish('t1', rc, out)
        a, st = self.step(self.t), qr.load('t1')
        return a, st and st['step']

    def decide(self, verdict='approve', reason='', **kw):
        return plan_kind.decide('t1', verdict, 'arthur', reason, owner=True, now=NOW, drafts=plan_kind.draft_hash(qr.load('t1')), **kw)

    def cards(self):
        with open(self.backlog) as f:
            return {t['id']: t for t in json.load(f)['tasks']}

    def test_pipeline_and_kind_aware_dispatch(self):
        p = pipelines.PIPELINES['plan']
        self.assertEqual((pipelines.validate(p), p['family']), ([], 'plan'))
        self.assertEqual(pipelines.steps_using('model', 'plan'), ('plan',))
        self.assertIs(qr.KIND_STEPS[('plan', 'plan')], plan_kind._step_plan)      # plan kind's plan != mothership plan
        self.assertIs(qr.STEPS['plan'], qr._step_plan)
        self.assertIn('--kind plan', self.launches[-1]['sh'])
        self.assertEqual(qr.load('t1')['step'], 'plan')

    def test_approved_creates_independent_cards(self):
        self.assertEqual(self.go(0, plan_text([ONE, TWO]))[1], 'check-plan')
        self.assertEqual(self.go()[1], 'approve')
        self.assertEqual(self.go(), (None, 'approve'))                            # manual mode: waits, never skips
        self.assertEqual(len(self.cards()), 2)
        with self.assertRaises(PermissionError):
            plan_kind.decide('t1', 'approve', 'someone', drafts=plan_kind.draft_hash(qr.load('t1')))
        self.decide()
        self.assertEqual(self.go()[1], 'spawn')
        a, step = self.go()
        self.assertEqual((a['action'], step), ('close', None))
        cards = self.cards()
        new = [c for c in cards.values() if c.get('planned_by') == 't1']
        self.assertEqual(sorted(c['title'] for c in new), ['Add the export button', 'Document the export'])
        self.assertFalse(any(c.get('after') or c.get('chain') or c.get('parent') for c in new))
        self.assertEqual({c['contract']['verify'] for c in new}, {'tests pass'})
        self.assertEqual({(c['project'], c['brief']['what']) for c in new}, {('side', '加一個匯出按鈕')})   # the plan card's project, a gate-ready brief
        self.assertEqual(cards['t1']['status'], 'done')                           # the plan card does not wait for them

    def test_auto_mode_approves_through_proposals_mode(self):
        self.mode = 'auto'
        self.go(0, plan_text([ONE])), self.go()
        self.assertEqual(self.go()[1], 'spawn')

    def test_rejected_parks_with_no_cards(self):
        self.go(0, plan_text([ONE])), self.go()
        with self.assertRaises(ValueError):
            self.decide('reject')         # a rejection needs a reason
        self.decide('reject', 'not now')
        a, step = self.go()
        self.assertEqual((a['action'], step), ('park', None))
        self.assertEqual(len(self.cards()), 2)

    def test_model_mode_reject_parks(self):
        self.mode = 'model'
        self.go(0, plan_text([ONE])), self.go()
        with (mock.patch('rules.proposals._review_vendor', return_value='codex'),
              mock.patch('rules.proposals._review_launch', return_value={'pid': 1, 'log': '/nonexistent'}) as launch,
              mock.patch('rules.proposals._review_poll', return_value='REJECT')):
            self.assertEqual(self.go(), (None, 'approve'))
            self.assertEqual(launch.call_args[0][0]['evidence'], qr.load('t1')['draft'])
            self.assertEqual(self.go()[0]['action'], 'park')
        self.assertEqual(len(self.cards()), 2)

    def test_invalid_draft_fails_check_plan(self):
        bad = dict(ONE, verify='')
        self.go(0, plan_text([bad, dict(TWO, title='existing  WORK')]))
        a, step = self.go()
        self.assertEqual((step, qr.load('t1')['round']), ('plan', 2))
        self.assertIn('missing verify', self.stdin_of('t1'))
        self.go(0, plan_text([ONE, dict(TWO, title='existing  WORK')]))
        self.assertEqual(self.go()[0]['action'], 'park')                          # duplicate of a Backlog card, out of rounds
        self.assertEqual(len(self.cards()), 2)
        self.assertEqual(plan_kind.problems({'id': 't1', 'draft': '{"cards": []}'}, self.t, self.cfg)[1],
                         ['plan must be a list of 1..8 cards'])

    def test_check_plan_rejects_draft_with_the_planning_cards_title(self):
        draft = dict(ONE, title='fix the  THING')  # The plan card is titled 'Fix the thing'.
        self.assertEqual(self.go(0, plan_text([draft]))[1], 'check-plan')
        self.assertEqual((self.go()[1], qr.load('t1')['round']), ('plan', 2))
        self.assertIn('duplicates an existing card (fix the  THING)', self.stdin_of('t1'))
        self.assertEqual(set(self.cards()), {'t1', 'old1'})

    def test_approval_belongs_to_the_drafts_it_approved(self):
        self.go(0, plan_text([ONE])), self.go()
        self.decide()
        st = qr.load('t1')
        st['draft'] = st['draft'].replace('Add the export button', 'Something else')     # new drafts after the approval
        qr.save(st)
        self.assertEqual(self.go(), (None, 'approve'))                            # old approval does not count
        self.decide()
        self.assertEqual(self.go()[1], 'spawn')
        self.assertTrue(plan_kind.approved(qr.load('t1')))
        self.go()
        self.assertIn('Something else', [c['title'] for c in self.cards().values()])

    def test_spawn_without_approval_refuses(self):
        self.go(0, plan_text([ONE])), self.go()
        st = qr.load('t1')
        st['step'] = 'spawn'                                                      # skipped approve by hand
        qr.save(st)
        self.assertEqual(self.go()[0]['action'], 'park')
        self.assertEqual(len(self.cards()), 2)
        st = dict(st, approved_by='arthur', approved_hash='0' * 16)               # approval of other drafts
        self.assertFalse(plan_kind.approved(st))
        with self.assertRaises(ValueError):
            self.decide()      # not waiting for approval any more

    def test_guarded_mode_offers_the_approval_through_the_proposals_api(self):
        from avalon import rule_proposals as api
        self.mode = 'guarded'
        self.go(0, plan_text([ONE])), self.go()
        self.assertEqual(self.go(), (None, 'approve'))
        item = next(x for x in api._plans() if x['id'] == 'plan-t1')
        self.assertEqual((item['needs'], item['cards'], item['mode']), ('approve', ['Add the export button'], 'guarded'))
        with self.assertRaises(api.Refused):
            api._plan_act('proposals.reject', 'plan-t1', 'arthur', '', item['drafts'])            # a rejection needs a reason
        with self.assertRaises(api.Refused):
            api._plan_act('proposals.approve', 'plan-nope', 'arthur', None, None)
        with self.assertRaisesRegex(api.Refused, 'illegal_move'):
            api._plan_act('proposals.approve', 'plan-t1', 'arthur', None, '0' * 16)   # approves drafts it was not shown
        self.assertEqual(api._plan_act('proposals.approve', 'plan-t1', 'arthur', None, item['drafts'])['stage'], 'Approved')
        self.assertEqual(self.go()[1], 'spawn')
        self.assertEqual(api._plans(), [])

    def test_owner_decision_and_model_verdict_do_not_race(self):
        self.mode = 'model'
        self.go(0, plan_text([ONE])), self.go()
        with (mock.patch('rules.proposals._review_vendor', return_value='codex'),
              mock.patch('rules.proposals._review_launch', return_value={'pid': 1, 'log': '/nonexistent'}),
              mock.patch('rules.proposals._review_poll', return_value='APPROVE')):
            self.go()
            self.decide('reject', 'not now')
            self.assertEqual(self.go()[0]['action'], 'park')                      # the owner's decision wins over the model's
        self.assertEqual(len(self.cards()), 2)

    def test_owner_rejecting_while_the_model_approval_is_taken_is_refused(self):
        import threading
        self.mode, seen = 'model', []
        self.go(0, plan_text([ONE])), self.go()
        h = plan_kind.draft_hash(qr.load('t1'))
        def owner():
            try:
                plan_kind.decide('t1', 'reject', 'arthur', 'no', owner=True, now=NOW, drafts=h)
            except ValueError as e:
                seen.append(e)
        def poll(ap):                                                             # the owner sends a rejection while the step holds the lock
            (th := threading.Thread(target=owner)).start()
            seen.append(th)
            return 'APPROVE'
        with (mock.patch('rules.proposals._review_vendor', return_value='codex'),
              mock.patch('rules.proposals._review_launch', return_value={'pid': 1, 'log': '/nonexistent'}),
              mock.patch('rules.proposals._review_poll', side_effect=poll)):
            self.go()
            self.assertEqual(self.go()[1], 'spawn')
        seen[0].join()
        self.assertIsInstance(seen[1], ValueError)                                # refused (not 'Rejected' on a card already approved)
        self.assertFalse(os.path.exists(plan_kind.decision_path('t1')))

    def test_brief_forbidden_folder_and_duplicates(self):
        for card, why in ((dict(ONE, brief=None), 'card 1: brief missing (needs what and see)'),
                          (dict(ONE, allowed_paths=['policies']), 'card 1: policies is in a locked area (rules (policies/))')):
            self.assertEqual(plan_kind.problems({'id': 't1', 'draft': json.dumps({'cards': [card]})}, self.t, self.cfg)[1], [why])
        self.go(0, plan_text([ONE])), self.go(), self.decide()
        self.assertEqual(self.go()[1], 'spawn')
        cards, _ = plan_kind.problems(qr.load('t1'), self.t, self.cfg)
        with open(self.backlog) as f:
            d = json.load(f)
        d['tasks'].append(task(id='x9', title='add the  export button'))          # added by someone else after the check
        with open(self.backlog, 'w') as f:
            json.dump(d, f)
        with self.assertRaisesRegex(ValueError, 'same title'):
            plan_kind.write_cards(qr.load('t1'), self.t, cards, NOW)
        d['tasks'].pop()
        with open(self.backlog, 'w') as f:
            json.dump(d, f)
        ids = plan_kind.write_cards(qr.load('t1'), self.t, cards, NOW)            # interrupted before closing: rerun
        self.assertEqual(plan_kind.problems(qr.load('t1'), self.t, self.cfg)[1], [])  # its own cards are not duplicates
        self.assertEqual(plan_kind.write_cards(qr.load('t1'), self.t, cards, NOW), ids)
        self.assertEqual(len(self.cards()), 3)

    def test_waiting_for_approval_holds_no_slot_and_build_is_not_a_plan_step(self):
        import scheduler
        self.go(0, plan_text([ONE])), self.go()
        self.assertEqual(scheduler.live_occupants([{'id': 't1'}], {'t1': 'approve'}, {}), {})
        self.assertEqual(scheduler.live_occupants([{'id': 't1'}], {'t1': 'plan'}, {}), {('quest', 't1'): ['t1']})
        st = qr.load('t1')
        st['step'] = 'build'                                                      # e.g. a rescue that sent it to the build flow
        qr.save(st)
        self.assertEqual(self.go()[0]['action'], 'park')
        self.assertFalse(any('--worktree' in l['sh'] for l in self.launches))


if __name__ == '__main__':
    unittest.main()

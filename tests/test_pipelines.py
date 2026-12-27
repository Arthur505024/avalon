"""Pipeline recording A: advance step by step with fake processes and git, compared with the golden file; UPDATE_GOLDEN=1 overwrites it."""
import _util  # noqa: F401  replaces HOME first and sets the orchestration path (also needed when this file runs alone)
import paths    # defaults for host paths are written only in paths.py
import environments, forge, getpass, json, os, pathlib, shutil, tempfile
from test_quest_runner import CARD, NOW, Base, WT, mock, plan_text, qr, task
from test_quota_not_failure import PAUSED, roster
GOLDEN = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'golden', 'pipeline-sequence.json')
B, OK, ACC = f'worktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\n', (0, 'OK'), (0, 'VERDICT: ACCEPT')
GO, TAIL = [(0, B), None, OK], [ACC, None, OK, None]       # build → scope → tests done; review accepts → merge → verify on main → closed
SCENARIOS = {'happy': GO + TAIL, 'test_fail_retry': GO[:2] + [(1, 'FAILED (failures=1)')] + GO + TAIL,
             'review_reject_fix': GO + [(0, 'BLOCKER: a -> foo.py:3 -> KeyError\nVERDICT: REJECT')] + GO + TAIL,
             'quota_wait': [{'q': {'claude': False}, 'f': (1, B + PAUSED)}, None, {'q': {'claude': True}}] + GO,
             'merge_conflict_park': GO + [ACC, {'m': 1}], 'verify_rollback': GO + TAIL[:2] + [(1, 'FAILED')]}
EXTRA = {'heavy': ({'grade': 'heavy'}, {}, [(0, plan_text([CARD, CARD])), None, {'k': 1}, None, OK]),   # k: children  r: report  l: landing
         'remote_branch': ({}, {'integration': 'remote_branch', 'remote': 'up'},     # push → wait → new commit: scope → push again → landed
                           GO + [ACC, None, None, {'l': {'state': 'updated', 'sha': 'beef' * 3}}, None, OK, None, {'l': {'state': 'landed'}}]),
         'remote_env': ({'env': 'fit'}, {}, [None, {'r': 'progress'}, {'r': 'done'}])}       # claim ticket → report within the lease → closed

# 12-10 6f34e998: the visual-change sequence deliberately leaves the live run directory in the same tick as verify.
# Keep this new golden beside its replay because this card's scope omits the shared golden JSON.
CONFIRM_TAIL = [
    [['parked', 'park', 'awaiting_confirmation: visual change merged and tested; waits for the owner before deploy'], None],
]


class PipelineGolden(Base):
    @classmethod
    def setUpClass(cls):                                    # Base.setUp clears the state folder and the local token: restore it for later tests
        st, keep = os.path.expanduser(paths.DEFAULTS['STATE']), tempfile.mkdtemp()
        os.path.isdir(st) and shutil.copytree(st, keep, symlinks=True, dirs_exist_ok=True)
        cls.addClassCleanup(lambda: (shutil.rmtree(st, True), shutil.copytree(keep, st, symlinks=True), shutil.rmtree(keep, True)))

    def replay(self, ticks, kw=None, proj=None, changed='orchestration/foo.py'):
        self.setUp()                                        # a clean state with a fake environment queue, engine version, settings and project
        t, q, e, orig, self.land = task(**kw or {}), tempfile.mkdtemp(), tempfile.mkdtemp(), qr._proj, None
        [os.makedirs(os.path.join(q, *p)) for p in (('fit', 'in'), ('hub', 'in'), ('hub', 'done'))] + [os.mkdir(os.path.join(e, 'abcdef1'))]
        json.dump({'environments': {'fit': {'enabled': True, 'account': getpass.getuser(), 'project': {'repo': '/r', 'test': 't'}, 'grades': ['simple']}}}, open(e + '/e.json', 'w'))
        for p in (mock.patch.dict(os.environ, {'AVALON_QUEUE': q, 'AVALON_ENGINE': e}), mock.patch.object(environments, 'DEFAULT_PATH', e + '/e.json'),
                  mock.patch.object(qr, '_final_cmd', return_value='true'), mock.patch.object(forge, 'call', side_effect=lambda *a: self.land),
                  mock.patch.object(qr, '_proj', side_effect=lambda st: dict(orig(st), **proj or {}))):
            self.enterContext(p)
        json.dump({'tasks': [t]}, open(self.backlog, 'w'))
        qr.start(t, self.cfg, NOW)
        self.git = {'diff --name-only': f'{changed}\n', 'diff --numstat': f'3\t1\t{changed}\n',
                    'diff': '+x\n', 'rev-parse': 'abc1234\n', 'log': '2226035\n9999999\n'}
        rows, quota = [], {'codex': False}
        for op in ticks:
            if isinstance(op, dict):                        # q: quota  m: exit code of the merge  f: result of the child process
                quota, self.merge_rc = op.get('q', quota), op.get('m', 0)
                any(quota.values()) and roster(claude=NOW + 1)      # a reading taken after the wait began: quota is back
                op.get('k') and self.close_kids(), op.get('r') and json.dump({'kind': op['r'], 'merge_sha': 'abc1234'}, open(f'{q}/hub/in/t1.1.{op["r"]}.json', 'w'))
                self.land, op = op.get('l', self.land), op.get('f')
            op and self.finish('t1', *op)
            a, st = self.step(t, quota=quota), qr.load('t1')
            rows.append([a and [a['step'], a['action'], a['reason']], st and st['step']])
        return rows

    def close_kids(self):
        d = json.load(open(self.backlog))
        json.dump(dict(d, tasks=[dict(x, status='done') if x.get('parent') else x for x in d['tasks']]), open(self.backlog, 'w'))

    def test_sequences_match_golden(self):
        got = {**{k: self.replay(v) for k, v in SCENARIOS.items()}, **{k: self.replay(v, kw, pj) for k, (kw, pj, v) in EXTRA.items()}}
        if os.environ.get('UPDATE_GOLDEN') == '1':
            pathlib.Path(GOLDEN).write_text('{' + ',\n'.join(f'"{k}": {json.dumps(v, ensure_ascii=False)}' for k, v in got.items()) + '}\n')
        self.assertEqual(got, json.loads(pathlib.Path(GOLDEN).read_text()), 'pipeline sequence changed; if intended rerun with UPDATE_GOLDEN=1')

    def test_visual_change_sequence_parks_after_verify(self):
        page = 'hub-web/quest.html'
        contract = dict(task()['contract'], allowed_paths=[page], confirm_before_deploy=True)
        self.assertEqual(self.replay(GO + TAIL[:-1], {'contract': contract}, changed=page)[-1:], CONFIRM_TAIL)


import copy, re, unittest                                     # noqa: E402
import pipelines as pl                                      # noqa: E402
STEP_LIT = re.compile(r"""(?:\[['"]step['"]\]\s*=|\bstep\s*=)\s*['"]([\w-]+)['"]""")   # st['step'] = 'x' or st.update(step='x')


class PipelineData(unittest.TestCase):
    """Pipeline data and composition rules: the real data passes, and each rule rejects one bad example."""
    def bad(self, edit, needle):
        p = copy.deepcopy(pl.PIPELINES['change'])
        edit(p)
        errs = pl.validate(p)
        self.assertTrue(any(needle in e for e in errs), errs)

    def drop(self, p, src, on):
        p['edges'] = [e for e in p['edges'] if (e['from'], e['on']) != (src, on)]

    def test_change_is_valid_and_complete(self):
        p = pl.PIPELINES['change']
        self.assertEqual(pl.validate(p), [])
        self.assertEqual(pl.schema_check.validate(p, pl.schema_check.rjson(pl.SCHEMA)), [])
        self.assertLessEqual({'read', 'plan', 'children', 'final', 'build', 'scope', 'test', 'review', 'merge', 'verify',
                              'post', 'post-stopped', 'deploy', 'done', 'parked', 'remote', 'landing'}, set(p['steps']))
        back = {(e['from'], e['to']) for e in p['edges'] if e.get('back')}
        self.assertEqual(back, {('review', 'build'), ('merge', 'test'), ('landing', 'scope'), ('test', 'build'), ('scope', 'build'),
                                ('test', 'merge'), ('final', 'children')})

    def test_runner_sets_no_literal_step(self):
        """Step changes in quest_runner go through next_step (the pipeline's edges); only parked and closed may be written by name."""
        src = pathlib.Path(qr.__file__).read_text()
        lit = STEP_LIT.findall(src)
        self.assertTrue(lit)                                # the scan itself finds something (the writes of end states)
        self.assertLessEqual(set(lit), {'parked', 'done', 'post-stopped'}, 'set the step via next_step(st, edge), not a literal name')
        for snip in ("st['step'] = 'build'", "st.update(step='merge')", "o['step']='scope'"):
            self.assertTrue(STEP_LIT.findall(snip), snip)

    def test_kind_and_next_step(self):
        self.assertEqual((pl.kind_of({}), pl.kind_of({'kind': 'report'})), ('change', 'report'))
        self.assertEqual(pl.next_step('change', 'review', 'reject'), 'build')
        self.assertEqual(pl.next_step('change', 'test', 'ok'), 'review')
        with self.assertRaises(ValueError):
            pl.next_step('change', 'build', 'merged')

    def test_schema_rejects_bad_shape(self):
        self.bad(lambda p: p['edges'].append({'from': 'read', 'to': 'done'}), 'schema')
        self.bad(lambda p: p.update(extra=1), 'schema')

    def test_unknown_step_and_duplicate_edge(self):
        self.bad(lambda p: p['edges'].append(pl._e('read', 'odd', 'nowhere')), 'unknown step')
        self.bad(lambda p: p['edges'].append(pl._e('read', 'simple', 'plan')), 'duplicate edge')

    def test_merge_needs_scope_test_review(self):
        self.bad(lambda p: p['edges'].append(pl._e('build', 'fast', 'merge')), "without passing 'scope'")
        self.bad(lambda p: p['edges'].append(pl._e('scope', 'fast', 'merge')), "without passing 'test'")
        self.bad(lambda p: p['edges'].append(pl._e('test', 'fast', 'merge')), "without passing 'review'")
        self.bad(lambda p: (p['steps'].append('push'), p['edges'].extend([pl._e('build', 'push', 'push'), pl._e('push', 'ok', 'done')])),
                 "'push' reachable without passing")

    def test_deploy_needs_merge_and_verify(self):
        self.bad(lambda p: p['edges'].append(pl._e('review', 'ship', 'deploy')), "'deploy' reachable without passing 'merge'")
        self.bad(lambda p: p['edges'].append(pl._e('merge', 'ship', 'deploy')), "'deploy' reachable without passing 'verify'")

    def test_every_path_ends_done_or_parked(self):
        self.bad(lambda p: self.drop(p, 'post', 'ok'), "path ends at 'post'")
        self.bad(lambda p: p['edges'].append(pl._e('done', 'again', 'read')), 'terminal step')
        self.bad(lambda p: p['steps'].append('orphan'), "'orphan' is unreachable")

    def test_cycle_needs_declared_back_edge(self):
        self.bad(lambda p: p['edges'].append(pl._e('review', 'again', 'test')), 'cycle via undeclared back-edge')

    def test_every_step_declares_resources(self):
        self.bad(lambda p: p['resources'].pop('build'), "step 'build' has no resource declaration")
        self.bad(lambda p: p['resources'].update(ghost={'uses': [], 'live': False}), "unknown step 'ghost'")
        self.bad(lambda p: p['resources']['test'].update(uses=['gpu']), "unknown resource kind 'gpu'")
        self.bad(lambda p: p['resources']['final']['modes']['cmd'].update(uses=['cpu']), "unknown resource kind 'cpu'")
        self.bad(lambda p: p['resources']['read'].pop('live'), 'schema')
        self.bad(lambda p: p['resources']['confirm'].update(live=True), 'owner-wait step')

    def test_runtime_reads_resource_declarations(self):
        """Step lists come from the declared resources: a fake step that declares `test` gets a test slot without any list being changed."""
        import scheduler, quest_board
        # confirm waits only for the owner and the card moves to parked/ (pipelines.OWNER_WAITS), so it holds no slot
        self.assertEqual(scheduler.FREE_STEPS, ('children', scheduler.CPU_FINAL, 'confirm', 'done', 'parked'))
        self.assertEqual(set(quest_board.MODEL_STEPS), {'read', 'plan', 'build', 'review', 'final'})
        self.assertEqual(set(quest_board.WORK_STEPS), {'read', 'build', 'scope', 'test', 'review'})
        self.assertEqual(set(pl.steps_using('deploy')), {'verify', 'deploy', 'post'})
        p = copy.deepcopy(pl.PIPELINES['change'])
        p['steps'].append('lint')
        p['resources']['lint'] = pl._r('test')
        p['edges'] += [pl._e('read', 'lint', 'lint'), pl._e('lint', 'ok', 'done')]
        p['slots'][0]['steps'].append('lint')
        self.assertEqual(pl.validate(p), [])
        slots, got = tempfile.mkdtemp(), []
        self.addCleanup(shutil.rmtree, slots, True)
        with mock.patch.dict(pl.PIPELINES, {'change': p}), mock.patch.object(qr, 'state_dir', lambda name: slots):
            self.assertIn('lint', pl.steps_using('test'))
            act = qr._with_cpu({'id': 'f1', 'step': 'lint'}, {'cpu_slots': 1}, NOW, lambda slot: got.append((slot, qr.cpu_used(1))) or 'ran')
            self.assertEqual(act, 'ran')
            self.assertIsInstance(got[0][0], int)
            self.assertEqual(got[0][1], 1)                  # it holds the only test slot while it runs
            with self.assertRaises(ValueError):             # a step that does not declare `test` gets no slot
                qr._with_cpu({'id': 'f2', 'step': 'scope'}, {'cpu_slots': 1}, NOW, lambda slot: 'ran')


def mini(family, *chain):
    """A small pipeline for tests: read → chain… → done (every step: fail → parked), labelled with a family."""
    seq = ['read', *chain, 'done']
    return {'family': family, 'start': 'read', 'slots': 'progress', 'steps': seq + ['parked'], 'resources': {s: pl._r() for s in seq + ['parked']},
            'edges': [pl._e(a, 'ok', b) for a, b in zip(seq, seq[1:])] + [pl._e(s, 'fail', 'parked') for s in seq[:-1]]}


class FamilyAndMothership(unittest.TestCase):
    """Family rules and the mothership core: one passing and one rejected example for each rule."""
    def test_report_family_cannot_merge_push_or_deploy(self):
        self.assertEqual(pl.validate(mini('report', 'gather', 'write')), [])
        for s in ('merge', 'push', 'deploy'):
            self.assertIn(f"report pipeline cannot contain {s!r}", pl.validate(mini('report', 'write', s)))
        self.assertIn('schema', pl.validate(mini('weird', 'write'))[0])

    def test_plan_family_spawn_needs_approve(self):
        self.assertEqual(pl.validate(mini('plan', 'draft', 'approve', 'spawn')), [])
        self.assertIn("plan pipeline: 'spawn' reachable without passing 'approve'", pl.validate(mini('plan', 'draft', 'spawn')))
        p = mini('plan', 'draft', 'approve', 'spawn')
        p['edges'].append(pl._e('draft', 'rush', 'spawn'))                    # a shortcut around the approval
        self.assertIn("plan pipeline: 'spawn' reachable without passing 'approve'", pl.validate(p))
        self.assertEqual(pl.validate(mini('change', 'draft', 'spawn')), [])   # only the plan family is under this rule

    def bad(self, edit, needle):
        p = copy.deepcopy(pl.PIPELINES['change'])
        edit(p)
        errs = pl.validate(p)
        self.assertTrue(any(needle in e for e in errs), errs)

    def test_mothership_segment_is_core(self):
        self.assertEqual(pl._mothership_errs(pl.PIPELINES['change']), [])
        self.assertEqual(pl.validate(mini('change', 'build')), [])            # no children, no mothership part
        swap = lambda p, src, on, **kw: p.update(edges=[dict(e, **kw) if (e['from'], e['on']) == (src, on) else e for e in p['edges']])
        self.bad(lambda p: swap(p, 'final', 'fix', to='parked', back=False), "mothership edge final--fix->children missing")
        self.bad(lambda p: swap(p, 'children', 'ok', to='done'), "mothership edge children--ok->final missing")
        self.bad(lambda p: p['edges'].append(pl._e('final', 'skip', 'parked')), 'changes the core mothership segment')
        self.bad(lambda p: p['edges'].append(pl._e('read', 'kids', 'children')), 'changes the core mothership segment')

    def test_apply_template_sets_only_parameters(self):
        out = pl.apply_template('change', {'max_children': 4, 'final_cmd': 'tests/run.sh', 'child_kind': 'report', 'child_template': 'paper'})
        self.assertEqual(out['params']['max_children'], 4)
        self.assertEqual((out['steps'], out['edges']), (pl.PIPELINES['change']['steps'], pl.PIPELINES['change']['edges']))
        self.assertNotIn('params', pl.PIPELINES['change'])                    # the original data is unchanged
        for t in ({'steps': ['read']}, {'edges': []}, {'resources': {}}, {'max_children': 2, 'start': 'plan'}):
            with self.assertRaisesRegex(ValueError, 'only set mothership parameters'):
                pl.apply_template('change', t)
        with self.assertRaisesRegex(ValueError, 'invalid'):
            pl.apply_template('change', {'max_children': 0})
        with mock.patch.dict(pl.PIPELINES, {'r': mini('report', 'write')}), self.assertRaisesRegex(ValueError, 'no mothership'):
            pl.apply_template('r', {'max_children': 2})


class StageSlots(unittest.TestCase):
    """Slots of the stage lights: one passing and one rejected example for each rule, and slot_state."""
    def bad(self, slots, needle, base=None):
        p = copy.deepcopy(base or mini('report', 'write'))
        p['slots'] = slots
        self.assertTrue(any(needle in e for e in pl.validate(p)), pl.validate(p))

    def test_slot_rules(self):
        for ok in ('progress', [{'label': 'all', 'steps': ['read', 'write']}], [{'label': 'w', 'steps': ['read', 'write']}]):
            p = dict(mini('report', 'write'), slots=ok)
            self.assertEqual(pl.validate(p), [])
        seven = [{'label': f's{i}', 'steps': [s]} for i, s in enumerate(['read', 'a', 'b', 'c', 'd', 'e', 'f'])]
        p = mini('report', 'a', 'b', 'c', 'd', 'e', 'f')
        self.assertEqual(pl.validate(dict(p, slots=seven)), [])
        self.bad([], 'need 1-7', p)
        self.bad(seven + [{'label': 'x', 'steps': []}], 'need 1-7', p)
        self.bad([{'label': '', 'steps': ['read', 'write']}], 'label')
        self.bad([{'label': 'x' * (pl.LABEL_MAX + 1), 'steps': ['read', 'write']}], 'label')
        self.bad([{'label': 'a', 'steps': ['read', 'write']}, {'label': 'b', 'steps': ['write']}], 'more than one slot')
        self.bad([{'label': 'a', 'steps': ['read', 'write', 'nope']}], 'is unknown')
        self.bad([{'label': 'a', 'steps': ['read']}], "'write' is not in any slot")
        self.bad([{'label': 'a', 'steps': ['read', 'write', 'done']}], 'terminal')
        self.bad('nonsense', 'slots must be')

    def test_declared_slots(self):
        c = pl.PIPELINES['change']
        self.assertEqual([x['label'] for x in c['slots']], ['build', 'test', 'review', 'deploy', 'confirm'])
        self.assertEqual([x['label'] for x in pl.MOTHERSHIP_SLOTS], ['plan', 'children', 'final', 'done'])
        self.bad(c['slots'] + [{'label': 'p', 'steps': ['plan']}], 'core mothership', c)       # mothership steps may not be in the ordinary lights
        self.assertEqual(pl.apply_template('change', {'max_children': 3})['slots'], c['slots'])
        with self.assertRaises(ValueError):
            pl.apply_template('change', {'slots': 'progress'})

    def test_slot_state(self):
        labels = ['build', 'test', 'review', 'deploy', 'confirm']
        self.assertEqual(pl.slot_state('change', 'scope', ['read', 'build']), (labels, 0, 'active'))
        self.assertEqual(pl.slot_state('change', 'review', ['read', 'build', 'test']), (labels, 2, 'active'))
        self.assertEqual(pl.slot_state('change', 'done', ['read', 'build']), (labels, 5, 'done'))
        self.assertEqual(pl.slot_state('change', 'parked', ['read', 'build', 'test']), (labels, 1, 'parked'))
        mother = ['plan', 'children', 'final', 'done']
        self.assertEqual(pl.slot_state('change', 'children', ['read', 'plan']), (mother, 1, 'active'))
        self.assertEqual(pl.slot_state('change', 'done', ['read', 'plan', 'children', 'final']), (mother, 3, 'done'))
        with mock.patch.dict(pl.PIPELINES, {'r': mini('report', 'a', 'b')}):                    # progress: finished stages / all stages
            self.assertEqual(pl.slot_state('r', 'b', ['read', 'a']), (None, 2 / 3, 'active'))
            self.assertEqual(pl.slot_state('r', 'done', ['read', 'a', 'b']), (None, 1.0, 'done'))

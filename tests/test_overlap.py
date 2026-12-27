"""The scheduler's overlap gate: a card does not start when its allowed_paths meet those of a running card, and the queue goes on to the next one."""
import _util  # noqa: F401  replaces HOME first
import unittest
from unittest import mock

import quest_runner as qr, scheduler
from test_scheduler import CFG, q, snap

FILES = ['orchestration/quest_runner.py', 'orchestration/scheduler.py', 'tests/test_scheduler.py']


class Overlap(unittest.TestCase):
    def decide(self, quests, running=('r',), **kw):
        cfg = {**CFG, **kw.pop('cfg', {})}
        return scheduler.decide(snap(quests, running=running, files=FILES, **kw), cfg)

    def running(self, allowed=('orchestration/quest_runner.py',), **kw):
        return q('r', state='running', allowed=list(allowed), **kw)

    def test_glob_candidate_overlapping_running_card_waits_with_paths(self):
        d = self.decide([self.running(), q('a', allowed=['orchestration/*.py'])])
        self.assertEqual(d['action'], 'noop')
        self.assertIn('overlaps running r on orchestration/quest_runner.py', d['skipped']['a'])

    def test_non_overlapping_candidate_starts(self):
        d = self.decide([self.running(), q('a', allowed=['tests/test_x.py'])])
        self.assertEqual((d['action'], d['quest_id']), ('start', 'a'))

    def test_queue_not_blocked_by_overlapping_card(self):
        d = self.decide([self.running(), q('a', allowed=['orchestration/quest_runner.py'], added=scheduler.DAY),
                         q('b', allowed=['tests/test_x.py'])])
        self.assertEqual((d['action'], d['quest_id']), ('start', 'b'))
        self.assertIn('overlaps running r', d['skipped']['a'])

    def test_same_new_file_on_both_sides_overlaps(self):
        d = self.decide([self.running(['orchestration/brand_new.py']), q('a', allowed=['orchestration/brand_new.py'])])
        self.assertIn('overlaps running r on orchestration/brand_new.py', d['skipped']['a'])

    def test_new_literal_matches_other_sides_glob(self):
        d = self.decide([self.running(['orchestration/*.py']), q('a', allowed=['orchestration/brand_new.py'])])
        self.assertEqual(d['action'], 'noop')

    def test_changed_files_of_running_card_count(self):
        s = [self.running(['docs/x.md']), q('a', allowed=['orchestration/scheduler.py'])]
        d = scheduler.decide(snap(s, files=FILES, running=[]) | {'running': [
            {'id': 'r', 'chain': None, 'changed': ['orchestration/scheduler.py']}]}, CFG)
        self.assertIn('overlaps running r on orchestration/scheduler.py', d['skipped']['a'])

    def test_overlap_ignore_paths_do_not_count(self):
        d = self.decide([self.running(['orchestration/quest_runner.py', 'orchestration/scheduler.json']),
                         q('a', allowed=['orchestration/scheduler.json'])], cfg={'overlap_ignore': ['orchestration/scheduler.json']})
        self.assertEqual((d['action'], d['quest_id']), ('start', 'a'))

    def test_heavy_parent_in_children_step_does_not_block(self):
        quests = [self.running(['orchestration/*.py']), q('a', allowed=['orchestration/scheduler.py'])]
        d = self.decide(quests, steps={'r': 'children'})
        self.assertEqual((d['action'], d['quest_id']), ('start', 'a'))
        quests[0]['state'] = 'children'
        self.assertEqual(self.decide(quests)['quest_id'], 'a')

    def test_reason_lists_at_most_three_paths(self):
        d = self.decide([self.running(['orchestration/*.py', 'tests/*.py']), q('a', allowed=['orchestration/*.py', 'tests/*.py'])])
        paths = d['skipped']['a'].split(' on ', 1)[1].split(', ')
        self.assertEqual(len(paths), 3)

    def test_card_without_allowed_paths_not_checked(self):
        self.assertEqual(self.decide([self.running(), q('a')])['quest_id'], 'a')
    def past_scope(self, step, cand, changed=('tests/test_a.py', 'tests/test_b.py')):
        run = [{'id': 'r', 'chain': None, 'changed': list(changed)}]
        files = FILES + ['tests/test_a.py', 'tests/test_b.py', 'tests/test_c.py']
        quests = [self.running(['tests/', 'orchestration/tests/']), q('a', allowed=cand)]
        return scheduler.decide(snap(quests, running=['r'], files=files) | {'running': run, 'steps': {'r': step}}, CFG)

    def test_past_scope_card_blocks_only_on_changed_files(self):
        for step in scheduler.PAST_SCOPE_STEPS:
            d = self.past_scope(step, ['tests/test_c.py'])
            self.assertEqual((d['action'], d['quest_id']), ('start', 'a'), step)
            d = self.past_scope(step, ['tests/test_a.py'])
            self.assertIn('overlaps running r on tests/test_a.py', d['skipped']['a'])

    def test_build_card_still_uses_allowed_paths(self):
        d = self.past_scope('build', ['tests/test_c.py'])
        self.assertIn('overlaps running r', d['skipped']['a'])

    def test_unreadable_changed_files_fall_back_to_allowed(self):
        run = [{'id': 'r', 'chain': None, 'changed': None}]
        quests = [self.running(['tests/']), q('a', allowed=['tests/test_c.py'])]
        d = scheduler.decide(snap(quests, running=['r'], files=FILES) | {'running': run, 'steps': {'r': 'test'}}, CFG)
        self.assertIn('overlaps running r', d['skipped']['a'])


class SoftDocs(unittest.TestCase):
    """Two cards that both list docs/ may run together when their code paths do not meet; docs/ is a soft overlap."""
    FILES = FILES + ['docs/settings/rules.md', 'docs/README.md', 'docs/api/schema.json']

    def decide(self, cand, step='test', changed=('docs/settings/rules.md', 'orchestration/quest_runner.py')):
        run = q('f5352ecc', state='running', allowed=['docs/', 'orchestration/quest_runner.py'])
        s = snap([run, q('a', allowed=cand)], running=['f5352ecc'], files=self.FILES)
        s |= {'running': [{'id': 'f5352ecc', 'chain': None, 'changed': list(changed)}], 'steps': {'f5352ecc': step}}
        return scheduler.decide(s, CFG)

    def test_both_declaring_docs_start_when_code_does_not_overlap(self):
        for step, cand in (('scope', ['docs/', 'orchestration/scheduler.py']), ('test', ['docs/', 'orchestration/scheduler.py']),
                           ('build', ['docs/settings/rules.md', 'tests/test_x.py'])):
            d = self.decide(cand, step, changed=('docs/settings/rules.md',))
            self.assertEqual((d['action'], d['quest_id']), ('start', 'a'), (step, cand, d['skipped']))
        d = self.decide(['docs/', 'orchestration/scheduler.py'], 'build')    # both list docs/ during the build: docs/api/schema.json still blocks
        self.assertIn('on docs/api/schema.json', d['skipped']['a'])

    def test_code_still_blocks(self):
        d = self.decide(['docs/', 'orchestration/quest_runner.py'])
        self.assertIn('overlaps running f5352ecc on orchestration/quest_runner.py', d['skipped']['a'])

    def test_non_markdown_under_docs_still_blocks_while_declared(self):
        d = self.decide(['docs/api/schema.json'], step='build')
        self.assertIn('on docs/api/schema.json', d['skipped']['a'])
        self.assertEqual(self.decide(['docs/api/schema.json'])['quest_id'], 'a')    # after the build only the diff counts: not changed, may start


class SoftListsAndTests(unittest.TestCase):
    """Cards that share only lists or test files run side by side; code, shared test helpers and the whole folder tests/ still block."""
    SOFT = ['docs/*.md', 'orchestration/file-owners.json', 'orchestration/engine-files.json', 'tests/test_*.py']
    FILES = FILES + ['orchestration/file-owners.json', 'orchestration/engine-files.json',
                     'tests/test_x.py', 'tests/_util.py', 'tests/run.sh']

    def decide(self, shared, step):
        run = q('r', state='running', allowed=['orchestration/quest_runner.py', shared])
        s = snap([run, q('a', allowed=['orchestration/scheduler.py', shared])], running=['r'], files=self.FILES)
        s |= {'running': [{'id': 'r', 'chain': None, 'changed': [shared]}], 'steps': {'r': step}}
        return scheduler.decide(s, {**CFG, 'soft_overlap': self.SOFT})

    def test_shared_list_or_test_file_starts(self):
        for shared in ('orchestration/file-owners.json', 'orchestration/engine-files.json', 'tests/test_x.py'):
            for step in ('build', 'test'):
                d = self.decide(shared, step)
                self.assertEqual((d['action'], d.get('quest_id')), ('start', 'a'), (shared, step, d['skipped']))

    def test_code_and_shared_test_parts_still_block(self):
        for shared in ('orchestration/quest_runner.py', 'tests/_util.py', 'tests/run.sh'):
            for step in ('build', 'test'):
                self.assertIn(f'overlaps running r on {shared}', self.decide(shared, step)['skipped']['a'], (shared, step))
        self.assertIn('overlaps running r on tests/', self.decide('tests/', 'build')['skipped']['a'])

    def test_scope_widened_onto_list_does_not_wait(self):
        def held(path):
            other = {'id': 'r', 'contract': {'allowed_paths': [path]}}
            st = {'id': 'a', 'step': 'build', 'round': 1, 'history': [], 'widen_check': True, 'scope_widened': [path]}
            with mock.patch.dict(qr._widen_held.__globals__, {'_running_others': lambda _st: ({'r': None}, {'r': other}),
                                                             '_widen_card': lambda *a: None}), mock.patch.object(qr, 'save'):
                return qr._widen_held(st, {}, {'soft_overlap': self.SOFT}, 1_800_000_000)
        self.assertIsNone(held('orchestration/file-owners.json'))
        self.assertIn('held by r', held('orchestration/quest_runner.py')['reason'])


if __name__ == '__main__':
    unittest.main()

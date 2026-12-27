"""The overlap gate compares only cards of the same project: the same relative path in another repository does not block."""
import _util  # noqa: F401
import unittest

import scheduler
from test_scheduler import CFG, q, snap


def hold(cand, run):
    s = snap([run, cand], running=[run['id']], files=[])
    return scheduler._gate(cand, None, s, CFG, {x['id']: x for x in s['quests']}, 1, {run['id']: None}, set())


class OverlapProjects(unittest.TestCase):
    def test_different_projects_same_path_no_hold(self):
        why = hold(q('b', project='physics', allowed=['tests/t.py']), q('a', state='running', project='core', allowed=['tests/t.py']))
        self.assertNotIn('overlaps', why or '')

    def test_same_project_holds_and_names_project(self):
        why = hold(q('b', project='physics', allowed=['tests/t.py']), q('a', state='running', project='physics', allowed=['tests/t.py']))
        self.assertIn('overlaps running a on tests/t.py', why)
        self.assertIn('physics', why)

    def test_missing_project_is_default(self):
        why = hold(q('b', allowed=['x.py']), q('a', state='running', project='core', allowed=['x.py']))
        self.assertIn('overlaps running a', why)
        why = hold(q('b', allowed=['x.py']), q('a', state='running', project='physics', allowed=['x.py']))
        self.assertNotIn('overlaps', why or '')


class FromTasks(unittest.TestCase):
    """The path that builds cards for the shadow decision (_quests) keeps the project field."""

    def run_decide(self, pa, pb):
        tasks = [{'id': i, 'status': st, 'project': p, 'contract': {'allowed_paths': ['tests/t.py']}}
                 for i, st, p in (('a', 'doing', pa), ('b', 'todo', pb))]
        s = snap(scheduler._quests(tasks), running=['a'], files=[])
        by_id = {x['id']: x for x in s['quests']}
        return scheduler._gate(by_id['b'], None, s, CFG, by_id, 1, {'a': None}, set())

    def test_different_projects_no_hold(self):
        self.assertNotIn('overlaps', self.run_decide('core', 'physics') or '')

    def test_same_project_names_project(self):
        self.assertIn('physics', self.run_decide('physics', 'physics'))


if __name__ == '__main__':
    unittest.main()

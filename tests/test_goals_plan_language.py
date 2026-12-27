"""A goal written in another language than the interface can still open its planned drafts as cards."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest
from unittest.mock import patch

import brief, goals, goals_plan as gp
import test_goals_plan as P


class PlanLanguage(unittest.TestCase):
    def test_a_chinese_goal_under_each_interface_language(self):
        P.GoalsPlanTest.setUp(self)
        for lang in ('en', 'zh-TW', 'zh-CN', 'ja'):
            for name, title in (('年底前不用停下來游完一公里', '挑一雙合適的蛙鞋並且先試穿再決定'), ('Swim a kilometre', 'Pick fins')):
                with self.subTest(lang=lang, name=name), patch.object(brief, '_interface_lang', lambda _=None: lang):
                    g = goals.create(name, 'arthur')['id']
                    draft = {**P.D, 'title': f'{title} {lang}', 'contract': {**P.D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}
                    gp.record(g, {'drafts': [draft]}, 'manual', {}, 0, 'p', 'x', now=P.NOW, backlog=self.backlog)
                    cid = gp.open_draft(g, gp.waiting(g)[0]['id'], 'arthur', 'go', backlog=self.backlog, state_dir=os.path.join(self.tmp, 'requests'))
                    card = next(t for t in json.load(open(self.backlog))['tasks'] if t['id'] == cid)
                    self.assertEqual(brief.check(card['brief'], lang), [])


if __name__ == '__main__':
    unittest.main()

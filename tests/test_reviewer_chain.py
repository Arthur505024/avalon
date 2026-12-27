"""The reviewer chain (quest_runner.review_chain / _reviewer, quest_rules._reviewer): fake quota and catalogue, no dispatch."""
import _util  # noqa: F401  replaces HOME first
import unittest
from unittest.mock import patch

import model_catalogue
import quest_rules
import quest_runner as qr

CFG = _util.fixture_config('scheduler.json', load=True)
CAT = {'vendors': {
    'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'}},
    'agclaude': {'roles': {'strongest': 'claude-fable-high'}},
    'codex': {'roles': {'strongest': 'astra', 'strong': 'sol'}},
    'gemini': {'roles': {'strongest': 'carbon', 'strong': 'pro', 'fast': 'flash'}},
    'grok': {'roles': {'strong': 'grok-big'}},
}, 'note': None}
OPUS = {'history': [], 'step': 'test', 'round': 1, 'built_by': ['claude', 'opus']}


class ReviewerChain(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(model_catalogue, 'resolve', return_value=CAT))
        self.enterContext(patch.object(qr, '_can_work', side_effect=lambda v: v != 'local'))

    def pick(self, st, q, cfg=CFG):
        st = dict(st, history=[])
        return qr._reviewer(st, q, {}, cfg), st

    def test_other_vendor_with_quota_and_strongest_model(self):   # the test name is older than review_pick: now the weakest model that qualifies
        who, st = self.pick(OPUS, {'codex': False, 'gemini': True, 'claude': True})
        self.assertEqual(who, ['gemini', '--model', 'pro'])           # review_pick: the weakest that qualifies, not the strongest
        self.assertNotIn('review_fallback', st)
        self.assertIn('codex (no quota)', st['history'][-1]['detail'])
        self.assertEqual(st['history'][-1]['event'], 'reviewer')

    def test_next_vendor_then_same_vendor(self):
        who, st = self.pick(OPUS, {'grok': True, 'claude': True})
        self.assertEqual(who, ['grok', '--model', 'grok-big'])         # grok strong = opus strong: not weaker
        who, st = self.pick(OPUS, {'claude': True})
        self.assertEqual((who, st['review_fallback']), (['claude', '--model', 'fable'], 'same-vendor'))
        self.assertIn('claude (same vendor)', st['history'][-1]['detail'])

    def test_codex_implementer_never_reviewed_by_codex(self):
        who, _ = self.pick({'built_by': ['codex', 'sol']}, {'codex': True, 'gemini': True})
        self.assertEqual(who, ['gemini', '--model', 'pro'])

    def test_agclaude_is_same_family_as_claude(self):
        cfg = dict(CFG, review_vendors=['agclaude', 'codex', 'claude'])
        who, st = self.pick(OPUS, {'agclaude': True, 'codex': True}, cfg)
        self.assertEqual(who, ['codex', '--model', 'sol'])
        self.assertIn('agclaude (same vendor)', st['history'][-1]['detail'])
        who, _ = self.pick({'built_by': ['agclaude', 'claude-fable-high']}, {'claude': True, 'agclaude': True},
                           dict(cfg, review_vendors=['claude', 'agclaude']))
        self.assertEqual(who[0], 'agclaude')                           # no other vendor can: the same vendor reviews

    def test_weaker_vendor_skipped(self):
        who, st = self.pick({'built_by': ['claude', 'fable']}, {'grok': True, 'gemini': True},
                            dict(CFG, review_vendors=['grok', 'gemini', 'claude']))
        self.assertEqual(who, ['gemini', '--model', 'carbon'])
        self.assertIn('grok (no model at least as strong as claude fable)', st['history'][-1]['detail'])
        who, st = self.pick({'built_by': ['claude', 'fable']}, {'grok': True, 'claude': True},
                            dict(CFG, review_vendors=['grok', 'claude']))
        self.assertEqual((who, st['review_fallback']), (['claude', '--model', 'fable'], 'same-vendor'))

    def test_cannot_read_worktree_skipped(self):
        who, st = self.pick(OPUS, {'local': True, 'claude': True}, dict(CFG, review_vendors=['local', 'claude']))
        self.assertEqual(st['review_fallback'], 'same-vendor')
        self.assertIn('local (cannot read worktree)', st['history'][-1]['detail'])

    def test_adopted_waits_without_any_quota(self):
        self.assertIsNone(self.pick({'source': 'adopted', 'agent': 'claude', 'model': 'opus'}, {})[0])

    def test_rules_page_text_follows_config(self):
        impl = {'simple': ['claude', 'opus']}
        r = quest_rules.rules(dict(CFG, crew_default=impl))[0]['reviewer']
        self.assertEqual(r['order'], ['codex', 'gemini', 'grok'])
        self.assertIn('codex → gemini → grok', r['text'])
        self.assertIn('claude fable', r['text'])
        r = quest_rules.rules(dict(CFG, crew_default=impl, review_vendors=['grok', 'claude']))[0]['reviewer']
        self.assertIn('first of grok that has quota', r['text'])
        self.assertNotIn('codex', r['text'])


if __name__ == '__main__':
    unittest.main()

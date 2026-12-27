"""`dispatch who` prints in the interface language (no Chinese in the English one); --json keeps the roster as it is."""
import _util  # replaces HOME first
import contextlib, importlib.machinery, importlib.util, io, re, types, unittest
from unittest import mock

NOW = 1_700_000_000        # fixed time
CJK = re.compile(r'[\u3000-\u9fff\uff00-\uffef]')


def load():
    ld = importlib.machinery.SourceFileLoader('dispatch_who_lang', f'{_util.CORE}/skills/dispatch/dispatch')
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld))
    ld.exec_module(m)
    return m


def agent(name, **kw):
    return {'agent': name, 'label': name.title(), 'installed': True, 'tested': True, 'ready': True, 'why_not': None, 'quota': None, **kw}


QUOTA = {'checked_at': NOW, 'windows': [{'name': '5h', 'used_pct': 12, 'resets_at': NOW + 3600},
                                        {'name': 'week', 'used_pct': 40, 'checked_at': NOW - 7200, 'stale': True}]}
WHY = ['服務沒有回應或模型不在', '保管庫沒有 aistudio 金鑰', '暫停:x', '沒有安裝', '沒有登入或還沒檢查到', '5h 額度已用 94%']
ROSTER = {'environment': 'me', 'checked_at': NOW, 'agents': [
    agent('a', quota=QUOTA, verify='ready'), agent('b', quota={'visible': False}, tested=False), agent('c', free=True), agent('d'),
    *[agent(f'n{i}', ready=False, why_not=w, installed=False) for i, w in enumerate(WHY)]]}


class WhoLanguage(unittest.TestCase):
    def setUp(self):
        self.d = load()

    def out(self, lang):
        mods = {'plans': types.SimpleNamespace(declared=lambda k: 'Pro' if k == 'a' else None),
                'estimate': types.SimpleNamespace(ingest=lambda w: 0)}
        buf = io.StringIO()
        with mock.patch.object(self.d, 'who', return_value=ROSTER), mock.patch.object(self.d, '_wjson'), \
                mock.patch.object(self.d.language, 'interface_language', return_value=lang), \
                mock.patch.object(self.d, '_orchestration', side_effect=mods.__getitem__), contextlib.redirect_stdout(buf):
            self.d.cmd_who(types.SimpleNamespace(refresh=False, json=False))
        return buf.getvalue()

    def test_english_and_japanese_interfaces_print_no_chinese(self):
        for lang in ('en', 'ja'):
            text = self.out(lang)
            self.assertIsNone(CJK.search(text), text)
        self.assertIn('- a: A — ready; plan Pro; quota: 5h 12% used (resets ', text)
        self.assertIn('not ready (5h quota 94% used)', text)

    def test_chinese_interface_keeps_the_old_text(self):
        t = self.d.taipei
        for lang in ('zh-TW', 'zh-CN'):
            text = self.out(lang)
            self.assertIn(f'- a:A — 可調度;方案 Pro;額度:5h 已用 12%(歸零 {t(NOW + 3600)});week 已用 40%({t(NOW - 7200)[-5:]} 讀,可能過期)[{t(NOW)} 讀];驗證:ready\n', text)
            self.assertIn('- d:D — 可調度;額度:讀不到\n', text)
            for w in WHY:
                self.assertIn(f'不可調度({w})', text)

    def test_every_language_has_the_same_keys(self):
        self.assertEqual(self.d.WHO_TEXT['zh'].keys(), self.d.WHO_TEXT['en'].keys())

    def test_providers_uses_host_local_model_when_set(self):
        import json
        plain = json.load(open(f'{_util.CORE}/skills/dispatch/providers.json'))['local']['model']
        for host, want in (('sample:1b', 'sample:1b'), ('', plain)):
            with mock.patch.object(self.d.vendors, 'LOCAL_MODEL', host):
                self.assertEqual(self.d.providers()['local']['model'], want)


if __name__ == '__main__':
    unittest.main()

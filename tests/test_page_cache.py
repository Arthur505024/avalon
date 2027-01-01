"""avalon/page_cache.py and the new pages: script, styles, words and markup are the copy taken when the server started, like the old pages."""
import _util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import i18n
from avalon import page_cache


class NewPages(unittest.TestCase):
    def test_a_change_on_disk_waits_for_the_restart(self):
        web = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for part in ('ui', 'i18n'):
            shutil.copytree(Path(_util.CORE, 'hub-web', part), web / part)
        self.enterContext(patch.object(i18n, 'interface_language', return_value='en'))

        def start(test=False):
            httpd = SimpleNamespace(serve_forever=Mock())
            page_cache.serve(httpd, web, test)
            return SimpleNamespace(server=httpd, path='/next/kit?lang=ja')
        live, test = start(), start(test=True)
        before = page_cache.read(live, 'ui/kit.html', web)
        for name, text in (('_shell.html', '<!-- new shell -->'), ('kit.html', '<p>new markup</p>'), ('core.js', '// new helper'), ('kit.js', '// new script'), ('kit.css', '/* new style */')):
            with open(web / 'ui' / name, 'a') as f:
                f.write('\n' + text + '\n')
        table = web / 'i18n/ui/strings.ja.json'
        table.write_text(json.dumps({**json.loads(table.read_text()), 'kit.title': 'new words'}))
        self.assertEqual(page_cache.read(live, 'ui/kit.html', web), before)
        after = page_cache.read(test, 'ui/kit.html', web)           # a test site reads the files each time
        self.assertEqual(after, page_cache.read(start(), 'ui/kit.html', web))
        for mark in (b'new shell', b'new markup', b'new helper', b'new script', b'new style', b'new words', b'<html lang="ja">'):
            self.assertNotIn(mark, before.replace(b'<html lang="ja">', b''))
            self.assertIn(mark, after)

    def test_a_page_that_is_not_there_is_not_found(self):
        with self.assertRaises(FileNotFoundError):
            page_cache.read(SimpleNamespace(path='/next/x'), 'ui/x.html', Path(_util.CORE, 'hub-web'))


if __name__ == '__main__':
    unittest.main()

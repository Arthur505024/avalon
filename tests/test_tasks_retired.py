"""The old Tasks page is gone: /tasks redirects to /quests, and the navigation of every page has only Quests."""
import _util
import json, os, re, unittest
from pathlib import Path
from unittest.mock import Mock

server = _util.load('tasks_retired_server', f'{_util.CORE}/hub-web/server.py')
WEB = f'{_util.CORE}/hub-web'


class TasksRetired(unittest.TestCase):
    def test_tasks_redirects_to_quests(self):
        for path in ('/tasks', '/tasks/'):
            h = Mock(path=path)
            h.who.return_value = ('owner', True)
            server.Handler.do_GET(h)
            h.send_response.assert_called_once_with(302)
            h.send_header.assert_any_call('Location', '/quests')
            h._page.assert_not_called()

    def test_page_files_are_gone(self):
        for f in ('tasks.html', 'tasks.src.html'):
            self.assertFalse(os.path.exists(f'{WEB}/{f}'), f)

    @_util.skipUnless('hub-web/index.src.html')
    def test_menus_link_quests_not_tasks(self):
        pages = sorted(p.name for p in Path(WEB).glob('*.html')
                       if '<div class="links">' in p.read_text(encoding='utf-8'))
        for must in ('index.html', 'talk.html', 'quest.html', 'vault.html'):
            self.assertIn(must, pages)
        for f in pages:
            html = Path(f'{WEB}/{f}').read_text(encoding='utf-8')
            self.assertNotIn('href="/tasks', html, f)
            self.assertNotRegex(html, r'>\s*(Open )?Tasks\s*<', f)
            links = re.search(r'<div class="links">(.*?)</div>', html).group(1)
            self.assertRegex(links, r'<a href="/quests"[^>]*>Quests</a>', f)

    @_util.skipUnless('hub-web/index.src.html')
    def test_index_operations_has_only_quest_board_button(self):
        html = Path(f'{WEB}/index.src.html').read_text(encoding='utf-8')
        table = json.loads(Path(f'{WEB}/i18n/index/strings.en.json').read_text(encoding='utf-8'))   # the page reads its words from the English table
        self.assertTrue(table['ops.quest_board'].startswith('Quest Board'))
        row = next(line for line in html.splitlines() if 'data-t="ops.quest_board"' in line and 'sec-cta' in line)
        self.assertEqual(re.findall(r'href="([^"]+)"', row), ['/quests'])
        self.assertEqual(table['acts.open_quests'], 'Open Quests')
        self.assertIn('<a class="btn sm" href="/quests">${T[\'acts.open_quests\']}</a>', html)


if __name__ == '__main__':
    unittest.main()

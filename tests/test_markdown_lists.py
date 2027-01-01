"""The page's own Markdown (hub-web/markdown.js, copied into talk.src.html): a numbered list keeps the numbers the writer gave,
whatever stands between the items, and a web address in a link stays readable. The owner answers "do 2" from what he sees."""
import _util
import json, os, re, shutil, subprocess, unittest

import paths

NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
WEB = os.path.join(_util.CORE, 'hub-web')
RUN = r'''
const [src, cases] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const md = new Function('esc', src + '; return md;')(esc);
console.log(JSON.stringify(cases.map(md)));
'''


def read(name):
    with open(os.path.join(WEB, name), encoding='utf-8') as f:
        return f.read()


def render(*cases):
    r = subprocess.run([NODE, '-e', RUN], input=json.dumps([read('markdown.js'), cases]), capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def numbers(html):
    return [int(n) for n in re.findall(r'<li value="(\d+)">', html)]


@unittest.skipUnless(NODE, 'node is not installed')
class MarkdownLists(unittest.TestCase):
    def test_numbers_survive_what_stands_between_the_items(self):
        for html in render('1. Keep\n\n2. Remove\n\n3. Ask', '1. Keep\n   - no cost\n   - slow\n2. Remove\n3. Ask',
                           '1. Keep\n```\nls\n```\n2. Remove\n3. Ask', '1. Keep\n\n   It costs nothing.\n\n2. Remove\n3. Ask'):
            self.assertEqual(numbers(html), [1, 2, 3], html)

    def test_a_list_written_as_1_1_1_still_counts(self):
        self.assertEqual(numbers(render('1. a\n1. b\n1. c')[0]), [1, 2, 3])

    def test_a_countdown_and_uneven_indents_keep_their_numbers(self):
        down, uneven = render('3. c\n2. b\n1. a', '1. a\n    1. x\n  1. y\n2. b')
        self.assertEqual(numbers(down), [3, 2, 1])
        self.assertEqual(uneven, '<ol><li value="1">a<ol><li value="1">x</li></ol><ol><li value="1">y</li></ol></li><li value="2">b</li></ol>')

    def test_nested_lists_sit_inside_their_item(self):
        both, mixed = render('- a\n- b\n  - c\n- d', '1. a\n   1. a-one\n   2. a-two\n2. b')
        self.assertEqual(both, '<ul><li>a</li><li>b<ul><li>c</li></ul></li><li>d</li></ul>')
        self.assertEqual(mixed, '<ol><li value="1">a<ol><li value="1">a-one</li><li value="2">a-two</li></ol></li><li value="2">b</li></ol>')

    def test_a_web_address_stays_readable_and_everything_is_escaped(self):
        link, note, bad = render('See [the report](https://example.test/a?b=1&c=2).', '[note](memory/x.md)', '1. <img src=x onerror=1>\n2. [<b>](https://e.test/"><img>)')
        self.assertEqual(link, '<p>See the report (https://example.test/a?b=1&amp;c=2).</p>')
        self.assertEqual(note, '<p>note</p>')
        self.assertNotIn('<img', bad)
        self.assertNotIn('<b>', bad)

    def test_the_copy_in_talk_is_the_shared_one(self):
        talk = read('talk.src.html')
        own = talk[talk.index('const inl = '):]
        self.assertTrue(own.startswith(read('markdown.js').rstrip()))


if __name__ == '__main__':
    unittest.main()

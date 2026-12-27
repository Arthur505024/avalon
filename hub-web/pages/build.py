"""Builds the page modules (index.json, then <module>/page.json, strings.json, <module>.js) into the end of quest.html's one script, so
/quests stays one request and runs under the page's script nonce. Edit the files here, then run: python3 hub-web/pages/build.py (tests/test_page_modules.py
fails while quest.html holds an older copy). A module file is one function expression: () => ({render(root, strings), refresh()})."""
import html as markup
import json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.dirname(HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(HERE))
import i18n  # noqa: E402
QUEST = os.path.join(HERE, '..', 'quest.html')
START, END = '// ════════ page modules', '// ════════ /page modules ════════'


def read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def words(d, key):
    """The string table as lines of up to ~250 characters, keys quoted by key()."""
    lines, cur = [], ''
    for k, v in d.items():
        item = key(k) + ': ' + json.dumps(v, ensure_ascii=False).replace('</', r'<\/')
        if cur and len(cur) + len(item) > 250:
            lines.append(cur + ','); cur = ''      # noqa: E702
        cur = (cur + ', ' if cur else '') + item
    return '{\n  ' + '\n  '.join(lines + [cur]) + '\n}'


def bundle(lang=i18n.DEFAULT_LANG, pages_dir=HERE):
    index = json.loads(read(os.path.join(pages_dir, 'index.json')))
    out = [START + ': built from hub-web/pages/ by its build.py; edit those files, then run it ════════',
           'SHELL.list(' + json.dumps(index['pages'], ensure_ascii=False) + ');']
    for name in [p['module'] for p in index['pages'] if 'module' in p]:
        mod_dir = os.path.join(pages_dir, name)
        meta, strings = json.loads(read(os.path.join(mod_dir, 'page.json'))), i18n.load_strings(mod_dir, lang)
        code = read(os.path.join(mod_dir, name + '.js')).strip().rstrip(';')
        assert '</script' not in code.lower() and meta['id'] == name, name
        out.append('SHELL.add(' + json.dumps(meta, ensure_ascii=False) + ', ' + words(strings, lambda k: "'" + k + "'") + ',\n' + code + ');')
    return '\n'.join(out + [END])


def built(html, lang=i18n.DEFAULT_LANG, pages_dir=HERE):
    """quest.html with its page-module block replaced by a fresh one."""
    a, b = html.index(START), html.index(END) + len(END)
    return html[:a] + bundle(lang=lang, pages_dir=pages_dir) + html[b:]


if __name__ == '__main__':
    lang = sys.argv[sys.argv.index('--lang') + 1] if '--lang' in sys.argv else i18n.DEFAULT_LANG
    html = read(QUEST)
    new = built(html, lang=lang)
    # Keep the default table inline for loading the page directly from disk.
    quest_strings = os.path.join(HERE, '..', 'i18n', 'quest')
    new = i18n.apply_page_strings(new, quest_strings, lang, line_limit=float('inf'))
    english = i18n.load_strings(quest_strings)
    new = re.sub(r'(<[^>]*\bdata-t="((?:nav|brand)\.[^"]+)"[^>]*>)[^<]*',
                 lambda m: m[1] + markup.escape(english[m[2]]), new)
    if new != html:
        with open(QUEST, 'w', encoding='utf-8') as f:
            f.write(new)
    print('quest.html ' + ('updated' if new != html else 'already current'), file=sys.stderr)

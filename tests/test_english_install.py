"""An install whose languages are English shows, stores and sends no Chinese. Chinese in a public program file belongs into a two-language table
(a dict with the key 'zh-TW', read through language.words) or into hub-web/i18n; what is still outside is listed in tests/fixtures/chinese-outside-tables.json,
and that list only shrinks. Comments and docstrings are not looked at. `python3 tests/test_english_install.py` prints the places, `... ratchet` lowers the list."""
import _util  # noqa: F401  first: it replaces HOME
import ast, io, json, os, re, sys, tokenize, unittest

import public_export

ROOT = _util.CORE
LIST = os.path.join(ROOT, 'tests', 'fixtures', 'chinese-outside-tables.json')
CJK = re.compile(r'[぀-ヿㇰ-ㇿ㐀-鿿豈-\ufaff\uff66-\uff9f\U00020000-\U0003ffff]')      # kana (half-width too) and Chinese characters
LANG_KEYS = {'zh-TW', 'zh-CN', 'zh', 'ja', 'Chinese', 'Japanese'}      # a value below one of these keys was chosen by language
HEREDOC = re.compile(r'''(?<!<)<<-?[ \t]*(['"]?)([A-Za-z_]\w*)\1''')
KINDS = ('read', 'by language', 'names', 'test data', 'to do')


def public_files():
    tree = public_export.worktree_tree(ROOT)
    return {p: data for p, (_, data) in tree.items() if not p.startswith('tests/')}      # the installer in the root too


def place(code, first, last, text, col=0):
    """[(line, piece)]: the text split over the source lines first..last on which its Chinese characters stand."""
    out, line, start, seen = [], first, 0, 0          # seen: the end of the Chinese character before
    for m in CJK.finditer(text):
        at = next(((i, c) for i in range(line, last + 1) if (c := code[i - 1].find(m[0], col if i == line else 0)) >= 0), None)
        if at and at[0] != line and seen:
            cut = text.rfind('\n', seen, m.start()) + 1 or m.start()
            out.append((line, text[start:cut].strip('\n')))
            start = cut
        if at:                                      # not there: written as an escape, so it stays on the line before
            line, col = at[0], at[1] + 1
        seen = m.end()
    return out + [(line, text[start:].strip('\n'))]


def python_code(src):
    """The lines without comments."""
    lines = src.split('\n')
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        if t.type == tokenize.COMMENT:
            lines[t.start[0] - 1] = lines[t.start[0] - 1][:t.start[1]]
    return lines


def shell_code(src):
    """The lines of a shell script without comments. A # in quotes or in a here-document is text."""
    out, quote, ends = [], '', []
    for line in src.split('\n'):
        if ends and not quote:
            if line.lstrip('\t') == ends[0]:
                ends.pop(0)
            out.append(line)
            continue
        i = 0
        while i < len(line):
            c = line[i]
            if c == '\\' and quote != "'":
                i += 1
            elif quote:
                quote = '' if c == quote else quote
            elif c in '"\'':
                quote = c
            elif c == '#' and (i == 0 or line[i - 1] in ' \t;&|()'):
                line = line[:i]
            elif m := HEREDOC.match(line, i):
                ends.append(m[2])
                i = m.end() - 1
            i += 1
        out.append(line)
    return out


def outside(src):
    """[(line, text)] of the string constants with Chinese or Japanese that no language key covers. Below the key 'en' nothing is covered."""
    tree, skip, out, code = ast.parse(src), set(), [], python_code(src)
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body and isinstance(n.body[0], ast.Expr):
            skip.add(n.body[0].value)
    def visit(n, english):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n not in skip and CJK.search(n.value):
            col = len(code[n.lineno - 1].encode()[:n.col_offset].decode())
            out.extend(place(code, n.lineno, n.end_lineno, n.value, col))
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                key = k.value if isinstance(k, ast.Constant) else None
                if k is not None:
                    visit(k, english)
                if english or key not in LANG_KEYS:
                    visit(v, english or key == 'en')
        else:
            for child in ast.iter_child_nodes(n):
                visit(child, english)
    visit(tree, False)
    return sorted(out)


def count(hits):
    """Characters, not strings: a sentence added to a string that already has Chinese counts too."""
    return sum(len(CJK.findall(t)) for _, t in hits)


def key_line(src, key):
    m = re.search(re.escape(json.dumps(key, ensure_ascii=False)) + r'\s*:', src)
    return src.count('\n', 0, m.start()) + 1 if m else 1


def found(files):
    """{file: [(line, text)]}: Python programs, shell scripts, and the English string tables of the pages."""
    out = {}
    for p, data in files.items():
        if re.search(r'/strings(\.en)?\.json$', p):
            src = data.decode('utf-8')
            hits = [(key_line(src, k), f'{k}: {v}') for k, v in json.loads(src).items() if CJK.search(json.dumps(v, ensure_ascii=False))]
        elif p.endswith('.py') or data.startswith(b'#!/usr/bin/env python3'):
            hits = outside(data.decode('utf-8'))
        elif p.endswith('.sh') or re.match(rb'#!.*\b(ba|da|z)?sh\b', data):
            hits = [(i, t.strip()) for i, t in enumerate(shell_code(data.decode('utf-8')), 1) if CJK.search(t)]
        else:
            continue
        if hits:
            out[p] = hits
    return out


def allowed():
    with open(LIST, encoding='utf-8') as f:
        return {k: v for k, v in json.load(f).items() if k != '_note'}


class EnglishInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = public_files()

    def test_no_new_chinese_outside_the_tables(self):
        got, may, bad = found(self.files), allowed(), []
        for p, hits in got.items():
            if (c := count(hits)) > (n := sum(may.get(p, {}).values())):
                bad.append(f'{p}: {c} characters, {n} allowed\n' + '\n'.join(f'   line {ln}: {t!r}' for ln, t in hits))
        self.assertEqual(bad, [], 'put the sentence into a table with the keys en and zh-TW and read it with language.words '
                                  '(text for people: interface language; text for a model or a repository: work language)\n' + '\n'.join(bad))

    def test_list_names_only_files_that_exist_and_known_kinds(self):
        for p, kinds in allowed().items():
            self.assertIn(p, self.files)
            self.assertTrue(kinds and set(kinds) <= set(KINDS) and all(isinstance(n, int) and n > 0 for n in kinds.values()), p)

    def test_the_scan_sees_strings_and_skips_tables_comments_and_docstrings(self):
        src = '"""說明"""\nT = {"en": "a", "zh-TW": {"k": f"{1}中文"}}\nx = f"還有{T}"   # 註解\ndef f():\n    """說明"""\n    return "卡片"\n'
        self.assertEqual(outside(src), [(3, '還有'), (6, '卡片')])
        self.assertEqual(found({'hub-web/i18n/a/strings.en.json': '{"k": "全部", "l": ["x"]}'.encode()}), {'hub-web/i18n/a/strings.en.json': [(1, 'k: 全部')]})
        self.assertEqual(found({'hub-web/i18n/a/strings.en.json': '{\n"a": "x",\n"k": "ﾃｽﾄ"}'.encode()}), {'hub-web/i18n/a/strings.en.json': [(3, 'k: ﾃｽﾄ')]})
        self.assertEqual(outside('F = {"en": {"ja": "日本語"}, "ja": {"en": "英語"}}'), [(1, '日本語')])
        self.assertEqual(count(outside('x = "未完成 請立即處理"')), 8)

    def test_a_text_of_many_lines_is_reported_on_the_line_where_it_stands(self):
        self.assertEqual(outside('x = """a\nb\n第一\nc 第二\n"""\n'), [(3, 'a\nb\n第一'), (4, 'c 第二')])
        self.assertEqual(outside("x = ('一'   # 二\n     'b'\n     '二')\n"), [(1, '一b'), (3, '二')])
        self.assertEqual(outside("x = 'a \\u4e2d'\n"), [(1, 'a 中')])

    def test_shell_scripts_are_scanned_without_their_comments(self):
        src = "#!/bin/sh\n# 說明\necho \"usage # 用法\"  # 說明\ncat <<EOF\n# 檔案\nEOF\necho a#b  # it's 說明\necho '\n# 多行'\n"
        want = [(3, 'echo "usage # 用法"'), (5, '# 檔案'), (9, "# 多行'")]
        self.assertEqual(found({'install.sh': src.encode(), 'bin/tool': src.encode()}), {'install.sh': want, 'bin/tool': want})
        self.assertIn('install.sh', self.files)


def main(argv):
    got, may = found(public_files()), allowed()
    if argv[1:] == ['ratchet']:                     # lowers "to do" first; never raises anything
        for p in list(may):
            over = sum(may[p].values()) - count(got.get(p, ()))
            for kind in reversed(KINDS):
                if over > 0 and kind in may[p]:
                    cut = min(over, may[p][kind])
                    may[p][kind] -= cut
                    over -= cut
            may[p] = {k: n for k, n in may[p].items() if n}
        write({p: k for p, k in may.items() if k})
    else:
        for p, hits in got.items():
            print(f'{p} {may.get(p, {})}\n' + '\n'.join(f'   {ln}: {t!r}' for ln, t in hits))


def write(may):
    note = ('Texts with Chinese or Japanese in public program files that are not in a language table; see tests/test_english_install.py. read = patterns that read old or Chinese '
            'text besides English; by language = the code around it chooses the language; names = names of languages and of the owner\'s agent; to do = an English install still meets it. '
            'Numbers count characters and only go down. One file per line with an empty line between: two branches that lower different files merge.')
    with open(LIST, 'w', encoding='utf-8') as f:
        f.write('{\n"_note": ' + json.dumps(note, ensure_ascii=False) + ',\n\n' + ',\n\n'.join(f'{json.dumps(p)}: {json.dumps(k)}' for p, k in sorted(may.items())) + '\n}\n')


if __name__ == '__main__':
    main(sys.argv)

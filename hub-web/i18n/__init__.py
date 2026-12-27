"""Front-end i18n: per-page strings.<lang>.json with English fallback, do-not-translate and glossary checks, and converted-page lint."""
import html as _html, json, os, re, sys, urllib.parse

DEFAULT_LANG, LANGUAGES = 'en', ('en', 'zh-TW', 'zh-CN', 'ja')
LANGUAGE_NAMES, BETA = dict(zip(LANGUAGES, ('English', '繁體中文', '简体中文', '日本語'))), ('zh-CN', 'ja')   # Beta: no native speaker has reviewed it yet
HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR, REPO_DIR = os.path.dirname(HERE), os.path.dirname(os.path.dirname(HERE))
STR_START, STR_END = '// ════════ strings', '// ════════ /strings ════════'
for _p in (WEB_DIR, os.path.join(REPO_DIR, 'orchestration')):
    if _p not in sys.path:
        sys.path.append(_p)
import paths as _paths  # noqa: E402

_LANG_RE = re.compile(r'^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z')
_PLACEHOLDER_RE, _CJK_RE = re.compile(r'\{\w+\}'), re.compile(r'[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]')
_ATTR_RE = re.compile(r'\b(aria-label|placeholder|title|alt)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.I)
_blank = lambda m: re.sub(r'[^\n]', ' ', m.group(0))
_CSS_SKIP = re.compile(r'cubic-bezier|prefers-reduced-motion|minmax\(|\bscale\(|\brotate\(|\btranslate\(|^transform ')
_CLASS_OK = frozenset('fixed nostop flt run warm held err pop mom sel exact good q colhead btn ghost m role none wait'.split())

def _classish(s):
    toks = [t for t in s.split(' ') if t]   # card chrome only; ' cards parked' is not in the set, so it stays flagged
    return bool(toks) and re.fullmatch(r'(?: ?[a-z][a-z0-9_-]*)+ ?', s) and all(t in _CLASS_OK or '-' in t for t in toks)

def _read_json(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)

def normalize_lang(tag):
    if not isinstance(tag, str) or not _LANG_RE.match(tag.strip()):
        return None
    parts = tag.strip().split('-')
    return '-'.join([parts[0].lower(), *[p.upper() if len(p) == 2 and p.isalpha() else p.title() if len(p) == 4 and p.isalpha() else p.lower() for p in parts[1:]]])

def lang_from_query(request_path=''):
    if not isinstance(request_path, str) or not request_path:
        return None
    q = request_path.partition('?')[2] if '?' in request_path else (request_path if '=' in request_path else '')
    return normalize_lang(urllib.parse.parse_qs(q).get('lang', [''])[0]) if q else None

def interface_language(default=DEFAULT_LANG):
    for p in (*(os.path.join(_paths.get('PRIVATE'), 'settings', n) for n in ('language.json', 'languages.json', 'settings.json', 'projects.json')),
              os.path.join(_paths.get('STATE'), 'settings.json')):
        try:
            d = _read_json(p)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and (got := normalize_lang(d.get('interface_language') or d.get('owner_language'))):
            return got
    return default

def resolve_language(request_path='', setting=None):
    return lang_from_query(request_path) or normalize_lang(setting) or interface_language()

def en_path(page_dir):
    p = os.path.join(page_dir, 'strings.en.json')
    return p if os.path.isfile(p) else os.path.join(page_dir, 'strings.json')

def lang_path(page_dir, lang):
    lang = normalize_lang(lang) or DEFAULT_LANG
    return en_path(page_dir) if lang == DEFAULT_LANG else os.path.join(page_dir, f'strings.{lang}.json')

def page_dirs(web_dir=None):
    web_dir, out = web_dir or WEB_DIR, {}
    for root in (os.path.join(web_dir, 'pages'), os.path.join(web_dir, 'i18n')):
        for name in sorted(os.listdir(root)) if os.path.isdir(root) else ():
            d = os.path.join(root, name)
            if os.path.isdir(d) and name not in out and (os.path.isfile(os.path.join(d, 'strings.en.json')) or os.path.isfile(os.path.join(d, 'strings.json'))):
                out[name] = d
    return out

def available_languages(page_dir):
    langs = {DEFAULT_LANG} if os.path.isfile(en_path(page_dir)) else set()
    for n in os.listdir(page_dir) if os.path.isdir(page_dir) else ():
        if n.startswith('strings.') and n.endswith('.json') and n != 'strings.json' and (got := normalize_lang(n[8:-5])):
            langs.add(got)
    return sorted(langs)

def load_table(page_dir, lang=DEFAULT_LANG):
    en, lang = _read_json(en_path(page_dir)), normalize_lang(lang) or DEFAULT_LANG
    if lang == DEFAULT_LANG:
        return dict(en), []
    p = lang_path(page_dir, lang)
    if not os.path.isfile(p):
        return dict(en), list(en.keys())
    tr = _read_json(p)
    return {k: tr[k] if k in tr else en[k] for k in en}, [k for k in en if k not in tr]

def load_strings(page_dir, lang=DEFAULT_LANG):
    return load_table(page_dir, lang)[0]

def check_missing_keys(web_dir=None, langs=None):
    out = {}
    for pid, pdir in page_dirs(web_dir).items():
        targets = [normalize_lang(l) for l in langs] if langs is not None else [l for l in available_languages(pdir) if l != DEFAULT_LANG]
        for lang in (l for l in targets if l and l != DEFAULT_LANG):
            if missing := load_table(pdir, lang)[1]:
                out[(pid, lang)] = missing
    return out

def format_js_object(d, quote_key=None, line_limit=250):
    if not d:
        return '{}'
    quote_key, lines, cur = quote_key or (lambda k: "'" + k + "'"), [], ''
    for k, v in d.items():
        item = quote_key(k) + ': ' + json.dumps(v, ensure_ascii=False).replace('</', r'<\/')
        if cur and len(cur) + len(item) > line_limit:
            lines.append(cur + ','); cur = ''      # noqa: E702
        cur = (cur + ', ' if cur else '') + item
    return '{\n  ' + '\n  '.join(lines + [cur]) + '\n}'

PRIV_STR_RE = re.compile(r'/\*private:strings\*/Object\.assign\(T, (\{.*?\})\);/\*/private:strings\*/', re.S)

def apply_page_strings(html, page_dir, lang=DEFAULT_LANG, line_limit=250):
    strings = load_strings(page_dir, lang)
    if private := PRIV_STR_RE.search(html):
        block = format_js_object({k: strings.pop(k) for k in json.loads(private[1])}, quote_key=json.dumps)
        html = html[:private.start(1)] + block + html[private.end(1):]
    table = 'const T = ' + format_js_object(strings, line_limit=line_limit) + ';'
    if STR_START in html and STR_END in html:
        a, b = html.index(STR_START), html.index(STR_END) + len(STR_END)
        return html[:a] + f'{STR_START}: built from strings.{DEFAULT_LANG}.json ════════\n{table}\n{STR_END}' + html[b:]
    if '/*STRINGS*/' in html:
        return html.replace('/*STRINGS*/', table, 1)
    return re.sub(r'(?m)^const T\s*=\s*\{.*?\n\};', lambda _: table, html, count=1, flags=re.S)

def serve_page(filename, body, request_path='', lang=None, web_dir=None):
    explicit, resolved = bool(lang_from_query(request_path) or normalize_lang(lang)), normalize_lang(lang) or resolve_language(request_path)
    return tag_page(*render_page(filename, body, resolved, web_dir or WEB_DIR), resolved, explicit)

def render_page(filename, body, resolved, web_dir):
    """Return untagged bytes and translation availability. None builds the fallback for unknown languages."""
    pdirs = page_dirs(web_dir)
    pid = filename[:-5] if filename.endswith('.html') else filename
    pid = pid[:-4] if pid.endswith('.src') else pid
    text = body.decode('utf-8')
    if resolved == DEFAULT_LANG and web_dir == WEB_DIR and '/*STRINGS*/' not in text:
        return body, False
    has_mod, changed = '// ════════ page modules' in text and os.path.isdir(os.path.join(web_dir, 'pages')), False
    if has_mod:
        from pages import build as pages_build
        text, changed = pages_build.built(text, lang=resolved, pages_dir=os.path.join(web_dir, 'pages')), True
    if pid in pdirs:
        text, changed = apply_page_strings(text, pdirs[pid], resolved), True
    has_tr = resolved is not None and any(os.path.isfile(lang_path(d, resolved)) for k, d in pdirs.items() if k == pid or has_mod)
    return text.encode('utf-8') if changed else body, has_tr

def tag_page(body, has_tr, resolved, explicit):
    if resolved != DEFAULT_LANG and (explicit or has_tr):
        return re.sub(rb'<html\s+lang="[^"]*"', f'<html lang="{resolved}"'.encode(), body, count=1)
    return body

def _term_re(term, cs=False):
    return re.compile(r'(?<![A-Za-z0-9_])' + re.escape(term) + r'(?![A-Za-z0-9_])', 0 if cs else re.I)

def _iter_leaves(en_v, tr_v, loc):
    if isinstance(en_v, str) and isinstance(tr_v, str):
        yield loc, en_v, tr_v, None
    elif isinstance(en_v, list) and isinstance(tr_v, list) and len(en_v) == len(tr_v):
        for i, (a, b) in enumerate(zip(en_v, tr_v)):
            yield from _iter_leaves(a, b, f'{loc}[{i}]')
    else:
        yield loc, None, None, f'{loc}: shape mismatch'

def load_do_not_translate(i18n_dir=HERE):
    return _read_json(os.path.join(i18n_dir, 'do-not-translate.json'))

def check_do_not_translate(en_strings, lang_strings, spec=None):
    spec = spec or load_do_not_translate()
    terms, prefixes = spec.get('terms', ()), tuple(spec.get('key_prefixes', ()))
    exact, errs = set(terms) | set(spec.get('nav_labels', ())), []
    for k, en_v in en_strings.items():
        if k.startswith('_') or k not in lang_strings:
            continue
        tr_v = lang_strings[k]
        if k.startswith(prefixes):
            if tr_v != en_v:
                errs.append(f'{k}: do-not-translate key changed ({en_v!r} -> {tr_v!r})')
            continue
        for loc, e_s, t_s, err in _iter_leaves(en_v, tr_v, k):
            if err:
                errs.append(err); continue     # noqa: E702
            if e_s in exact and t_s != e_s:
                errs.append(f'{loc}: must stay {e_s!r}, got {t_s!r}'); continue     # noqa: E702
            clean = _PLACEHOLDER_RE.sub(' ', e_s)
            errs += [f'{loc}: missing do-not-translate term {t!r} in {t_s!r}' for t in terms
                     if _term_re(t, cs=True).search(clean) and not _term_re(t, cs=True).search(t_s)]
    return errs

def load_glossary(lang, i18n_dir=HERE):
    return _read_json(os.path.join(i18n_dir, f'glossary.{normalize_lang(lang) or lang}.json'))

def check_glossary(en_strings, lang_strings, glossary, dnt_spec=None):
    dnt = dnt_spec or load_do_not_translate()
    exact_dnt, prefixes, errs = set(dnt.get('terms', ())) | set(dnt.get('nav_labels', ())), ('_', *dnt.get('key_prefixes', ())), []
    for k, en_v in en_strings.items():
        if k.startswith(prefixes) or k not in lang_strings:
            continue
        for loc, e_s, t_s, err in _iter_leaves(en_v, lang_strings[k], k):
            if err or e_s in exact_dnt:
                continue
            clean = _PLACEHOLDER_RE.sub(' ', e_s)
            for term, rule in glossary.items():
                if term.startswith('_') or not _term_re(term, cs=False).search(clean):
                    continue
                keep = rule == 'keep-English' or (isinstance(rule, str) and rule.lower() == term.lower()) or (isinstance(rule, dict) and rule.get('keep_english'))
                if keep:
                    if not _term_re(term, cs=False).search(t_s):
                        errs.append(f'{loc}: glossary term {term!r} must stay English in {t_s!r}')
                else:
                    req = [rule] if isinstance(rule, str) else list(rule.get('translations') or [rule['translation']]) if isinstance(rule, dict) else list(rule)
                    if not any(r in t_s for r in req):
                        errs.append(f'{loc}: glossary term {term!r} requires {req!r} in {t_s!r}')
    return errs

def check_all_tables(web_dir=None, i18n_dir=None):
    web_dir, i18n_dir = web_dir or WEB_DIR, i18n_dir or HERE
    dnt, dnt_errs, gl_errs = load_do_not_translate(i18n_dir), [], []
    for pid, pdir in page_dirs(web_dir).items():
        en = _read_json(en_path(pdir))
        for lang in available_languages(pdir):
            tr = en if lang == DEFAULT_LANG else _read_json(lang_path(pdir, lang))
            if lang != DEFAULT_LANG:
                dnt_errs += [f'{pid} ({lang}) {e}' for e in check_do_not_translate(en, tr, dnt)]
            gp = os.path.join(i18n_dir, f'glossary.{lang}.json')
            gl_errs += ([f'{pid} ({lang}): missing glossary.{lang}.json'] if not os.path.isfile(gp)
                        else [f'{pid} ({lang}) {e}' for e in check_glossary(en, tr, _read_json(gp), dnt)])
    return dnt_errs, gl_errs

def _scan_js_strings(code):
    i, n, line, prev = 0, len(code), 1, ''
    while i < n:
        c = code[i]
        if c == '\n':
            line += 1; prev += c; i += 1     # noqa: E702
        elif c == '/' and i + 1 < n and code[i + 1] == '/':
            j = code.find('\n', i); i = n if j < 0 else j     # noqa: E702
        elif c == '/' and i + 1 < n and code[i + 1] == '*':
            j = code.find('*/', i + 2); end = n if j < 0 else j + 2; line += code[i:end].count('\n'); i = end     # noqa: E702
        elif c == '/' and (not prev.strip() or prev.rstrip()[-1] in '=(,:[!&|?{};\n' or re.search(r'\b(?:return|typeof|void|delete|throw|case|in|of)\s*\Z', prev)):
            j, in_cls = i + 1, False
            while j < n and code[j] != '\n':
                if code[j] == '\\' and j + 1 < n:
                    j += 2; continue     # noqa: E702
                in_cls = True if code[j] == '[' else False if code[j] == ']' else in_cls
                if code[j] == '/' and not in_cls:
                    j += 1; break     # noqa: E702
                j += 1
            prev += '/r/'; i = j     # noqa: E702
        elif c in ("'", '"', '`'):
            q, j, s_line, buf = c, i + 1, line, []
            while j < n:
                ch = code[j]
                if ch == '\\' and j + 1 < n:
                    line += code[j + 1] == '\n'; buf.append(code[j + 1]); j += 2; continue     # noqa: E702
                line += ch == '\n'
                if q == '`' and ch == '$' and j + 1 < n and code[j + 1] == '{':
                    yield s_line, prev[-120:], ''.join(buf)
                    buf, depth, j = [], 1, j + 2
                    start = j
                    while j < n and depth:
                        line += code[j] == '\n'; depth += (code[j] == '{') - (code[j] == '}'); j += 1     # noqa: E702
                    yield from _scan_js_strings(code[start:j - 1]); s_line = line; continue     # noqa: E702
                if ch == q:
                    j += 1; break     # noqa: E702
                buf.append(ch); j += 1     # noqa: E702
            val = ''.join(buf)
            yield s_line, prev[-120:], val
            prev += '"class="' if 'class=' in val else '""'; i = j     # noqa: E702
        else:
            prev += c; i += 1     # noqa: E702

_CODE_CTX_RE = re.compile(r'(?:\bmatchMedia|\bsvc|\.\s*(?:includes|startsWith|endsWith|indexOf)|\.classList\.\s*(?:add|remove|toggle))\(\s*\Z|\.className\s*=\s*(?:[^;]*\?\s*)?\Z|\.(?:name|section|browser)\s*===\s*\Z|\.test\(ua\)\s*\?\s*\Z|\bua\.includes\(""\)\s*\?\s*(?:""\s*:\s*)?\Z|\[os, kind\] = \[\Z')
_GLSL_RE = re.compile(r'\A\s*(?:precision\s+(?:low|medium|high)p\s+float\s*;|attribute\s+vec[234]\s)')
_SVG_PATH_RE = re.compile(r'[\d\s.,-]*(?:[MLHVCSQTAZmlhvcsqtaz](?![A-Za-z])[\d\s.,-]*)+')

def _lint_js(code, base=1):
    for pat in (r'// ════════ page modules.*?// ════════ /page modules ════════',
                r'// ════════ strings.*?// ════════ /strings ════════', r'(?m)^const T\s*=\s*\{.*?\n\};', PRIV_STR_RE.pattern):
        code = re.sub(pat, _blank, code, flags=re.S)
    out = []
    for ln, prev, s in _scan_js_strings(code):
        line_no, pt = base + ln - 1, prev.rstrip()
        if (not any(c.isalpha() for c in s) or re.search(r'(?:\bT\[|\bt\(|\bw\(|\btr\()\s*\Z', pt)
                or re.search(r'(?:\.\s*(?:querySelector(?:All)?|closest|matches)|\bpart|\$)\(\s*\Z', pt)
                or _CODE_CTX_RE.search(pt) or _GLSL_RE.match(s) or _SVG_PATH_RE.fullmatch(s)):
            continue
        if _CSS_SKIP.search(s) or _classish(s) or re.fullmatch(r'"\] \.[a-z0-9_-]+', s) or ('px' in s and not re.search(r'[A-Za-z]{3,}', s)):
            continue
        if _CJK_RE.search(s):
            out.append(f'{line_no}: {s!r}'); continue     # noqa: E702
        if '<' in s or '>' in s:
            for m in _ATTR_RE.finditer(s):
                v = _html.unescape(m.group(2) if m.group(2) is not None else m.group(3))
                if any(c.isalpha() for c in v):
                    out.append(f'{line_no}: {m.group(1)}={v!r}')
            rem = re.sub(r'<[^>]*>', ' ', s)
            rem = re.sub(r'\A[^<]*>', ' ', rem) if '>' in rem and ('=' in rem.split('>', 1)[0] or rem.lstrip().startswith(('"', "'"))) else rem
            rem = _html.unescape(re.sub(r'<[^>]*\Z', ' ', rem)).strip()
            if any(c.isalpha() for c in rem):
                out.append(f'{line_no}: {rem!r}')
            continue
        if re.search(r'(?:\.(?:textContent|innerText|title|placeholder)\s*=\s*|\b(?:toast|alert|confirm|Error)\(\s*|'
                     r'\bsetAttribute\(\s*[\'"](?:aria-label|placeholder|title|alt)[\'"]\s*,\s*|\bel\(\s*[^,]+,\s*[^,]+,\s*)\Z', pt):
            out.append(f'{line_no}: {s!r}'); continue     # noqa: E702
        # A comparison or an all-caps id list (const STG = ['Proposed', …]) is a code, not a label.
        # A single capitalised word is a label the space check misses: Confirm, Pause, First.
        if re.search(r'(?:===|!==|==|!=)\s*\Z', pt) or re.search(r'\bconst\s+[A-Z][A-Z0-9_]*\s*=\s*\[[^\]]*\Z', pt):
            continue
        if re.fullmatch(r'[A-Z][a-z]+(?:[.!?…]+)?', s):
            out.append(f'{line_no}: {s!r}'); continue     # noqa: E702
        if ' ' in s and s not in (' disabled', ' open', ' hidden', ' checked', ' selected', ' readonly', ' required'):
            if re.fullmatch(r' [a-z][a-z0-9_-]*', s) and ('class="' in prev or "class='" in prev):
                continue
            if '="' in s or "='" in s or 'style=' in s or re.fullmatch(r'[Mm][\d\s.,LHVMZCSQTAZlhvmzcsqtaz-]+|\d+(?:\s+\d+){1,3}', s.strip()):
                continue
            out.append(f'{line_no}: {s!r}')
    return out

def _blank_kept_labels(markup):
    """Brand and top-nav labels stay written in the page (do-not-translate). Blank only an exact kept label."""
    spec = load_do_not_translate()
    kept = set(spec.get('terms') or ()) | set(spec.get('nav_labels') or ())
    def repl(m):
        if _html.unescape(m.group(2)).strip() not in kept:
            return m.group(0)
        return m.group(1) + re.sub(r'[^\n]', ' ', m.group(2))
    return re.sub(r'(<[^>]*\bdata-t="(?:nav|brand)\.[^"]*"[^>]*>)([^<]*)', repl, markup)

def lint_source(text, filename=''):
    if not (filename.endswith('.html') or (not filename.endswith('.js') and text.lstrip().startswith('<'))):
        return _lint_js(text, 1)
    clean, out = re.sub(r'<!--.*?-->', _blank, text, flags=re.S), []
    for m in re.finditer(r'<script\b[^>]*>(.*?)</script>', clean, flags=re.S | re.I):
        out += _lint_js(m.group(1), clean[:m.start(1)].count('\n') + 1)
    markup = _blank_kept_labels(re.sub(r'<!doctype[^>]*>', _blank, re.sub(r'<(?:script|style)\b[^>]*>.*?</(?:script|style)>', _blank, clean, flags=re.S | re.I), flags=re.I))
    for m in _ATTR_RE.finditer(markup):
        v = _html.unescape(m.group(2) if m.group(2) is not None else m.group(3))
        if any(c.isalpha() for c in v):
            out.append(f'{markup[:m.start()].count(chr(10)) + 1}: {m.group(1)}={v!r}')
    for idx, line in enumerate(re.sub(r'<[^>]+>', _blank, markup).split('\n'), 1):
        val = _html.unescape(line).strip()
        if any(c.isalpha() for c in val):
            out.append(f'{idx}: {val!r}')
    return sorted(out, key=lambda x: int(x.split(':', 1)[0]))

def converted_pages(i18n_dir=HERE):
    return list((_read_json(os.path.join(i18n_dir, 'converted.json')) or {}).get('pages') or ())

def lint_converted(repo_dir=REPO_DIR, i18n_dir=HERE):
    bad = {}
    for rel in converted_pages(i18n_dir):
        full = os.path.join(repo_dir, rel)
        if not os.path.isfile(full):
            bad[rel] = ['1: file not found']; continue     # noqa: E702
        with open(full, encoding='utf-8') as f:
            if hits := lint_source(f.read(), rel):
                bad[rel] = hits
    return bad

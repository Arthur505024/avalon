"""The brief of a card: five fields for people, in the interface language. check() lists problems, normalize() gives a clean dict or None."""
import re

FIELDS = ('what', 'why', 'steps', 'see', 'scope')
TEXT = {'what': 200, 'why': 200, 'scope': 100}
LISTS = {'steps': (3, 5), 'see': (1, 3)}
# Words that look like code do not belong in plain text: file names, paths (a/b with letters, not the date 12/05), snake_case, name(), exit codes
CODEY = re.compile(r'[\w-]+\.(?:py|js|html|json|md|sh|css)(?![A-Za-z0-9])|(?=[\w.~/-]*[A-Za-z_~])[\w.~-]*/[\w.~/-]*|[A-Za-z0-9]+_[A-Za-z0-9]+'
                   r'|[A-Za-z_][A-Za-z0-9_]*\(\)|exit\s*\d', re.I | re.A)
CJK = re.compile(r'[㐀-鿿豈-﫿]')


def _line_ok(s, cap):
    return isinstance(s, str) and bool(s.strip()) and len(s) <= cap


def check(brief, lang=None):
    if not isinstance(brief, dict):
        return ['brief must be an object']
    lang = _interface_lang(lang)
    brief = localize_goal_brief(brief, lang)
    problems = [f'{k} is missing' for k in FIELDS if k not in brief]
    for k, cap in TEXT.items():
        if k in brief and not _line_ok(brief[k], cap):
            problems.append(f'{k} must be non-empty text of at most {cap} characters')
    for k, (lo, hi) in LISTS.items():
        v = brief.get(k)
        if k in brief and not (isinstance(v, list) and lo <= len(v) <= hi and all(_line_ok(s, 80) for s in v)):
            problems.append(f'{k} must be a list of {lo}-{hi} non-empty lines of at most 80 characters')
    for k in ('what', 'why', 'see'):
        v = brief.get(k)
        text = ' '.join(s for s in v if isinstance(s, str)) if isinstance(v, list) else v if isinstance(v, str) else ''
        m = CODEY.search(text)
        if m:
            problems.append(f'{k} contains code or a file name: {m.group(0)}')
    problem = _language_problem(brief, lang)
    if problem:
        problems.append(problem)
    return problems


def _interface_lang(lang):
    import os
    import projects
    if lang is not None:
        return projects.normalize_lang(lang) or projects.HOST_INTERFACE
    # Tests give no language, and the briefs here are zh-TW. Without this flag the setting counts, by default English
    if os.environ.get('AVALON_TESTS_RUNNING'):
        return projects.HOST_INTERFACE
    return projects.interface_language()


def _counts(text):
    return (len(re.findall(r'[A-Za-z]', text)), len(CJK.findall(text)), len(re.findall(r'[ぁ-んァ-ン]', text)))


def _language_problem(brief, lang):
    """what, steps, see and scope must be in the interface language: Chinese needs Han characters, Japanese kana; English titles may be quoted.
    English needs clearly more Latin letters than others: one "AI" is not enough. why quotes the author and may be in the work language."""
    if not isinstance(brief, dict):
        return None
    label = {'en': 'English', 'ja': 'Japanese', 'zh-CN': 'Simplified Chinese'}.get(lang, 'Traditional Chinese')
    rows = [(k, brief.get(k)) for k in ('what', 'scope')]
    rows += [(k, s) for k in ('steps', 'see') for s in (brief.get(k) if isinstance(brief.get(k), list) else [])]
    if lang == 'en':
        rows.append(('why', brief.get('why')))
    for name, text in rows:
        if not isinstance(text, str) or not text.strip():
            continue
        latin, cjk, kana = _counts(text)
        if lang == 'en':
            ok = latin >= 4 and latin > cjk + kana
        elif lang == 'ja':
            ok = kana >= 1
        else:
            ok = cjk >= 1
        if not ok:
            return f'{name} must be written in {label}'
    return None


# Fixed zh-TW sentences that goals_plan puts into a brief. For another interface language they are rewritten, or our own text would stop the card
_SCAFFOLD_STEPS = ['照卡片合約做', '跑合約的驗收', '完成後回報結果']
_SCAFFOLD_SCOPE = '只改合約允許的範圍'
_SCAFFOLD_WHAT = re.compile(r'^目標「(.+)」的下一步:(.+)$')
_GOAL = {
    'en': {'what': 'Next step for "{name}": {title}', 'why': 'Move the goal forward.',
           'steps': ['Do what the card asks.', 'Run the checks the card names.', 'Report what changed.'],
           'see': 'Milestone progress on the "{name}" page', 'scope': 'Only what the card allows.',
           'other': {'what': 'Next step for this goal: what the title of the card says.', 'see': 'Milestone progress on the page of the goal'}},
    'ja': {'what': '「{name}」の次の一歩は{title}です。', 'why': '目標を前に進めます。',
           'steps': ['カードの契約どおりに進めます。', '契約どおりに確認を実行します。', '終わったら結果を返します。'],
           'see': '「{name}」のページで進み具合を見ます。', 'scope': '契約が許す範囲だけを変えます。'},
    'zh-CN': {'what': '目标「{name}」的下一步：{title}', 'why': '推进目标。',
              'steps': ['照卡片合约做', '跑合约的验收', '完成后回报结果'],
              'see': '目标「{name}」页面的里程碑进度', 'scope': '只改合约允许的范围'},
}


def _fits(text, lang):
    latin, cjk, kana = _counts(text)
    if lang == 'en':
        return latin >= 4 and latin > cjk + kana
    if lang == 'ja':
        return kana >= 1
    return cjk >= 1


def _scaffold_parts(brief):
    if not isinstance(brief, dict) or brief.get('steps') != _SCAFFOLD_STEPS or brief.get('scope') != _SCAFFOLD_SCOPE:
        return None
    m = _SCAFFOLD_WHAT.fullmatch(brief.get('what') or '')
    if not m:
        return None
    name, title = m.group(1), m.group(2)
    if brief.get('see') != [f'目標「{name}」頁面的里程碑進度'[:80]]:
        return None
    return name, title, brief.get('why')


def system_brief(name, title, why, lang=None):
    """A brief made by goal planning. Under the test flag, and for zh-TW, it stays word for word; otherwise it is rewritten, then checked."""
    lang = _interface_lang(lang)
    tw = lang == 'zh-TW'
    name = (name or '').strip() or ('這個目標' if tw else 'this goal')
    title = (title or '').strip() or ('見卡片說明' if tw else 'the card')
    why = ((why or '').strip() or '推進目標')[:TEXT['why']]
    raw = {'what': f'目標「{name}」的下一步:{title}'[:TEXT['what']], 'why': why,
           'steps': list(_SCAFFOLD_STEPS), 'see': [f'目標「{name}」頁面的里程碑進度'[:80]], 'scope': _SCAFFOLD_SCOPE}
    return raw if tw else localize_goal_brief(raw, lang)


def localize_goal_brief(brief, lang=None):
    """The fixed zh-TW sentences of goal planning -> interface language. Any other brief, such as one written by a person, comes back unchanged."""
    parts = _scaffold_parts(brief)
    if not parts:
        return brief
    lang = _interface_lang(lang)
    if lang in (None, 'zh-TW'):
        return brief
    name, title, why = parts
    pack = _GOAL[lang]
    kept = why.strip() if isinstance(why, str) and _fits(why.strip(), lang) else pack['why']
    say = {k: pack[k].format(name=name, title=title)[:cap] for k, cap in (('what', TEXT['what']), ('see', 80))}
    say = {k: v if _fits(v, lang) else pack.get('other', pack)[k] for k, v in say.items()}    # goal in another language: a sentence without quotes
    return {'what': say['what'], 'why': kept[:TEXT['why']], 'steps': list(pack['steps']), 'see': [say['see']], 'scope': pack['scope'][:TEXT['scope']]}


def normalize(raw):
    if not isinstance(raw, dict):
        return None
    strip = lambda v: v.strip() if isinstance(v, str) else v
    clean = {k: [strip(s) for s in raw[k]] if isinstance(raw[k], list) else strip(raw[k]) for k in FIELDS if k in raw}
    lang = _interface_lang(None)
    clean = localize_goal_brief(clean, lang)
    return None if check(clean, lang) else clean


def ok_for_gate(task):
    b = task.get('brief')
    return isinstance(b, dict) and isinstance(b.get('what'), str) and bool(b['what'].strip()) and bool(b.get('see'))


def parse_result(text):
    """Last block RESULT_BEGIN ... RESULT_END of the builder -> {'done': [2 or 3 lines], 'check': '...'}. None without a block or a done line."""
    lines, block = (text or '').splitlines(), None
    for i, l in enumerate(lines):
        if l.strip() == 'RESULT_BEGIN':
            end = next((j for j in range(i + 1, len(lines)) if lines[j].strip() == 'RESULT_END'), None)
            if end is not None:
                block = lines[i + 1:end]
    if block is None:
        return None
    done, check = [], ''
    for l in (x.strip() for x in block):
        if l.startswith('done:') and len(done) < 3 and l[5:].strip():
            done.append(l[5:].strip()[:120])
        elif l.startswith('check:') and not check:
            check = l[6:].strip()[:120]
    return {'done': done, 'check': check} if done else None


def parse_review_plain(text):
    """The plain reason in a rejecting review: the text after its marker, from the last such line, at most 150 characters; else None."""
    found = None
    for l in (text or '').splitlines():
        l = l.strip()
        for p in ('白話原因:', '白話原因：'):
            if l.startswith(p) and l[len(p):].strip():
                found = l[len(p):].strip()[:150]
    return found

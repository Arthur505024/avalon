"""Reads the reply of a review (pure functions): the marks BLOCKER and FOLLOWUP, and a verdict with three values.
The old form (BLOCKER: and VERDICT: ACCEPT|REJECT) gives the same result as before."""
import fnmatch, re

VERDICT_RE = re.compile(r'VERDICT:\s*(ACCEPT_WITH_FOLLOWUPS|ACCEPT|REJECT)\b')
ACCEPTS = ('ACCEPT', 'ACCEPT_WITH_FOLLOWUPS')
COULD_BE_FOLLOWUP = '(could be a follow-up)'
PLACEHOLDER = 'BLOCKER: review rejected without a BLOCKER line'
_PATH_RE = re.compile(r'(?<![\w./-])((?:[\w.-]+/)*[\w.-]+(?:\.[A-Za-z][A-Za-z0-9]{0,7})?)(?::\d+)?(?![\w/-])')


_TOP = {'archive', 'backlog', 'bin', 'design', 'docs', 'host', 'hub-web', 'memory', 'orchestration',
        'plugins', 'policies', 'portfolio', 'reference', 'skills', 'state', 'tests'}


def _files(text):
    out = []
    for m in _PATH_RE.finditer(text):
        p = m.group(1).rstrip('.')   # without the full stop of the sentence, or the path is unknown
        known = re.search(r'\.(py|js|mjs|html|md|json|sh|css|txt|ya?ml|toml)$', p)
        top = p.split('/')[0] in _TOP and '/' in p
        if (known or (top and '.' not in p.rsplit('/', 1)[-1]) or ('/' in p and '.' in p.rsplit('/', 1)[-1])) \
                and not p.startswith('/') and not p.endswith('.') and p not in out:
            out.append(p)
    return out


def _finding(line):
    return {'text': line, 'files': _files(line), 'could_be_followup': COULD_BE_FOLLOWUP in line,
            'kind': 'blocker' if line.startswith('BLOCKER:') else 'followup'}


def deferred_blocker(f):
    """A finding that reached the follow-up list but is a real problem (BLOCKER kinds: wrong behaviour, data loss, security,
    done_when not met) the reviewer allowed to defer. The owner 'merge' path rewrites the prefix to FOLLOWUP: and keeps
    kind='blocker' on the dict (an unmarked BLOCKER merged by the owner has no marker in its text); older state without
    a kind still counts when the BLOCKER prefix or the `(could be a follow-up)` marker is in the text."""
    text = (f.get('text') or '') if isinstance(f, dict) else str(f or '')
    return (isinstance(f, dict) and f.get('kind') == 'blocker') or text.lstrip().startswith('BLOCKER:') or COULD_BE_FOLLOWUP in text


_HEAD, _COLON = r'(?:(?:[-*•]|\d+[.)])\s+)?\*{0,2}', r'\*{0,2}[:：]\*{0,2}\s*'     # a list mark and bold are only layout
_NOT_FIXED = _HEAD + r'(?P<state>[Nn]ot fixed|NOT FIXED|沒修|没修)' + _COLON
_TURNED = re.compile(_NOT_FIXED + r'\*{0,2}(?P<mark>BLOCKER|FOLLOWUP)' + _COLON + r'(?P<text>.*)')     # the second round asks for both, so reviewers write both
_UNMARKED = re.compile(_NOT_FIXED + r'(?P<text>\S.*)')
_LISTED = re.compile(_HEAD + r'BLOCKER' + _COLON + r'(\S.*)')


def finding_lines(text):
    """The findings of a reply in order, each starting with BLOCKER: or FOLLOWUP:. 'Not fixed: BLOCKER: x' reads as 'BLOCKER: Not fixed: x'.
    A REJECT without a BLOCKER must not lose what it names: a BLOCKER in a list or in bold, or an unmarked 'Not fixed: x' counts, else its FOLLOWUPs do."""
    lines, out = [l.strip() for l in (text or '').splitlines()], []
    for l in lines:
        if m := _TURNED.match(l):
            out.append(f'{m["mark"]}: {m["state"]}: {m["text"]}'.rstrip())
        elif l.startswith(('BLOCKER:', 'FOLLOWUP:')):
            out.append(l)
    if (VERDICT_RE.findall(text or '') or [None])[-1] != 'REJECT' or any(l.startswith('BLOCKER:') for l in out):
        return out
    loose = []
    for l in lines:
        if m := _LISTED.match(l):
            loose.append(f'BLOCKER: {m[1]}')
        elif not _TURNED.match(l) and (m := _UNMARKED.match(l)):
            loose.append(f'BLOCKER: {m["state"]}: {m["text"]}')
    return loose + out if loose else ['BLOCKER:' + l[len('FOLLOWUP:'):] for l in out]


def parse(text, rc=0):
    """{verdict, blockers, followups}. verdict = the last VERDICT, or None.
    Strict for a pass: the review ended normally (rc 0), and its last line is exactly the verdict; quoted or unfinished ones do not count."""
    text = text or ''
    found = VERDICT_RE.findall(text)
    verdict = found[-1] if found else None
    lines = [l.strip() for l in text.splitlines()]
    if verdict in ACCEPTS and (rc != 0 or next(l for l in reversed(lines) if l) != f'VERDICT: {verdict}'):
        verdict = None
    found = [_finding(l) for l in finding_lines(text)]
    blockers, followups = ([f for f in found if f['kind'] == k] for k in ('blocker', 'followup'))
    if verdict == 'REJECT' and not blockers:
        blockers = [_finding(PLACEHOLDER)]
    return {'verdict': verdict, 'blockers': blockers, 'followups': followups}


_NS_HEAD = re.compile(r'NEEDS_SCOPE:\s*(.*)')
_STOP = re.compile(r'^[—–:-]+$')          # the explanation starts at a dash or colon; paths after it do not count
_COMMA = ',、，'


def _core(piece):
    return piece.strip('`\'"').rstrip(_COMMA + ':').strip('`\'"')


def _pathish(core):
    return bool(core) and ('/' in core or '.' in core)


def _line_paths(body):
    """Paths of a line up to a dash, a colon or the first word that is no path. Later ones count only before a comma, dash, colon or line end."""
    tokens, paths, i = body.split(), [], 0
    while i < len(tokens):
        tok = tokens[i]
        if paths and _STOP.match(tok):
            i += 1
            break
        bits = [b for b in re.split(r'[,、，]', tok) if b]
        if not bits:
            break
        ended, stop = tok[-1] in _COMMA, False
        for j, bit in enumerate(bits):
            core, last = _core(bit), j == len(bits) - 1
            if (not last) or ended:
                if core and (not paths or _pathish(core)):
                    paths.append(core)
                elif paths and not _pathish(core):
                    stop = True
                    break
                continue
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            delim = bit.rstrip('`\'"').endswith(':') or nxt is None or bool(nxt and _STOP.match(nxt))
            if core and (not paths or (delim and _pathish(core))):
                paths.append(core)
                i += 2 if nxt and _STOP.match(nxt) else 1
            stop = True
            break
        if stop:
            break
        i += 1
    why = re.sub(r'^[—–:\s,、，-]+', '', ' '.join(tokens[i:])).strip()
    return paths, why


def parse_needs_scope(text):
    """'NEEDS_SCOPE: <path> — <why>' (also - or : between them; several paths with commas) -> [{path, why}], each path once.
    Files named in the explanation do not count. ` ' " around a path are removed."""
    out, seen = [], set()
    for l in (text or '').splitlines():
        m = _NS_HEAD.match(l.strip())
        if not m or not m.group(1).strip():
            continue
        paths, why = _line_paths(m.group(1).strip())
        for path in paths:
            if path not in seen:
                seen.add(path)
                out.append({'path': path, 'why': why})
    return out


def _allowed(f, globs):
    return any(fnmatch.fnmatch(f, g) or f.startswith(g.rstrip('/') + '/') for g in globs)


def cited_out_of_scope(findings, allowed):
    """Paths that BLOCKERs cite outside allowed_paths (matched as in the scope check). findings = result of parse(), or its blockers."""
    if isinstance(findings, dict):
        findings = findings.get('blockers') or []
    out = []
    for f in findings or []:
        for p in (f.get('files') if isinstance(f, dict) else _files(str(f))) or []:
            if p not in out and not _allowed(p, allowed or []):
                out.append(p)
    return out


_ASK_RE = re.compile(r'(?i)\b(?:must|needs?|should|has to|have to|also)\b[^.;\u3002\uff1b\u2192]{0,40}?\b(?:chang|edit|updat|fix|modif|add|remov|touch)'
                     r'|\b(?:wrong|broken|lacks?|missing|same bug)\b|NEEDS_SCOPE|\b(?:add|list|register)\s+\S+(?:\s+\S+){0,3}?\s+(?:to|in|into)\b'
                     r'|(?:必須|需要|應該|也要|須|需|要|應|得|同步)(?:修改|改|更新|調整|加入|新增|刪除|補)|(?:修復|修正|修好|修改)所需|也錯|有錯'
                     r'|(?:必須|需要|應該|要|得)(?:把|將)[^。；;→]{0,40}?(?:加入|加進|列入|改|更新|移除|刪除|補)|未列入|沒列入|漏列|缺少')
_QUOTED = re.compile(r"`[^`\n]*`|\"[^\"\n]*\"|“[^”\n]*”|「[^」\n]*」|(?<!\w)'[^'\n]*'(?!\w)")
_CLAUSE_END = re.compile(r'→|。|；|，|;|\||\.\s|\n')


def _clause(text, path):
    """The sentence with this path (or file name), without link targets and quoted text: words in those must not be read as a demand."""
    i = text.find(path)
    if i < 0:
        i = text.find(path.rsplit('/', 1)[-1])
    if i < 0:
        return text
    a = max([m.end() for m in _CLAUSE_END.finditer(text) if m.end() <= i], default=0)
    b = min([m.start() for m in _CLAUSE_END.finditer(text) if m.start() > i], default=len(text))
    return _QUOTED.sub('``', re.sub(r'\]\([^)\n]*\)', ']', text[a:b]))   # quoted text is a citation, not a demand


def change_requests(text, files, allowed):
    """Of the files outside the scope that a BLOCKER cites: those that really have to change.
    No file inside the scope is cited: the fix can only be outside, so all of them.
    Otherwise a file outside is evidence only, unless its sentence says that it must change (must change, is wrong, ...)."""
    out = [p for p in files or [] if not _allowed(p, allowed or [])]
    if len(out) == len(files or []):
        return out
    return [p for p in out if _ASK_RE.search(_clause(text or '', p))]


def _region(path):
    top = path.split('/')[0] if '/' in path else ''
    return 'orchestration' if top == 'hub-web' else top


NO_BUILD = re.compile(r'HANDOFF\.md$|(?:backlog|status|state)/')   # the hub and the scheduler write these; no build changes them


def scope_decision(path, allowed, forbidden):
    """'protected' (locked, or a file no build may change), 'widen' (tests/, docs/, or a top folder in allowed; orchestration and hub-web
    are one area), or 'other_region'."""
    if forbidden(path) or NO_BUILD.match(path):
        return 'protected'
    top = _region(path)
    if top in ('tests', 'docs') or top in {_region(a) for a in allowed or [] if '/' in a}:
        return 'widen'
    return 'other_region'

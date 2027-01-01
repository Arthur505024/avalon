"""Find the places where the core assumes one owner (read only, standard library only). Scans orchestration/ and hub-web/ (the API, avalon/api_v1.py,
is part of it). PATTERNS, _uses (a page that shows a listed text by its key) and the four checks of _actor_hits are the whole definition of "assumes one owner": what matches neither is not listed.
Each hit has a class: live (code), data (constants, settings, string tables), comment (comments, docstrings, documents), copy (the same text of a page
again in another file) or translation. Tests, reviews, specs, the simulator (sim/) and pages made by a build step are left out. Usage:
python3 orchestration/sim/single_owner.py [--root DIR] [--json | --list]      --list: the tables of docs/reports/single-owner-2026-12.md"""
import argparse, ast, bisect, itertools, json, os, re, sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import host_coupling as hc

DIRS = ('orchestration', 'hub-web')
SKIP_DIRS = hc.SKIP_DIRS | {'tests', 'reviews', 'specs', 'sim', 'screenshots', 'fonts'}
BUILT = {'hub-web/index.html': 'hub-web/index.src.html', 'hub-web/talk.html': 'hub-web/talk.src.html'}      # made by hub-web/build.py
MODULES = ('// ════════ page modules', '// ════════ /page modules')                   # part of quest.html, made by hub-web/pages/build.py
FILE_LISTS = {'orchestration/file-owners.json', 'orchestration/engine-files.json'}
YOU = {     # the words for the person who has to act, by language of the text
    'en': r"(?i:\b(needs?|waits? for|waiting for|only|asks?|stopped by|paused by|until|press|tell|told)\s+you\b|\byou (are|have to|need to|decide|approve|confirm)\b"
          r"|\byour (approval|confirmation|answer|decision|yes|ok)\b|\bthe owner\b)",
    'zh-TW': r'[等要由請]你|只有你|你(決定|確認|同意|批准)|主人'}

CODE = 'arthur'      # what old records store in place of 'owner'; in a pattern <name> stands for it, and <Name> for the same with a capital
# (family, name, pattern, role that it means with several people, smallest change that leaves a personal install as it is)
PATTERNS = [
    ('field', 'needs_arthur', r'(?<!def )needs_<name>\b', 'the role that may decide this category (RIGHTS)',
     'read through one function needs(card) → {right, role, because}; the old field stays readable'),
    ('field', 'needs_owner', r'\bneeds_owner\b', 'the role in needs.role', 'keep the boolean for the pages; add needs beside it'),
    ('field', 'owner name', r"(?<!<Name> )['\"]<name>['\"]|(?<!needs)_(to_)?<name>\b|\b<name>_\w+", 'owner, or the person who acted',
     "write 'owner' (a role) or a person id; accept the old value when reading"),
    ('field', 'owner pause', r"(?i)paused by (the owner|<name>|you)|paused on (the )?board|owner[-_]paused|OWNER_PAUSES|owner-(hold|decision)|\bpaused_by\b",
     'the person who paused; member for own cards, admin for all', 'decide by paused_by (a person, not the system), not by the words of the reason'),
    ('field', 'owner wait', r'\bOWNER_WAITS\b|\bawaits_owner\b|\bowner_(step|since|question|decision|items|wait)\b|\b_owner_(wait|decision)\b',
     'the role that the step asks', 'OWNER_WAITS gets a right per step; the names of the run file stay'),
    ('ui', 'text to the owner', '|'.join(YOU.values()), 'the person who looks: "you" only if that person holds the right, else the role by name',
     'the API sends mine: true/false and the role; with one person mine is always true, so the text stays'),
    ('ui', 'answer text', r'(?i)\b(confirm(s|ed|ation)?|approv(e|es|ed|al)|reject(s|ed)?)\b(?! (remove|roll|close|discard))',
     'who holds the right of the answer: card.answer for a card and its deploy (member for own cards, admin for all), rules.approve for a rule (admin)',
     'the same text and buttons when mine is true; else "waits for <role>" and no button; with one person mine is always true'),
    ('ui', 'red and yours', r"\bowner_issue\(|\b(isYours|ownerAsked|ownerHTML)\b|needs-you|\blevel['\"]?\]? ?={2,3} ?['\"]bad['\"]|['\"]level['\"]: ['\"]bad['\"]", 'the people who can act on it',
     'red only for a person who holds the right of the issue, a plain note for the others'),
    ('lane', 'sorted as yours', r"\bwaiting_for\b|(?<![.\w])needs_you(_count)?\b|\b_waits_owner\b|\b(owes|waitLine|otherWaits|holdOf|decisionCards)\b|\bWF\(|\bD\.decisions\b"
     r"|['\"]kind['\"]: ['\"](confirm|owner|paused|parked)['\"]|\bwait(ing)?\[['\"](kind|step)|\bw\.kind === ['\"](confirm|owner|paused|parked)"
     r"|\bp\.needs\b|['\"]needs['\"]: ['\"](approve|promote)|\bdecisions\.(build|candidates|triage)\b|\bowner_decisions\b|\bowner_questions\.(waiting|questions)\b"
     r"|\b_plans\(|\b(plan_kind|goals_plan)\.waiting\b|^def waiting\(|\b(plan|g)\.waiting\b", 'the people who hold the right that the wait asks for',
     'the wait also carries its right; the API adds mine = can(who, right) and the page sorts by it; with one person mine is always true'),
    ('approval', 'approval mode', r"\bapproval_mode\b|['\"]approval['\"]|\bautonomy\b|\bconfirm_before_deploy\b"
     r"|\bnow_mode\b|[!=]= agreed\b|\bmode (==|!=|in) (\('guarded|STRICT_MODES|'(auto|guarded|manual|model)')|\bmode\b[^=\n]*= [^\n]*'manual'", 'who may approve: admin (rules), member (own cards)',
     'the mode stays one setting; the approver comes from can()'),
    ('approval', 'owner check', r'\bowner is not True|\bowner=(True|False)|\bOWNER_ONLY\b|\b_?owner_only\b|\b_owner\(|[\'"]owner[\'"]\),', 'the right behind the action',
     'replace the boolean by can(who, right) in the same place'),
    ('approval', 'owner answer', r"\bOWNER_CHOICES\b|\banswer_(owner|confirm|visual)\b|\bowner_default_h\b|\bowner_actions\b|\bcan_confirm\b|\bowner_crew\b|\bcrew_by\b",
     'reviewer of the card: member for own cards, admin for all', 'pass the signed-in person on; the answer file gets who'),
    ('approval', 'model verdict', r"\b_review_poll\(|\bverdict (==|in) \(?['\"]APPROVE|\bverdict == ['\"]REJECT['\"]:|\bverdict != ['\"]approve|\bap\[['\"]verdict['\"]\] ==",
     'no person: a model has no role; what it leaves open goes to who holds the right', 'keep each result as it is today (they differ, see the report); by = the model'),
    ('approval', 'stored answer', r"\b(decision_path|confirm_file|_owner_answer)\(|\bowner_file\(|\b_owners\(st\)|\bFIRST_ANSWER\b", 'the person who answered, with the right of the question',
     'the file gets who; whether a second answer may replace the first stays per file as today (see the report)'),
    ('approval', 'local is not the owner', r"\buser (==|in|!=) \(?'local'", 'every signed-in person, then can()', "the check becomes can(who, right); 'local' has the role viewer"),
    ('rules', 'owner layer', r"['\"]mine['\"]|^LAYERS\b|\bowner_allowed\b|\b_owner_pinned\b|(?<!capacity\.)\bowner_words\b|\borigin_words\b|memory/<name>", 'owner or admin for everybody; a member only in own cards',
     'the top layer stays one layer; each value in it notes who set it'),
    ('actor', 'fixed actor', r"\bor ['\"](owner|<name>)['\"]|\bwho=['\"]owner['\"]|['\"](actor|by|who|role)['\"]: ['\"]owner['\"]|api:owner|token else ['\"]owner['\"]|default=['\"]<name>['\"]|['\"]from: hub-console",
     'the signed-in person', 'the default stays for a caller without a person; the site and the API always pass one'),
    ('actor', 'system actor', r"\baudit\(['\"]avalon[\w-]*['\"]", 'a service account', "the same text, read as {kind: 'service', id}"),
    ('notify', 'one recipient', r"\bnotify_owner\b|\b_notify_mod\(|skills/notify|['\"]notify['\"]|\bHAS_NOTIFY\b|\bfor_<name>\b|['\"]for['\"]: ['\"]owner['\"]|\bsite_mail\b", 'the people who hold the right that the message asks for',
     'notify(right, text) looks up the channels; with one person that is the channel of today'),
    ('money', 'account of the owner', r"\bconf\.get\(['\"](owner|accounts)['\"]\)|['\"]owner['\"]: (['\"]owner['\"]|_S)|\bacct\.get\(|\[['\"]who['\"]\]\[['\"]person['\"]\]|next\(\(\w+\[['\"]account['\"]\]",
     'the person the work is for, with an account of that person', 'choose the account by vendor and person; without a person the first one of the vendor, as today'),
    ('identity', 'one sign-in', r"\bOWNER_FILE\b|owner\.json|\bowners\(\)|owner@local|test-owner|demo@local|\bAVALON_TEST_OWNER\b|['\"]not owner['\"]|\bAVALON_(PERSON|ROLE)\b",
     'any person with an account', 'a sign-in gives a person id; an address that is in the list of owners today becomes person "owner"'),
    ('identity', 'settings of one person', r"\b(owner|interface)_language\b|\b_owner_zone\b|\bPERSON_CALLERS\b|['\"]declared_by['\"]", 'each person for own pages, owner for the host',
     'the value of the host stays and is the default of every person'),
]
RX = [(f, n, re.compile(p.replace('<name>', CODE).replace('<Name>', CODE.title()), re.M)) for f, n, p, _, _ in PATTERNS]
ACTOR = {   # found with the syntax tree, see _actor_hits
    'record without who': ('the person or service that did it', 'who() fills the field where the row is built; old rows count as the owner or the system'),
    'log without who': ('the person or service that did it', 'the helper adds who to a row that has none'),
    'call without who': ('the signed-in person', 'pass who; the default stays for the command line'),
    'answer without who': ('the person who answered', 'one more parameter who, default the owner'),
}
WHO = {'who', 'actor', 'by', 'person', 'user', 'frm', 'caller'}
RECORD = {'event', 'action', 'answer', 'decision'}
ANSWER = re.compile(r'^(answer|decide|confirm|approve|reject)_?(?!key)')


def meaning(hit):
    """(role, change) of a hit."""
    return ACTOR.get(hit['name']) or next((r, c) for _, n, _, r, c in PATTERNS if n == hit['name'])


def _names(node):
    """Every name, attribute, argument and short text in this function: does it know anything about who acts?"""
    out = set()
    for n in ast.walk(node):
        out |= {getattr(n, a) for a in ('id', 'attr', 'arg') if isinstance(getattr(n, a, None), str)}
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.add(n.value)
    return out


def _params(fn):
    return [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]


def _actor_hits(trees):
    """Actions that are written down without the person. trees = {file: tree}. Yields (file, line, name).
    record without who: a dict with one of RECORD and a time or a step, but no key of WHO.
    log without who: a function that opens a file to append (no .lock) and names nobody.
    call without who: a call that leaves out a parameter who/actor/by whose default is the owner.
    answer without who: a function named answer_*, confirm_*, ... with a parameter for the words or the answer and none for the person."""
    nodes, defaults = {rel: list(ast.walk(tree)) for rel, tree in trees.items()}, {}
    for fn in (n for ns in nodes.values() for n in ns if isinstance(n, ast.FunctionDef)):
        args, given = _params(fn), fn.args.defaults
        for name, d in [*zip(args[len(args) - len(given):], given), *((a.arg, d) for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if d)]:
            if name in WHO and isinstance(d, ast.Constant) and d.value in ('owner', CODE):
                defaults[fn.name] = (name, args.index(name) if name in args else 10 ** 6)
    for rel, ns in nodes.items():
        functions = [n for n in ns if isinstance(n, ast.FunctionDef)]
        for n in ns:
            if isinstance(n, ast.Dict):
                keys = {k.value for k in n.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                if keys & RECORD and keys & {'ts', 'at', 'step'} and not keys & WHO and None not in n.keys:      # None = **rest: who may be in there
                    yield rel, n.lineno, 'record without who'
            elif isinstance(n, ast.Call):
                name = getattr(n.func, 'attr', None) or getattr(n.func, 'id', None)
                if name in defaults and len(n.args) <= defaults[name][1] and defaults[name][0] not in {k.arg for k in n.keywords}:
                    yield rel, n.lineno, 'call without who'
                if name in ('open', 'fdopen') and len(n.args) > 1 and isinstance(n.args[1], ast.Constant) and n.args[1].value in ('a', 'ab') \
                        and 'lock' not in ast.unparse(n).lower():
                    around = [f for f in functions if f.lineno <= n.lineno <= f.end_lineno]
                    if not around or not _names(max(around, key=lambda f: f.lineno)) & WHO:
                        yield rel, n.lineno, 'log without who'
            elif isinstance(n, ast.FunctionDef):
                args = set(_params(n)) | {a.arg for a in n.args.kwonlyargs}
                if ANSWER.match(n.name) and args & {'answer', 'words', 'choice', 'verdict'} and not args & WHO:
                    yield rel, n.lineno, 'answer without who'


QUOTED = re.compile(r"""['"](\w+\.[\w.]+)['"](?!\s*:)""")


def _uses(hits, sources):
    """The lines of a page that show a text found in its string table, by the key: the page decides there who sees it."""
    keys = {}
    for h in hits:
        if h['key'] and h['family'] == 'ui' and h['class'] in ('data', 'copy'):
            keys.setdefault(h['key'], {})[h['name']] = h['family']
    for rel, (lines, skip) in sources.items():
        for i, line in enumerate(lines, 1):
            if i not in skip and not _texts(line):
                for m in QUOTED.finditer(line):
                    for name, family in keys.get(m[1], {}).items():
                        yield {'file': rel, 'line': i, 'family': family, 'name': name, 'class': 'live', 'key': None, 'match': m[0][:60]}


PAIR = re.compile(r"""(?P<k>['"][\w.]+['"])\s*:\s*(?P<v>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\[[^\]]*\])""")


def _texts(line):
    """A line of a string table as [(start, key, text)]; [] for other lines."""
    pairs = [(m.start('v'), m['k'][1:-1], m['v']) for m in PAIR.finditer(line)]
    return pairs if len(pairs) > 2 or len(line) > 400 else []


def files(root):
    for d in DIRS:
        for dp, dns, fns in os.walk(os.path.join(root, d)):
            dns[:] = sorted(x for x in dns if x not in SKIP_DIRS)
            for fn in sorted(fns):
                rel = os.path.relpath(os.path.join(dp, fn), root)
                if rel in FILE_LISTS or fn.startswith('test_') or os.path.splitext(fn)[1] not in hc.TEXT_EXT:
                    continue
                if rel in BUILT and os.path.exists(os.path.join(root, BUILT[rel])):
                    continue
                yield rel


def scan(root):
    hits, trees, seen, pages = [], {}, {}, {}
    for rel in files(root):
        try:
            with open(os.path.join(root, rel), encoding='utf-8') as f:
                src = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        found = [(family, name, m) for family, name, rx in RX for m in rx.finditer(src)]
        if rel.endswith('.py'):
            try:
                trees[rel] = ast.parse(src)
            except SyntaxError:
                pass
        regions = hc._py_regions(src) if found and rel.endswith('.py') else None
        foreign = bool(re.search(r'\.(ja|zh-\w\w)\.json$', rel))
        lines, tables = src.split('\n'), {}
        starts = [0, *itertools.accumulate(len(x) + 1 for x in lines)]
        skip = range(0)                                                  # the lines of the built part of quest.html
        if MODULES[0] in src and MODULES[1] in src:
            skip = range(src.count('\n', 0, src.index(MODULES[0])) + 1, src.count('\n', 0, src.index(MODULES[1])) + 2)
        if rel.startswith('hub-web/') and rel.endswith(('.html', '.js')):
            pages[rel] = lines, skip
        for family, name, m in found:
            i = bisect.bisect_right(starts, m.start())
            line, col = lines[i - 1], m.start() - starts[i - 1]
            if i in skip:
                continue
            if i not in tables:
                tables[i] = [] if rel.endswith('.py') else _texts(line)
            key = next((k for at, k, v in reversed(tables[i]) if at <= col < at + len(v)), None)
            cls = 'translation' if foreign else hc.classify(rel, i, col, line, regions)
            if cls == 'live' and key:
                cls = 'data'
            if name == 'answer text' and not key:                        # in code the same words are step and answer names
                continue
            if family == 'ui' and cls != 'comment' and not key and not foreign and not re.search(r"['\"`>]", line):
                cls = 'comment'
            hits.append({'file': rel, 'line': i, 'family': family, 'name': name, 'class': cls, 'key': key, 'match': m.group(0)[:60]})
    hits += _uses(hits, pages)
    for rel, line, name in _actor_hits(trees):
        hits.append({'file': rel, 'line': line, 'family': 'actor', 'name': name, 'class': 'live', 'key': None, 'match': ''})
    for h in sorted((h for h in hits if h['key'] and h['class'] == 'data'), key=lambda h: '/i18n/' not in h['file']):      # the table of i18n/ is the original
        if seen.setdefault((h['key'], h['name']), h['file']) != h['file']:
            h['class'] = 'copy'
    return hits


def places(hits):
    """{(family, name): {file: [line or line(key)]}}, live and data only, each place once."""
    out = {}
    for h in hits:
        if h['class'] in ('live', 'data'):
            at = f'{h["line"]}({h["key"]})' if h['key'] else str(h['line'])
            row = out.setdefault((h['family'], h['name']), {}).setdefault(h['file'], [])
            if at not in row:
                row.append(at)
    return out


def summary(hits):
    found = places(hits)
    return {'places': sum(len(v) for p in found.values() for v in p.values()), 'files': len({f for p in found.values() for f in p}),
            'hits_by_class': dict(Counter(h['class'] for h in hits)),
            'places_by_name': {f'{f}/{n}': sum(map(len, p.values())) for (f, n), p in found.items()}}


def listing(hits):
    """The tables of the report, one per pattern: each file with its lines, short ones together in a row."""
    found, order, out = places(hits), [(f, n) for f, n, *_ in PATTERNS] + [('actor', n) for n in ACTOR], []
    for k in order:
        if k in found:
            role, change = meaning({'name': k[1]})
            out += [f'### {k[0]}: {k[1]} ({sum(map(len, found[k].values()))})', '', f'With several people: {role}. Smallest change: {change}.', '']
            row = ''
            for f, at in sorted(found[k].items()):
                item = f'{f}:{", ".join(sorted(at, key=lambda a: int(a.split("(")[0])))}'
                if row and len(row) + len(item) > 340:
                    out.append(f'- {row}')
                    row = ''
                row += ' · ' * bool(row) + item
            out += [f'- {row}', '']
    return '\n'.join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--root', default=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--list', action='store_true')
    a = ap.parse_args(argv)
    hits = scan(a.root)
    print(json.dumps({'summary': summary(hits), 'hits': hits}, ensure_ascii=False, indent=1) if a.json else
          listing(hits) if a.list else json.dumps(summary(hits), ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())

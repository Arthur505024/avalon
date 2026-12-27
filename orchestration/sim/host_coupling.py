"""Find the places where the engine is tied to one machine (read only, standard library only), and estimate what a clean install on macOS would
run into. Scans orchestration/, hub-web/, skills/ and tests/ for absolute paths under /srv /home /etc /var, local account names, private
domains, names of private systems, and things that only Linux has (systemd, bubblewrap, setpriv, /proc, GNU-only flags, the flock command).
Each hit is a comment (comments, docstrings, documents), data (strings in data or settings files) or live (a path in code that runs), and gets
a destination: paths (a setting with a default, paths.py), plugin (a plugin for this host) or os (an adapter for the operating system). Usage:
python3 orchestration/sim/host_coupling.py [--root DIR] [--json] [--top N]"""
import argparse, io, json, os, re, sys, tokenize
from collections import Counter
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import paths

DIRS = ('orchestration', 'hub-web', 'skills', 'tests')
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', 'golden'}
TEXT_EXT = {'.py', '.sh', '.js', '.mjs', '.html', '.css', '.json', '.md', '.txt', '.toml', '.yaml', '.yml',
            '.service', '.timer', '.conf', '.jsonl', ''}
DOC_EXT = {'.md', '.txt'}
DATA_EXT = {'.json', '.jsonl', '.toml', '.yaml', '.yml', '.service', '.timer', '.conf', '.css'}
SELF = {'orchestration/sim/host_coupling.py', 'tests/test_host_coupling.py'}
ACCOUNTS = ('hub',)

# (class, name, pattern, destination); the report lists replacements for the Linux features
LINUX = [
    ('systemd', r'\bsystemctl\b|\bjournalctl\b|\bsystemd(-run)?\b|(?<=[\'"/\s])[\w@-]+\.(service|timer)\b'),
    ('bubblewrap', r'\bbwrap\b|\bbubblewrap\b'),
    ('setpriv', r'\bsetpriv\b'),
    ('proc', r'/proc/|\bproc\}/|getloadavg'),
    ('sed -i', r'\bsed\s+(-[a-zE]*\s+)*-i(?!\s*\'\')'),
    ('date -d', r'\bdate\s+(-u\s+)?(-d\b|--date)'),
    ('readlink -f', r'\breadlink\s+-[a-z]*f'),
    ('stat -c', r'\bstat\s+(-c|--format)'),
    ('find -printf', r'\bfind\b.*-printf'),
    ('xargs -r', r'\bxargs\s+(-[a-z0-9]*\s+)*-r\b'),
    ('timeout', r'(^|[\s;|&(\'"\[])timeout\s+-?[\dks]'),
    ('flock', r'(?<![.\w])flock\s+-'),
]


def site_domains():
    """The domain of this host's site (paths ORIGIN) without its first label; nothing for localhost, an address or no site."""
    host = urlsplit(paths.get('ORIGIN')).hostname or ''
    if '.' not in host or ':' in host or host.replace('.', '').isdigit():
        return ()
    return (host.split('.', 1)[1] if host.count('.') > 1 else host,)


def rules(domains=None, accounts=ACCOUNTS, bot=None):
    """The names of this host come from paths.py (ORIGIN, TRADING_BOT). A name that is not set gives no rule."""
    domains, bot = site_domains() if domains is None else domains, paths.get('TRADING_BOT') if bot is None else bot
    acc = '|'.join(map(re.escape, accounts))
    r = [('path', m, rf'(?<![\w.~-])/{m}/[\w.@~-]*', 'paths' if m in ('srv', 'home') else 'os')
         for m in ('srv', 'home', 'etc', 'var')]
    r.append(('account', 'account', rf'~({acc})\b|\b({acc})@|[\'"]({acc})[\'"]|-u\s+({acc})\b|\bsudo\s+-u\s+({acc})', 'plugin'))
    r += [('domain', d, re.escape(d), 'plugin') for d in domains]
    if bot:
        r.append(('bot', 'bot', rf'(?i)\b{re.escape(bot)}\b', 'plugin'))
    r += [('linux', n, p, 'os') for n, p in LINUX]
    return [(c, n, re.compile(p), d) for c, n, p, d in r]


def _py_regions(src):
    """Returns {line: [(start column, end column, 'comment'|'string')]}; docstrings count as comments. None when the file cannot be parsed."""
    out, prev = {}, None
    try:
        for t in tokenize.generate_tokens(io.StringIO(src).readline):
            kind = None
            if t.type == tokenize.COMMENT:
                kind = 'comment'
            elif t.type == tokenize.STRING:
                kind = 'comment' if prev in (None, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT) else 'string'
            if kind:
                (r0, c0), (r1, c1) = t.start, t.end
                for r in range(r0, r1 + 1):
                    out.setdefault(r, []).append((c0 if r == r0 else 0, c1 if r == r1 else 10 ** 6, kind))
            if t.type not in (tokenize.NL, tokenize.COMMENT):
                prev = t.type
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    return out


def classify(rel, line, col, text, regions):
    ext = os.path.splitext(rel)[1]
    if ext in DOC_EXT or '/reviews/' in rel:
        return 'comment'
    if ext in DATA_EXT:
        return 'data'
    if ext == '.py' and regions is not None:
        for c0, c1, kind in regions.get(line, ()):
            if c0 <= col < c1:
                return 'comment' if kind == 'comment' else ('data' if re.match(r'\s*[A-Z][A-Z0-9_]*\s*=', text) else 'live')
        return 'live'
    s = text.lstrip()
    if s.startswith(('#', '//', '*', '/*', '<!--')):
        return 'comment'
    for mark in (' #', '// ', '<!--'):
        i = text.find(mark)
        if 0 <= i < col and not (mark == '// ' and ':' + mark == text[i - 1:i + 3]):
            return 'comment'
    return 'live'


def scan(root, rs=None):
    rs = rs or rules()
    hits = []
    for d in DIRS:
        for dp, dns, fns in os.walk(os.path.join(root, d)):
            dns[:] = sorted(x for x in dns if x not in SKIP_DIRS)
            for fn in sorted(fns):
                p = os.path.join(dp, fn)
                rel = os.path.relpath(p, root)
                if rel in SELF or os.path.splitext(fn)[1] not in TEXT_EXT or os.path.getsize(p) > 2_000_000:
                    continue
                try:
                    src = open(p, encoding='utf-8').read()
                except (OSError, UnicodeDecodeError):
                    continue
                regions = _py_regions(src) if fn.endswith('.py') else None
                for i, text in enumerate(src.splitlines(), 1):
                    for cat, name, rx, dest in rs:
                        for m in rx.finditer(text):
                            hits.append({'file': rel, 'line': i, 'category': cat, 'name': name, 'dest': dest,
                                         'class': classify(rel, i, m.start(), text, regions),
                                         'match': m.group(0)[:60], 'text': text.strip()[:140]})
    return hits


def _is_test(rel):
    return rel.startswith('tests/') or '/tests/' in rel or os.path.basename(rel).startswith('test_')


RISK = {'bubblewrap': 5, 'setpriv': 5, 'systemd': 4, 'linux': 3, 'path': 2, 'account': 2, 'domain': 1, 'bot': 1}


def top(hits, n=20, per_file=2):
    """The live code that breaks first on macOS, worst kind first, tests and plain data last; one hit per line, at most per_file per file."""
    seen, per, out = set(), Counter(), []
    for h in sorted((h for h in hits if h['class'] == 'live'),
                    key=lambda h: (_is_test(h['file']), h['text'].startswith(('(', "'", '"', '[', '{')), -RISK.get(h['name'], RISK[h['category']]), h['file'], h['line'])):
        if (h['file'], h['line']) not in seen and per[h['file']] < per_file:
            seen.add((h['file'], h['line']))
            per[h['file']] += 1
            out.append(h)
    return out[:n]


def summary(hits):
    return {'total': len(hits),
            'by_class': dict(Counter(h['class'] for h in hits)),
            'by_dest': dict(Counter(h['dest'] for h in hits)),
            'by_category': dict(Counter(h['category'] for h in hits)),
            'live_by_dest': dict(Counter(h['dest'] for h in hits if h['class'] == 'live')),
            'live_files_by_dest': {d: len({h['file'] for h in hits if h['class'] == 'live' and h['dest'] == d})
                                   for d in ('paths', 'plugin', 'os')},
            'linux_live': dict(Counter(h['name'] for h in hits if h['category'] == 'linux' and h['class'] == 'live'))}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--root', default=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    ap.add_argument('--json', action='store_true', help='輸出全部命中(JSON)')
    ap.add_argument('--top', type=int, default=20)
    a = ap.parse_args(argv)
    hits = scan(a.root)
    if a.json:
        json.dump({'summary': summary(hits), 'hits': hits}, sys.stdout, ensure_ascii=False, indent=1)
        return 0
    print(json.dumps(summary(hits), ensure_ascii=False, indent=1))
    for h in top(hits, a.top):
        print(f"{h['file']}:{h['line']}  [{h['category']}/{h['name']} → {h['dest']}]  {h['text']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())

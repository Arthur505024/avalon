#!/usr/bin/env python3
"""Export to the public repository: build the public tree from git HEAD (not from the folder), by the classes in file-owners.json, and commit it
to a local checkout. One commit and one tag per release. Never pushes.

  public_export.py export --version v0.1.0 (--message TEXT | --message-file FILE) [--repo R]
                                                   write one release (default repo = CORE)
  public_export.py export --dry-run [--repo R]     only checks HEAD and lists files with sizes
  public_export.py check [--repo R]                quick check of the files in the folder, also uncommitted: host paths, keys, private words
  (if there is a list); exit 1 on a hit
  public_export.py check --new                     paths of HEAD that the last reviewed release did not have, and pictures no page shows;
  exit 1 if there are any
  public_export.py check --accept                  write the paths of HEAD into orchestration/public-files.txt, after a person has read them

Public = classes core, plugin:*, docs-public; private and unclassified files stay out. ROOT_MAP moves the project files from docs/public/ to
the root; policy.json, plans.json and environments.json there replace the owner's files of that name in orchestration/.
file-owners.json itself goes out without the groups and reasons of this host (public_owners).
Relative Markdown links are rewritten for the new places, #anchors in GitHub's form; a link to a private file becomes plain
text (fix_links).
The release commit carries the message that a person wrote, never the title of a private commit.
File modes stay (100755). git on the public copy runs without inherited GIT_* variables, or a hook would point it to the wrong repository.
Nothing at all is written, and files and lines are listed, if the tree or the message has a hit of secretscan, a private word
(engine-privacy.json; missing or empty = refuse all) or a host path (hardcode_guard in scheduler.json and host_patterns in the private
public-export.json), or if the tree has settings of the owner (OWNER_SETTINGS), a path that is not on the reviewed list, or a picture that no
exported page shows. The list stops a release, never a quest: check without an option does not look at it.
engine_release.py is something else: a read-only engine for other accounts. Settings public-export.json: {"checkout": path (default
<STATE>/public-repo),
"host_patterns": [patterns of paths on this machine]}."""
import argparse, bisect, functools, json, os, posixpath, re, subprocess, sys, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config_store, paths, secretscan

PUBLIC = re.compile(r'^(core|docs-public|plugin:.+)$')
ROOT_MAP = {'docs/public/README.md': 'README.md', 'docs/public/LICENSE': 'LICENSE',
            **{'docs/public/' + n: n for n in (
                'CONTRIBUTING.md', 'SECURITY.md', 'NOTICE', 'CHANGELOG.md', 'CODE_OF_CONDUCT.md', '.github/workflows/ci.yml',
                '.github/ISSUE_TEMPLATE/bug.yml', '.github/ISSUE_TEMPLATE/config.yml', '.github/PULL_REQUEST_TEMPLATE.md')},
            'docs/public/gitignore': '.gitignore',
            'docs/public/policy.json': 'orchestration/policy.json',
            'docs/public/plans.json': 'orchestration/plans.json',
            'docs/public/environments.json': 'orchestration/environments.json'}   # source -> public path; it replaces a file of that name
OWNER_SETTINGS = tuple('orchestration/' + n for n in config_store.ENGINE_FILES)   # copied into the user's settings by the install
OWNER_KEYS = ('declared_by', 'detected_hint')   # only in the settings of an owner
STATE_FILE = 'avalon-public-export'          # in the public checkout's .git/: the private commit of the last release
PENDING_FILE = 'avalon-public-export.pending'     # in the same place, only during a release: the public commit it started from ('' = none)
OWNERS_FILE = 'orchestration/file-owners.json'
LIST_FILE = 'orchestration/public-files.txt'  # private: every path of the last reviewed release, as it is named in the public repo
VERSION = re.compile(r'v(\d+)\.(\d+)\.(\d+)\Z')     # `avalon update` reads these tags
PICTURE = re.compile(r'\.(png|jpe?g|gif|webp|svg)\Z', re.I)
IDENTITY = ('avalon', 'avalon@localhost')


class ExportError(Exception):
    pass


def _fail(title, items):
    if items:
        raise ExportError(title + ':\n  ' + '\n  '.join(items))


def _git_env(extra=None):
    """No git call may inherit GIT_DIR, GIT_INDEX_FILE or GIT_WORK_TREE from a hook."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(extra or {})
    return env


def _run_git(repo, args, env=None):
    return subprocess.run(['git', '-C', repo, *args], capture_output=True, env=_git_env(env))


def _git(repo, *args, env=None):
    r = _run_git(repo, args, env)
    if r.returncode:
        raise ExportError(f'git {" ".join(args)}: {r.stderr.decode(errors="replace").strip()}')
    return r.stdout


def _setting(name, default=None):
    """Read a private setting without side effects (config_store.read would create the folder and its repository).
    Missing, not readable or not valid: default."""
    try:
        f = os.path.join(paths.get('PRIVATE'), 'settings', name)
        if not os.path.isfile(f):
            return default
        with open(f, encoding='utf-8') as fh:
            v = json.load(fh)
        import schema_check
        if schema_check.check(name, v):
            return default
        return v
    except (OSError, ValueError):
        return default


def privacy_regex_or_none(words=None):
    """As privacy_regex, but None without a list: check then skips the words."""
    try:
        return privacy_regex(words)
    except ExportError:
        return None


def privacy_regex(words=None):
    """The list of private words is required: without it, ExportError, and nothing is exported."""
    if words is None:
        words = (_setting('engine-privacy.json', {}) or {}).get('words')
    words = [w for w in words or [] if isinstance(w, str) and w]
    if not words:
        raise ExportError('privacy word list engine-privacy.json missing or empty; public export refused')
    return re.compile('|'.join(re.escape(w) for w in words), re.I)


def private_host_patterns():
    """host_patterns of the private public-export.json (paths of this machine), or []."""
    pats = (_setting('public-export.json', {}) or {}).get('host_patterns')
    return [p for p in pats or [] if isinstance(p, str) and p]


def host_regex(private=None):
    """Patterns of hardcode_guard in scheduler.json and the private host_patterns, which must not be in that public file."""
    with open(os.path.join(HERE, 'scheduler.json'), encoding='utf-8') as f:
        pats = list((json.load(f).get('hardcode_guard') or {}).get('patterns') or [])
    if private is None:
        private = private_host_patterns()
    pats += [p for p in private or [] if isinstance(p, str) and p]
    if not pats:
        raise ExportError('no host path patterns (scheduler.json hardcode_guard, public-export.json host_patterns); public export refused')
    return re.compile('|'.join(f'(?:{p})' for p in pats))


def _glob_re(pat):
    out, i = [], 0
    while i < len(pat):
        if pat.startswith('**', i):
            out.append('.*'); i += 2; continue
        c = pat[i]
        if c == '[':
            j = pat.index(']', i + 1)
            body = pat[i + 1:j]
            out.append('[' + ('^' + body[1:] if body.startswith('!') else body) + ']')
            i = j + 1; continue
        out.append('[^/]*' if c == '*' else '[^/]' if c == '?' else re.escape(c))
        i += 1
    return re.compile(''.join(out) + r'\Z')


def classes(owners, tree):
    """{path: class}. Named entries first, then the default ones. No match, or two classes: private."""
    groups = [(bool(g.get('default')), g['class'], [_glob_re(p) for p in g['patterns']]) for g in owners['groups']]
    out = {}
    for p in tree:
        got = set()
        for want_default in (False, True):
            got = {c for d, c, rx in groups if d == want_default and any(r.match(p) for r in rx)}
            if got:
                break
        out[p] = got.pop() if len(got) == 1 else 'private'
    return out


def _entries(repo, sha):
    """[(git mode, path)], with 100644 and 100755."""
    out = []
    for rec in _git(repo, 'ls-tree', '-r', '-z', sha).split(b'\0'):
        if not rec:
            continue
        meta, path = rec.split(b'\t', 1)
        out.append((meta.split()[0].decode(), path.decode()))
    return out


def _md_links(text, fn):
    """Calls fn(text, path, #anchor) for each relative link and puts its result there (path is '' for a link within the page). Code and URLs stay."""
    def one(m):
        if m[1] is None or not (m[2] or m[3]) or re.match(r'[a-zA-Z][\w+.-]*:|/', m[2]):
            return m[0]
        return fn(m[1], m[2], m[3] or '')
    code = r'^[ \t]*```.*?^[ \t]*```|(?<!`)(`+)(?!`)[^\n]*?(?<!`)\4(?!`)'
    link = r'\[((?:`[^`\n]*`|[^`\[\]\n])*)\]\(([^)\s#]*)(#[^)\s]*)?\)'
    return re.sub(link + '|' + code, one, text, flags=re.S | re.M)


def _exists(tree, path):
    return path in tree or path == '.' or any(p.startswith(path + '/') for p in tree)


def _target(page, url):
    return posixpath.normpath(posixpath.join(posixpath.dirname(page), url)) if url else page


@functools.lru_cache(maxsize=None)
def _anchors(data):
    """Anchors of the headings, by GitHub's rules: lower case, no punctuation, blanks become -, doubles get -1, -2."""
    text, seen, out = re.sub(r'^[ \t]*```.*?^[ \t]*```', '', data.decode('utf-8', 'replace'), flags=re.S | re.M), {}, set()
    for h in re.findall(r'^#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$', text, re.M):
        slug = re.sub(r'[^\w\- ]', '', re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', h).lower()).replace(' ', '-')
        n = seen[slug] = seen.get(slug, -1) + 1
        out.add(f'{slug}-{n}' if n else slug)
    return frozenset(out)


def _anchor(tree, path, anchor):
    """The right #anchor in this file: corrected if only punctuation differs (#plan-json for plan.json), None if there is none."""
    name = urllib.parse.unquote(anchor[1:])
    if name in ('', 'top') or path not in tree or not path.endswith('.md'):
        return anchor
    have = _anchors(tree[path][1])
    loose = {re.sub(r'[\W_]', '', h): '#' + h for h in sorted(have, reverse=True)}
    return anchor if name in have else loose.get(re.sub(r'[\W_]', '', name))


def broken_links(tree):
    """Relative links in the public tree that lead to no file or heading: ['file → link']."""
    bad = []
    for p, (_, data) in sorted(tree.items()):
        def look(label, url, anchor):
            to = _target(p, url)
            if not _exists(tree, to):
                bad.append(f'{p} → {url}')
            elif _anchor(tree, to, anchor) != anchor:
                bad.append(f'{p} → {url}{anchor}')
            return ''
        if p.endswith('.md'):
            _md_links(data.decode('utf-8', 'replace'), look)
    return bad


def fix_links(tree):
    """Links that are right in the private repository can break in the public one. Moved files get their new place, links to private files become
    text, anchors are corrected. A heading that is not found stays for broken_links to report."""
    back = {v: k for k, v in ROOT_MAP.items()}
    broken = {x.split(' → ')[0] for x in broken_links(tree)}
    for p in broken:
        here = posixpath.dirname(p)

        def fix(label, url, anchor):
            to = _target(p, url)
            if _exists(tree, to):
                return f'[{label}]({url}{_anchor(tree, to, anchor) or anchor})'
            src = posixpath.normpath(posixpath.join(posixpath.dirname(back.get(p, p)), url))
            dest = ROOT_MAP.get(src, src)
            return f'[{label}]({posixpath.relpath(dest, here or ".")}{_anchor(tree, dest, anchor) or anchor})' if _exists(tree, dest) else label
        mode, data = tree[p]
        tree[p] = (mode, _md_links(data.decode('utf-8', 'surrogateescape'), fix).encode('utf-8', 'surrogateescape'))
    return tree


def public_owners(owners):
    """file-owners.json as every public tree has it: the public groups, and of each only what decides about a path. The other groups, the
    reasons and the note tell which files and tools only this host has. In a copy such a path may match a default group: a file that is
    not there has no class (hub-web/avalon/edition.py)."""
    groups = [g for g in owners['groups'] if PUBLIC.match(g['class'])]
    names = [p for g in groups for p in g['patterns'] if not re.search(r'[*?\[]', p)]
    _fail(f'{OWNERS_FILE}: a public group names a file that is not public', sorted(p for p, c in classes(owners, names).items() if c == 'private'))
    out = [{'class': g['class'], 'patterns': g['patterns'], **({'default': True} if g.get('default') else {})} for g in groups]
    return (json.dumps({'groups': out}, ensure_ascii=False, indent=2) + '\n').encode()


def _build(owners, paths, read):
    """{public path: (git mode, bytes)} of these paths; read(path) gives mode and bytes. The classes come from the full list."""
    pub = [p for p, c in classes(owners, paths).items() if PUBLIC.match(c)]
    replaced = {ROOT_MAP[p] for p in pub if p in ROOT_MAP}       # replaced by a public version, for example policy.json
    tree = {ROOT_MAP.get(p, p): read(p) for p in pub if p in ROOT_MAP or p not in replaced}
    if OWNERS_FILE in tree:
        tree[OWNERS_FILE] = (tree[OWNERS_FILE][0], public_owners(owners))
    return fix_links(tree)


def public_tree(repo, sha):
    """{public path: (git mode, bytes)} at this commit, by its own file-owners.json, with ROOT_MAP applied."""
    modes = {p: m for m, p in _entries(repo, sha)}
    try:
        owners = json.loads(_git(repo, 'cat-file', 'blob', f'{sha}:{OWNERS_FILE}'))
    except (ExportError, ValueError) as e:
        raise ExportError(f'{sha[:12]}: cannot read {OWNERS_FILE} ({e})')
    return _build(owners, list(modes), lambda p: (modes[p], _git(repo, 'cat-file', 'blob', f'{sha}:{p}')))


def worktree_tree(repo):
    """{public path: (mode, bytes)} from the folder: tracked files and new ones that are not ignored."""
    try:
        with open(os.path.join(repo, OWNERS_FILE), encoding='utf-8') as f:
            owners = json.load(f)
    except (OSError, ValueError) as e:
        raise ExportError(f'cannot read {OWNERS_FILE} ({e})')
    listed = _git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').decode().split('\0')

    def read(p):
        with open(os.path.join(repo, p), 'rb') as f:
            return '100644', f.read()
    return _build(owners, sorted({p for p in listed if p and os.path.isfile(os.path.join(repo, p))}), read)


def check(repo, words=None):
    """(hits, were private words checked?). For tests and before a merge: looks at the public files in the folder, writes nothing."""
    priv = privacy_regex_or_none(words)
    return problems(worktree_tree(repo), priv, host_regex()), priv is not None


def _lines(text, test):
    return [i for i, l in enumerate(text.split('\n'), 1) if test(l)] or [1]


def _hits(rx, text, keep=lambda m: True):
    """The number of every line with a match, each line once."""
    out, at, line = [], 0, 1
    for m in rx.finditer(text):
        line, at = line + text.count('\n', at, m.start()), m.start()
        if keep(m) and line not in out[-1:]:
            out.append(line)
    return out


def _shown(path, *rxs):
    """The path as a report may show it: what a rule matches in it becomes [hidden]."""
    for rx in rxs:
        path = rx.sub('[hidden]', '/' + path).removeprefix('/') if rx is not None else path
    return path


def _keys(v):
    if isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _keys(x)
    elif isinstance(v, list):
        for x in v:
            yield from _keys(x)


def owner_settings(path, text):
    """A public settings file must not be the owner's: [(line, reason)]. One that cannot be read is a hit too."""
    if path not in OWNER_SETTINGS:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return [(1, 'settings file is not valid JSON')]
    found = set(_keys(data))
    bad = [(n, f'owner setting {k}') for k in OWNER_KEYS if k in found for n in _lines(text, lambda l: f'"{k}"' in l)]
    rules = data.get('rules') if isinstance(data, dict) else None
    if isinstance(rules, dict):                  # form of environments.json: {"rules": {"rules": [...]}}
        rules = rules.get('rules')
    return bad + ([(_lines(text, lambda l: '"rules"' in l)[0], 'host rules')] if rules else [])


def problems(files, priv, host):
    """Every line and path of each file: secretscan, private words, host paths, settings of the owner -> ['path:line: reason'] or ['path: reason
    in the path']. Gives the place only, never the text that was found; in a path that part becomes [hidden]."""
    bad, secrets = [], {kind: re.compile(rx) for kind, rx in secretscan.PATTERNS}
    whole = host and re.compile(f'(?:{host.pattern})[^/]*')       # a rule may match only the start of a folder name: hide all of it
    for p, (_, data) in sorted(files.items()):
        text, name = data.decode('utf-8', 'replace'), _shown(p, priv, whole, *secrets.values())
        bad += [f'{name}: secretscan {kind} in the path' for _, kind in secretscan.scan_text(p, p)]
        for _, kind in secretscan.scan_text(p, text):             # it says which kinds are there, the lines come from the same pattern
            if kind in secrets:
                bad += [f'{name}:{n}: secretscan {kind}' for n in _hits(secrets[kind], text, lambda m: not secretscan.PLACEHOLDER.search(m[0]))]
        bad += [f'{name}:{n}: {why}' for n, why in owner_settings(p, text)]
        for rx, why in ((priv, 'private word'), (host, 'host path')):
            if rx is not None:
                bad += [f'{name}: {why} in the path'] * bool(rx.search('/' + p))
                bad += [f'{name}:{n}: {why}' for n in _hits(rx, text)]
        bad += [f'{name}:{n}: private word in pieces' for n in (split_words(text, priv) if priv is not None else ())]
    return bad


# The end of one string literal up to the start of the next: 'ab' + 'cd', 'ab' 'cd', 'ab' +<newline> f'cd', with a # comment in between.
_SEAM = re.compile(r'''['"`](?:(?:[\s+]|\\\n|#[^\n]*\n)+[rbuf]{0,2})?['"`]''', re.I)


def split_words(text, rx):
    """Lines where rx matches only after neighbouring string literals are joined: a word written in pieces is still the word."""
    joined, seams, end, size, gone = [], [], 0, 0, 0
    for m in _SEAM.finditer(text):
        joined.append(text[end:m.start()])
        size, gone, end = size + m.start() - end, gone + m[0].count('\n'), m.end()
        seams.append((size, gone))
    joined = ''.join(joined) + text[end:]

    def line(i):                                 # line breaks before i, those inside a seam included
        n = bisect.bisect_right(seams, (i, float('inf')))
        return joined.count('\n', 0, i) + 1 + (seams[n - 1][1] if n else 0)
    whole = {text.count('\n', 0, m.start()) + 1 for m in rx.finditer(text)}
    return sorted({line(m.start()) for m in rx.finditer(joined.replace('/', '\0'))} - whole)     # list entries that are paths may stand in pieces: tests write them so on purpose


def _reviewed(text):
    return {l.strip() for l in text.splitlines() if l.strip() and not l.startswith('#')}


def new_paths(tree, listed):
    """Public paths that the reviewed list does not hold."""
    return sorted(p for p in tree if p not in listed)


def unshown_pictures(tree):
    """Pictures that no exported page or program names. Tests do not count: they show nothing to a reader."""
    texts = [data for p, (_, data) in tree.items() if not PICTURE.search(p) and not p.startswith('tests/')]
    return sorted(p for p in tree if PICTURE.search(p) and not any(posixpath.basename(p).encode() in t for t in texts))


def _last(repo, checkout, head):
    """The private commit of the last release ('' before the first); refuses when main no longer contains it."""
    state = os.path.join(checkout, '.git', STATE_FILE)
    last = open(state).read().strip() if os.path.isfile(state) else ''
    if last and _run_git(repo, ['merge-base', '--is-ancestor', last, head]).returncode:
        raise ExportError(f'last exported {last[:12]} is not an ancestor of HEAD; refusing')
    return last


def _release_faults(checkout, version, message, priv, host):
    """What is wrong with the version and the message that a person wrote."""
    bad, new = [], VERSION.match(version or '')
    if not new:
        bad.append(f'version {version!r}: write it as v0.1.0')
    elif os.path.isdir(os.path.join(checkout, '.git')):
        tags = [m for t in _git(checkout, 'tag', '--list').decode().split() if (m := VERSION.match(t))]
        newest = max(tags, key=lambda m: tuple(map(int, m.groups())), default=None)
        if newest and tuple(map(int, new.groups())) <= tuple(map(int, newest.groups())):
            bad.append(f'version {version}: {newest[0]} is already released, take a higher one')
    if not (message or '').strip():
        bad.append('message is empty: write what changed for the user')
    for n, line in enumerate((message or '').split('\n'), 1):
        if priv.search(line) or host.search(line) or secretscan.scan_text('message', line):
            bad.append(f'message:{n}: private word, host path or secret')
    return bad


def checkout_path():
    return os.path.expanduser((_setting('public-export.json', {}) or {}).get('checkout')
                              or os.path.join(paths.get('STATE'), 'public-repo'))


def _apply_modes(checkout, wanted):
    """With core.filemode=false, git add loses 100755: give regular files the mode of the source."""
    plus, minus = [], []
    for rec in _git(checkout, 'ls-files', '-s', '-z').split(b'\0'):
        if not rec:
            continue
        meta, path = rec.split(b'\t', 1)
        path, have = path.decode(), meta.split()[0].decode()
        want = wanted.get(path)
        if want == have or want not in ('100644', '100755'):
            continue
        (plus if want == '100755' else minus).append(path)
    for flag, paths in (('+x', plus), ('-x', minus)):
        for i in range(0, len(paths), 40):
            _git(checkout, 'update-index', '--chmod=' + flag, '--', *paths[i:i + 40])


def _head(checkout):
    r = _run_git(checkout, ['rev-parse', '--verify', 'HEAD'])
    return r.stdout.decode().strip() if r.returncode == 0 else ''


def _undo_unfinished(checkout):
    """A release that was cut off after its commit and before its tag was never complete: take that commit back, so that running it again
    gives one commit, also when main has moved. Only the commit that the mark describes; one with a tag stays."""
    mark, head = os.path.join(checkout, '.git', PENDING_FILE), _head(checkout)
    if not os.path.isfile(mark):
        return
    with open(mark) as f:
        base = f.read().split()
    if head and [head] != base and not _git(checkout, 'tag', '--points-at', head).strip():
        if _git(checkout, 'rev-list', '--parents', '-n', '1', head).decode().split()[1:] != base:
            raise ExportError(f'{checkout}: a release was cut off, and its last commit {head[:12]} is not the one of that release; look at it by hand')
        _git(checkout, 'update-ref', *(['HEAD', base[0], head] if base else ['-d', 'HEAD', head]))
    os.remove(mark)


def export(repo, checkout=None, version='', message='', dry_run=False, words=None):
    """One release → {'checkout', 'head', 'last', 'version', 'files': [(path, size)], 'written': 0 or 1}. Everything is checked before anything is
    written. A dry run needs no version and no message, but checks them when they are given."""
    checkout = checkout or checkout_path()
    priv, host = privacy_regex(words), host_regex()
    head = _git(repo, 'rev-parse', 'HEAD').decode().strip()
    last, tree = _last(repo, checkout, head), public_tree(repo, head)
    listed = _run_git(repo, ['cat-file', 'blob', f'{head}:{LIST_FILE}'])      # missing = nothing was reviewed
    hide = [priv, re.compile(f'(?:{host.pattern})[^/]*'), *(re.compile(rx) for _, rx in secretscan.PATTERNS)]     # as in problems()
    bad = [f'not on the reviewed list {LIST_FILE}: {_shown(p, *hide)}' for p in new_paths(tree, _reviewed(listed.stdout.decode()))]
    bad += [f'no exported page shows this picture: {_shown(p, *hide)}' for p in unshown_pictures(tree)] + problems(tree, priv, host)
    if version or message or not dry_run:
        bad += _release_faults(checkout, version, message, priv, host)
    _fail('public export refused, nothing written', bad)
    res = {'checkout': checkout, 'head': head, 'last': last, 'version': version, 'written': 0,
           'files': [(p, len(data)) for p, (_, data) in sorted(tree.items())]}
    if dry_run:
        return res
    if not os.path.isdir(os.path.join(checkout, '.git')):
        os.makedirs(checkout, exist_ok=True)
        _git(checkout, 'init', '-q', '-b', 'main')
    _undo_unfinished(checkout)
    for k, v in (('user.name', IDENTITY[0]), ('user.email', IDENTITY[1]),
                 ('commit.gpgsign', 'false'), ('tag.gpgsign', 'false'), ('core.filemode', 'true')):
        _git(checkout, 'config', k, v)
    for p in _git(checkout, 'ls-files', '-z').decode().split('\0'):
        if p and os.path.lexists(os.path.join(checkout, p)):
            os.remove(os.path.join(checkout, p))
    modes = {}
    for p, (mode, data) in tree.items():
        os.makedirs(os.path.dirname(dest := os.path.join(checkout, p)) or checkout, exist_ok=True)
        with open(dest, 'wb') as f:
            f.write(data)
        if mode in ('100644', '100755'):
            os.chmod(dest, 0o755 if mode == '100755' else 0o644)
        modes[p] = mode
    _git(checkout, 'read-tree', '--empty')       # exactly the files of the tree: nothing that a run left in the folder, nothing dropped by an ignore rule
    names = sorted(tree)
    for i in range(0, len(names), 100):
        _git(checkout, 'add', '-f', '--', *names[i:i + 100], env={'GIT_LITERAL_PATHSPECS': '1'})
    _apply_modes(checkout, modes)
    diff = _run_git(checkout, ['diff', '--cached', '--quiet'])
    if diff.returncode not in (0, 1):
        raise ExportError('git diff --cached --quiet: ' + diff.stderr.decode(errors='replace').strip())
    before = _head(checkout)
    when = _git(repo, 'log', '-1', '--format=%ct', head).decode().strip() + ' +0000'      # UTC: no time zone of a person
    env = {'GIT_AUTHOR_DATE': when, 'GIT_COMMITTER_DATE': when}
    mark = os.path.join(checkout, '.git', PENDING_FILE)
    if diff.returncode == 1:
        with open(mark, 'w') as f:
            f.write(before + '\n')
        _git(checkout, 'commit', '-q', '--cleanup=whitespace', '-m', message, env=env)
        if _head(checkout) in ('', before):
            raise ExportError(f'{head[:12]}: public commit did not happen; progress not recorded')
    elif not before or _git(checkout, 'tag', '--points-at', 'HEAD').strip():
        return res                               # nothing public changed since the last release: no commit, no tag, no mark
    _git(checkout, 'tag', '-a', version, '--cleanup=whitespace', '-m', message, env=env)
    with open(os.path.join(checkout, '.git', STATE_FILE), 'w') as f:
        f.write(head + '\n')
    if os.path.isfile(mark):
        os.remove(mark)
    res['written'] = 1
    return res


def review_list(repo, accept=False):
    """→ (paths of HEAD that the list in the work tree does not hold, pictures no page shows); accept writes the list."""
    tree, path = public_tree(repo, 'HEAD'), os.path.join(repo, LIST_FILE)
    if accept:
        with open(path, 'w', encoding='utf-8') as f:
            f.write('# Every path of the last reviewed public release. Written by: public_export.py check --accept (docs/public-export.md)\n'
                    + ''.join(p + '\n' for p in sorted(tree)))
    try:
        with open(path, encoding='utf-8') as f:
            listed = _reviewed(f.read())
    except FileNotFoundError:
        listed = set()
    return new_paths(tree, listed), unshown_pictures(tree)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    e = sub.add_parser('export')
    e.add_argument('--dry-run', action='store_true')
    e.add_argument('--version', default='', help='tag of this release, for example v0.1.0')
    m = e.add_mutually_exclusive_group()
    m.add_argument('--message', default='', help='what changed, written for a user')
    m.add_argument('--message-file', default='', help='the same from a file')
    c = sub.add_parser('check')
    g = c.add_mutually_exclusive_group()
    g.add_argument('--new', action='store_true', help='paths the last reviewed release did not have')
    g.add_argument('--accept', action='store_true', help='these paths were read: write the list')
    for s in (e, c):
        s.add_argument('--repo', default=None)
    a = ap.parse_args(argv)
    repo = a.repo or paths.get('CORE')
    try:
        if a.cmd == 'check' and (a.new or a.accept):
            new, pictures = review_list(repo, a.accept)
            for x in new + [f'{p}: no exported page shows this picture' for p in pictures]:
                print(x)
            if a.accept:
                print(f'{LIST_FILE} written; commit it, the release reads it from HEAD')
            return 1 if new or pictures else 0
        if a.cmd == 'check':
            bad, words = check(repo)
            for x in bad:
                print(x)
            print(f'{len(bad)} problems' + ('' if words else ' (privacy word list absent: private words not checked)'))
            return 1 if bad else 0
        message = a.message
        if a.message_file:
            with open(a.message_file, encoding='utf-8') as f:
                message = f.read()
        r = export(repo, version=a.version, message=message, dry_run=a.dry_run)
    except (ExportError, OSError) as err:
        print(f'{a.cmd} failed: {err}', file=sys.stderr)
        return 1
    for p, n in r['files']:
        print(f'{n:>8}  {p}')
    state = 'dry-run, nothing written' if a.dry_run else f'release {a.version} written' if r['written'] else 'nothing public changed, no release'
    print(f'{len(r["files"])} files, {sum(n for _, n in r["files"])} bytes, HEAD {r["head"][:12]}, '
          f'last release from {r["last"][:12] or "none"} → {r["checkout"]} ({state})')
    if r['written']:
        print(f'not pushed. To publish (the owner decides): git -C {r["checkout"]} push origin main {a.version}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

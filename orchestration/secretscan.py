#!/usr/bin/env python3
"""Looks for secrets in what is about to be committed or pushed. Used by snapshot.sh (before a commit) and backup.sh (before a push).

  secretscan.py --staged            changes that are added, but not committed
  secretscan.py --range A..B        a range of commits
  secretscan.py --file F [F...]     files

A hit prints the file and the kind and exits with 1; an error while reading exits with 2.
--range also reads secretscan-allow.txt beside this file: checked test data, as full SHA:path or only a path.
The scope step (steps/scope.py) uses scan_change on the diff of a branch; there only lines with a path alone count, since a diff has no SHA.
There are no patterns in that list, and --staged and --file do not use it.
"""
import os, re, subprocess, sys

PATTERNS = [
    ('Anthropic key', r'sk-ant-[A-Za-z0-9_-]{10,}'),
    ('OpenAI key', r'sk-(?:proj-)?[A-Za-z0-9_-]{32,}'),
    ('GitHub token', r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}'),
    ('Avalon API token', r'avk_[0-9a-f]{6,}_[A-Za-z0-9_-]{16,}'),     # hub-web/avalon/api_tokens.create
    ('AWS key', r'AKIA[0-9A-Z]{16}'),
    ('Google API key', r'AIza[0-9A-Za-z_-]{35}'),
    ('Google OAuth secret', r'GOCSPX-[A-Za-z0-9_-]{10,}'),
    ('Google OAuth token', r'ya29\.[A-Za-z0-9_-]{20,}|\b1//0[A-Za-z0-9_-]{20,}'),
    ('JWT', r'eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}'),
    ('Cloudflare tunnel token', r'eyJh[A-Za-z0-9+/=_-]{60,}'),     # base64 of JSON, without dots
    ('Slack token', r'xox[bpars]-[A-Za-z0-9-]{10,}'),
    ('Private key', r'-----BEGIN [A-Z ]*PRIVATE KEY'),
    ('Password in URL', r'[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]{3,}@'),
    ('Secret assignment', r'(?i)\b(?:api[_-]?key|secret|passwd|password|token)\s*[=:]\s*["\']?[A-Za-z0-9_\-/+=]{20,}'),
]
BAD_NAMES = re.compile(r'(^|/)(\.env(\..*)?|.*\.pem|.*\.key|id_(rsa|ed25519|ecdsa)|owner\.json|vault\.key|talk\.jsonl|audit\.jsonl|'
                       r'.*oauth-token.*|credentials/.*|token)$')
PLACEHOLDER = re.compile(r'(?i)://[^:/@\s]*:(pass|password|secret|\*+|x+|<[^>]*>|\$\{?\w+\}?)@|example|placeholder|your[_-]?(key|token)|xxxx')
ALLOW = re.compile(r'secretscan\.py$')     # this file is full of patterns
_SHA = re.compile(r'[0-9a-f]{40}')
_BAD_FILE = 'file that must never be committed'


def allow_path():
    """The list beside this file. Tests may use another one, only together with AVALON_TESTS_RUNNING=1."""
    override = os.environ.get('AVALON_SECRETSCAN_ALLOW')
    if override and os.environ.get('AVALON_TESTS_RUNNING') == '1':
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'secretscan-allow.txt')


def _exact_repo_path(path):
    if not path or path.startswith('/') or path.endswith('/'):
        return False
    if any(ch in path for ch in '*?[]\\'):
        return False
    return all(part not in ('', '.', '..') for part in path.split('/'))


def parse_allow(lines):
    """(set of paths, set of (sha, path)). A line that fits neither allows nothing."""
    paths, pairs = set(), set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        sha, sep, rel = line.partition(':')
        if sep:
            if _SHA.fullmatch(sha) and _exact_repo_path(rel):
                pairs.add((sha, rel))
        elif _exact_repo_path(line):
            paths.add(line)
    return paths, pairs


def load_allow(path=None):
    path = allow_path() if path is None else path
    try:
        with open(path, encoding='utf-8') as f:
            return parse_allow(f)
    except OSError:
        return set(), set()


def range_allowed(sha, path, allow):
    paths, pairs = allow
    if path in paths:
        return True
    return bool(sha) and (sha, path) in pairs


def scan_text(name, text):
    hits = []
    if BAD_NAMES.search(name):
        hits.append((name, _BAD_FILE))
    if ALLOW.search(name):
        return hits
    for label, pat in PATTERNS:
        for m in re.finditer(pat, text):
            if PLACEHOLDER.search(m.group(0)):
                continue
            hits.append((name, label))
            break
    return hits


def scan_diff(diff):
    """Only '\\n' ends a line, and '+++ ' is a file header only outside a hunk: added text cannot pass for a header or drop out."""
    hits, name, buf, hunk = [], None, [], False
    for line in diff.split('\n'):
        if line.startswith('diff --git '):
            hunk = False
        elif line.startswith('@@'):
            hunk = True
        elif line.startswith('+++ ') and not hunk:
            if name:
                hits += scan_text(name, '\n'.join(buf))
            name, buf = line[4:].rstrip('\t').strip('"').removeprefix('b/'), []
        elif line.startswith('+'):
            buf.append(line[1:])
    if name:
        hits += scan_text(name, '\n'.join(buf))
    return hits


def scan_change(diff, allow=None):
    """One card's branch diff. A path listed on its own in the allow list skips pattern hits, never a forbidden file name."""
    allow = load_allow() if allow is None else allow
    return [(p, kind) for p, kind in scan_diff(diff) if kind == _BAD_FILE or not range_allowed(None, p, allow)]


def scan_range(text, allow):
    """Output of git log -p --format='commit %H'. The list can allow a pattern hit, never a forbidden file name."""
    hits, sha, name, buf = [], None, None, []

    def flush():
        nonlocal name, buf
        if not name:
            buf = []
            return
        for path, label in scan_text(name, '\n'.join(buf)):
            if label != _BAD_FILE and range_allowed(sha, path, allow):
                continue
            hits.append((path, label))
        name, buf = None, []

    for line in text.splitlines():
        if len(line) == 47 and line.startswith('commit ') and _SHA.fullmatch(line[7:]):
            flush()
            sha = line[7:]
            continue
        if line.startswith('+++ '):
            flush()
            name = line[6:] if line.startswith('+++ b/') else line[4:]
            if name == '/dev/null':
                name = None
            buf = []
        elif line.startswith('+') and not line.startswith('+++'):
            buf.append(line[1:])
    flush()
    return hits


def read_diff(args):
    # Git patches can contain mixed encodings. Preserve invalid UTF-8 bytes
    # while keeping ASCII credential patterns visible to the scanner.
    result = subprocess.run(['git', *args], capture_output=True, check=True)
    return result.stdout.decode('utf-8', errors='surrogateescape')


def main():
    a = sys.argv[1:]
    try:
        if a == ['--staged']:
            hits = scan_diff(read_diff(['diff', '--cached', '-U0']))
        elif len(a) == 2 and a[0] == '--range':
            hits = scan_range(read_diff(['log', '-p', '-U0', '--format=commit %H', '--end-of-options', a[1], '--']), load_allow())
        elif a[:1] == ['--file'] and len(a) > 1:
            hits = []
            for f in a[1:]:
                with open(f, encoding='utf-8', errors='surrogateescape') as source:
                    hits += scan_text(f, source.read())
        else:
            print(__doc__, file=sys.stderr)
            sys.exit(2)
    except (OSError, subprocess.CalledProcessError):
        print('Secret scanner could not read its input.', file=sys.stderr)
        sys.exit(2)
    for f, k in sorted(set(hits)):
        print(f'{k}: {f}')
    sys.exit(1 if hits else 0)


if __name__ == '__main__':
    main()

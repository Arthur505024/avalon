"""Temporary branches for CI with the public tree. Before each push: a real git diff --name-only against the public classes, and secretscan on the
diff of the public files.

Classes come from file-owners (core, plugin:*, docs-public, as in public_export.PUBLIC), read at the fork point: a card must not be able to
declare a private path public in the same diff. engine-files.json would not do, because it has no tests.
Private files that the branch changes are left out of the pushed tree, content and name. No push, and the card is tested on this host: when _judge
gives a reason, on a hit in the diff, on a problem in the public tree, or without a public remote.
If all is clean, also the folder, and the remote has a name and an address, the public tree and a workflow are pushed.
The branch has the id of the card. The workflow exists only there (no permissions; a newer run cancels the old one), not in the source repository.
Every push and every delete goes through _send, which knows only names that start with FULL_PREFIX: never main, never a tag.

With ci_tree: full, push_full is used: the whole branch, with main merged in, goes to a private repository and runs that repository's workflow.
"""
import contextlib, json, os, re, shutil, subprocess, tempfile, time, uuid

import public_export
import secretscan
import test_sandbox
import wt_git

OWNERS_PATH = public_export.OWNERS_FILE
WORKFLOW_PATH = '.github/workflows/ci.yml'
# Three jobs, each with a third of the test files. GitHub calls the run a success only when all jobs passed. The tests that need a browser, bubblewrap or
# strace skip themselves without it, so the install step also starts each of them once: what does not work fails the run.
# The log lists the test files and the skipped tests: the test step runs a file with a skipped test on this host too.
WORKFLOW = """\
name: ci
on: {push: {branches: ['avalon-ci-*']}}
permissions: {}
concurrency:
  group: ${{ github.head_ref || github.ref_name || github.run_id }}
  cancel-in-progress: true
jobs:
  test:
    strategy:
      fail-fast: false        # the other parts go on, so that the names of all failed tests are known
      matrix: {part: [1, 2, 3]}
    runs-on: ubuntu-24.04
    timeout-minutes: 25
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
        with: {persist-credentials: false}
      - name: Install browser and sandbox
        run: |        # one command a line: the first that fails ends the job
          sudo apt-get update
          sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends bubblewrap strace
          sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0
          mkdir "$RUNNER_TEMP/browser"
          cd "$RUNNER_TEMP/browser"
          export NODE_PATH="$PWD/node_modules" PLAYWRIGHT_BROWSERS_PATH="$PWD/ms-playwright"
          npm install --no-save --no-package-lock playwright@1.65.1
          npx playwright install --with-deps --only-shell chromium
          bwrap --ro-bind / / --dev /dev --proc /proc --unshare-net true
          strace -o /dev/null true
          node -e "require('playwright').chromium.launch().then(b => b.close())"
          echo "NODE_PATH=$NODE_PATH" >> "$GITHUB_ENV"
          echo "PLAYWRIGHT_BROWSERS_PATH=$PLAYWRIGHT_BROWSERS_PATH" >> "$GITHUB_ENV"
      - name: Run tests
        env: {AVALON_TEST_TIMEOUT_S: 1200, AVALON_TEST_PART: "${{ matrix.part }}/3", AVALON_TEST_LIST_SKIPS: 1}
        run: tests/run.sh
"""

FULL_PREFIX = 'avalon-ci-'      # must fit the branch pattern in .github/workflows/ci.yml
REPLACED = {*public_export.ROOT_MAP.values(), 'docs/public/' + WORKFLOW_PATH}      # the public tree has other content at (or from) these paths
_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,120}\Z')
_BASE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,160}\Z')
_REMOTE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,80}\Z')


class _GitError(Exception):
    pass


def _no(reason, nxt=True):
    return {'pushed': False, 'next': nxt, 'reason': reason}


def _env(extra=None):
    # GIT_DIR, GIT_INDEX_FILE or GIT_WORK_TREE from a hook would point the diff and the temporary repository to the wrong place
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_TERMINAL_PROMPT'] = '0'
    if extra:
        env.update(extra)
    return env


def _git(repo, args, extra=None):       # without renames: a private file moved to a public path must show its old path too
    try:
        got = wt_git.run(repo, '-c', 'diff.renames=false', *args, text=False, env=_env(extra), timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise _GitError('git failed')
    if got.returncode:
        raise _GitError('git failed')
    return got.stdout.decode('utf-8', 'replace')


def _send(repo, url, src, name):
    """The only push in this file; src '' deletes. Any name but a temporary one is refused."""
    if not isinstance(name, str) or not _REF.fullmatch(name) or not name.startswith(FULL_PREFIX) or name == FULL_PREFIX:
        raise _GitError('not a temporary branch')
    _git(repo, ['push', '--quiet', *(['--force'] if src else []), url, '%s:refs/heads/%s' % (src, name)])


def _lines(repo, args):
    return [p for p in _git(repo, args).splitlines() if p]


def _paths(repo, args):
    """As _lines, for paths: git puts a name with other than ASCII letters in quotes, and then it would fit no class."""
    return [p for p in _git(repo, [*args, '-z']).split('\0') if p]


def _inside(root, rel):
    if not rel or os.path.isabs(rel) or rel.startswith(('\\', '../')) or '/../' in '/%s/' % rel:
        raise _GitError('bad path')
    dest = os.path.realpath(os.path.join(root, rel))
    base = os.path.realpath(root)
    if dest != base and not dest.startswith(base + os.sep):
        raise _GitError('bad path')
    return dest


def _owners(repo, ref):
    try:
        data = json.loads(_git(repo, ['cat-file', 'blob', f'{ref}:{OWNERS_PATH}']))
    except (_GitError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('groups'), list) else None


def _kinds(repo, ref, paths):
    """{path: class} by the list of ref; None for a path without a class or with two (public_export.classes calls that private too). No usable list: None."""
    owners = _owners(repo, ref)
    try:
        groups = [dict(g, **{'class': 'held' if g['class'] == 'private' else g['class']}) for g in owners['groups']]
        return {p: None if kind == 'private' else kind for p, kind in public_export.classes({'groups': groups}, paths).items()}
    except (KeyError, TypeError, ValueError, re.error):
        return None


def only_private(repo, base):
    """Does this branch change files, and none that the public tree holds, before or after? No readable list of classes: True."""
    names = _paths(repo, ['diff', '--name-only', '%s...HEAD' % base])
    return bool(names) and all(len(private_paths(repo, ref, names)) == len(names) for ref in (base, 'HEAD'))


def _judge(repo, base, sha, names, every):
    """May the public part of this change be pushed? -> (reason why not or '', the changed paths that are public). every = all paths of sha."""
    fork = _git(repo, ['merge-base', base, sha]).strip()
    old, new = (_kinds(repo, ref, every.union(names)) for ref in (fork, sha))
    if old is None or new is None or any((new if p in every else old)[p] is None for p in names):
        return 'unclassified', []
    if REPLACED.intersection(names):
        return 'replaced', []
    was, now = ({p for p, kind in kinds.items() if public_export.PUBLIC.match(kind or '')} for kinds in (old, new))
    if names and not (was | now).intersection(names):
        return 'private', []
    if every & now - was - REPLACED:                # public only by this card's own change to the classes
        return 'classes', []
    if not was.issuperset(names):                   # does the content of a private file go on in a public one? (-B: also in one that was there before)
        rows = iter(_git(repo, ['diff', '--name-status', '-z', '-B', '-M', '-C', '%s...HEAD' % base]).split('\0'))
        for status in rows:
            source = next(rows, '')
            if status[:1] in ('R', 'C') and next(rows, '') in now and source not in was:
                return 'moved', []
    return '', [p for p in names if p in now]


def private_paths(repo, ref, paths):
    """Those of the paths whose content the public tree of ref leaves out. No readable list of classes: all of them."""
    kinds = public_export.classes(_owners(repo, ref) or {'groups': []}, paths)
    return [p for p in paths if p in REPLACED or not public_export.PUBLIC.match(kinds[p])]


def _loose_secret(repo, paths, tracked):
    for path in paths:
        if path in tracked:
            continue
        dest = os.path.join(repo, path)
        if not os.path.isfile(dest) or os.path.islink(dest):
            continue
        try:
            with open(dest, encoding='utf-8', errors='replace') as handle:
                text = handle.read()
        except OSError:
            return True
        if secretscan.scan_text(path, text):
            return True
    return False


def _url(repo, remote):
    if not isinstance(remote, str) or not _REMOTE.fullmatch(remote):
        return ''
    try:
        url = _git(repo, ['remote', 'get-url', '--', remote]).strip()
    except _GitError:
        return ''
    if not url or url.startswith('-') or '\n' in url or '\r' in url:
        return ''
    return url


def _fill(repo, tree):
    files = dict(tree)
    files[WORKFLOW_PATH] = ('100644', WORKFLOW.encode())
    for rel, (mode, data) in files.items():
        dest = _inside(repo, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, 'wb') as handle:
            handle.write(data)
        os.chmod(dest, 0o755 if mode == '100755' else 0o644)


def _publish(tree, branch, url, when):
    root = tempfile.mkdtemp(prefix='avalon-ci-')
    try:
        tpl, repo = os.path.join(root, 'tpl'), os.path.join(root, 'repo')
        os.makedirs(tpl)
        os.makedirs(repo)
        _git(repo, ['init', '-q', '--template=' + tpl, '-b', branch])
        for key, val in (('user.name', public_export.IDENTITY[0]), ('user.email', public_export.IDENTITY[1]),
                         ('commit.gpgsign', 'false'), ('core.filemode', 'true')):
            _git(repo, ['config', key, val])
        _fill(repo, tree)
        _git(repo, ['add', '-A'])
        extra = {'GIT_AUTHOR_DATE': when, 'GIT_COMMITTER_DATE': when} if when else None
        _git(repo, ['commit', '-q', '-m', 'Public tree %s %s' % (branch, uuid.uuid4().hex)], extra)    # a new commit each time, as in push_full
        _send(repo, url, 'HEAD', branch)
        return _git(repo, ['rev-parse', 'HEAD']).strip()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _own_workflow(repo, base):
    """Does the branch change anything under .github/? GitHub runs the workflow of the pushed commit: such a branch would check
    itself, with rights it gives itself. The test step runs it on the host instead (reason 'workflow')."""
    names = _lines(repo, ['diff', '--name-only', '--no-renames', base + '...HEAD'])
    return any(p.strip('"').startswith('.github/') for p in names)


def _text(tree):
    return b'\0'.join(part for p, (_, data) in tree.items() for part in (p.encode(), data))


def _mentions_private_path(repo, base, tree, paths, added):
    """Does the tree name one of the private paths, other than those that the public tree of base names already? A path in added always counts.
    Any match in tree counts, but base must name the path itself: tests/a.py is not known from other/tests/a.py. ExportError: base cannot be read."""
    try:
        known = _text(public_export.public_tree(repo, base))        # always, also when no name is found: a base that cannot be read stops the push
    except (KeyError, TypeError, AttributeError, re.error) as e:       # its list of classes has another shape
        raise public_export.ExportError('cannot read the public tree of the base') from e
    text = _text(tree)
    named = {p for p in paths if p.encode() in text}
    if named & added:
        return True
    return not all(re.search(rb'(?<![\w.-])(?<![\w-]/)' + re.escape(p.encode()) + rb'(?![\w/-]|\.\w)', known) for p in named)


def check(repo, base):
    """All checks before a push of the public tree; nothing leaves this machine. -> (reason why not or '', the public tree)."""
    if not isinstance(base, str) or not _BASE.fullmatch(base):
        return 'diff', {}
    try:
        if _own_workflow(repo, base):
            return 'workflow', {}
        sha = _git(repo, ['rev-parse', 'HEAD']).strip()
        committed = _paths(repo, ['diff', '--name-only', '%s...HEAD' % base])
        added = set(_paths(repo, ['diff', '--name-only', '--diff-filter=A', '%s...HEAD' % base]))
        work = _paths(repo, ['diff', '--name-only'])
        staged = _paths(repo, ['diff', '--cached', '--name-only'])
        loose = _paths(repo, ['ls-files', '--others', '--exclude-standard'])
        every = set(_paths(repo, ['ls-tree', '-r', '--name-only', sha]))
        why, names = _judge(repo, base, sha, list(dict.fromkeys([*committed, *work, *staged, *loose])), every)
        if why:
            return why, {}
        diff = '\n'.join(_git(repo, ['diff', *what, '--', *names], {'GIT_LITERAL_PATHSPECS': '1'})
                         for what in (['%s...HEAD' % base], [], ['--cached']) if names)
    except _GitError:
        return 'diff', {}
    if secretscan.scan_diff(diff) or _loose_secret(repo, names, every):
        return 'secretscan', {}
    try:
        tree = public_export.public_tree(repo, sha)
        priv, host = public_export.privacy_regex(), public_export.host_regex()
        bad = public_export.problems(tree, priv, host)
        if bad:
            return 'secretscan' if any('secretscan' in item for item in bad) else 'refused', {}
        if secretscan.scan_text(WORKFLOW_PATH, WORKFLOW) or priv.search(WORKFLOW) or host.search(WORKFLOW):
            return 'secretscan', {}
        if _mentions_private_path(repo, base, tree, set(private_paths(repo, sha, committed)) - tree.keys(), added):
            return 'private path', {}
    except (public_export.ExportError, OSError, ValueError):      # for example no list of private words: nothing was found, nothing was checked
        return 'unchecked', {}
    return ('dirty', {}) if work or staged or loose else ('', tree)


def push(repo, card, remote=None, base='main', now=None):
    """Push the public tree as FULL_PREFIX + id, only when all checks passed and the remote has a name and an address. The date of the
    commit is the time of the push (sweep reads it). Returns {'pushed', 'next', 'reason', ...}."""
    branch = FULL_PREFIX + card if isinstance(card, str) and _REF.fullmatch(card) else ''
    why, tree = check(repo, base) if branch else ('diff', {})
    if why:
        return _no(why)
    if not isinstance(remote, str) or not remote.strip():
        return _no('no remote', False)
    url = _url(repo, remote.strip())
    if not url:
        return _no('no remote')
    try:
        pushed = _publish(tree, branch, url, '@%d +0000' % (now or time.time()))
    except _GitError:
        return _no('push')
    return {'pushed': True, 'next': False, 'reason': '', 'branch': branch,
            'remote': remote.strip(), 'sha': pushed}


def _merged(repo, base):
    """Tree of HEAD merged with base, and its parents. On a conflict the tree of HEAD, which is what tests on this machine would see."""
    head, tip = (_git(repo, ['rev-parse', '--verify', ref + '^{commit}']).strip() for ref in ('HEAD', base))
    if _git(repo, ['merge-base', head, tip]).strip() != tip:
        try:
            return _git(repo, ['merge-tree', '--write-tree', tip, head]).split()[0], [head, tip]
        except _GitError:
            pass
    return head + '^{tree}', [head]


def push_full(repo, card, remote, base, is_private):
    """Push the whole branch as FULL_PREFIX + id. First scan the diff and every commit, then ask is_private(address): anything but True = no push.
    Always a new commit, so that no card, and no second push of one, reads the run of another."""
    name = FULL_PREFIX + card if isinstance(card, str) else ''
    if not _REF.fullmatch(name) or not isinstance(base, str) or not _BASE.fullmatch(base):
        return _no('diff')
    try:
        new = _paths(repo, ['ls-files', '--others', '--exclude-standard'])       # what tools leave behind is not committed and not pushed
        if _git(repo, ['status', '--porcelain', '--untracked-files=no']).strip() or not all(map(test_sandbox.leftover, new)):
            return _no('dirty')
        if _own_workflow(repo, base):
            return _no('workflow')
        added = _lines(repo, ['diff', '--name-only', '--diff-filter=d', base + '...HEAD'])
        log = _git(repo, ['log', '-p', '--format=commit %H', base + '..HEAD'])
        if (secretscan.scan_diff(_git(repo, ['diff', base + '...HEAD'])) or secretscan.scan_range(log, (set(), set()))
                or any(secretscan.scan_text(path, '') for path in added)):
            return _no('secretscan')
        tree, parents = _merged(repo, base)
        who = ['-c', 'user.name=' + public_export.IDENTITY[0], '-c', 'user.email=' + public_export.IDENTITY[1]]
        sha = _git(repo, [*who, 'commit-tree', tree, *(a for p in parents for a in ('-p', p)),
                          '-m', 'CI run %s %s' % (card, uuid.uuid4().hex)]).strip()
    except _GitError:
        return _no('diff')
    url = _url(repo, remote.strip()) if isinstance(remote, str) else ''
    if not url:
        return _no('no remote')
    if is_private(url) is not True:
        return _no('not private')
    try:
        _send(repo, url, sha, name)
    except _GitError:
        return _no('push')
    return {'pushed': True, 'next': False, 'reason': '', 'branch': name, 'remote': remote.strip(), 'sha': sha}


def _has_branch(repo, url, name):
    try:
        text = _git(repo, ['ls-remote', '--heads', url, 'refs/heads/' + name])
    except _GitError:
        return False
    return 'refs/heads/' + name in text.split()


def delete(repo, remote, branch):
    """Delete the temporary branch at the remote. False when it was not there or could not be deleted."""
    name = branch if isinstance(branch, str) and _REF.fullmatch(branch) else ''
    url = _url(repo, remote) if name else ''
    if not url or not _has_branch(repo, url, name):
        return False
    try:
        _send(repo, url, '', name)
    except _GitError:
        return False
    return not _has_branch(repo, url, name)


def unreleased(repo, remote):
    """Commits of HEAD that no public release holds. The last release counts once the remote has it; the export's checkout is only read."""
    args, checkout = ['rev-list', 'HEAD'], public_export.checkout_path()
    with contextlib.suppress(OSError, _GitError), open(os.path.join(checkout, '.git', public_export.STATE_FILE)) as handle:
        if _git(checkout, ['rev-parse', 'HEAD']).strip() in _git(repo, ['ls-remote', _url(repo, remote)]).split():
            args.append('^' + handle.read().strip())
    return set(_lines(repo, args))           # no release or no answer: all of them


def sweep(repo, remote, now, age=86400):
    """Delete the temporary branches at the remote whose commit, made at the push, is older than age. -> their names, None = no answer."""
    url, refs, root = _url(repo, remote), 'refs/heads/%s*' % FULL_PREFIX, tempfile.mkdtemp(prefix='avalon-ci-')
    try:
        if not _lines(repo, ['ls-remote', '--heads', url, refs]):
            return []
        _git(root, ['init', '-q', '--bare', '--template='])
        _git(root, ['fetch', '-q', '--no-tags', '--depth=1', '--filter=tree:0', url, '+%s:%s' % (refs, refs)])      # the commits only
        rows = _lines(root, ['for-each-ref', '--format=%(committerdate:unix) %(refname:strip=2)', refs])
        return [name for at, name in map(str.split, rows) if now - int(at) > age and delete(repo, remote, name)]
    except _GitError:
        return None
    finally:
        shutil.rmtree(root, ignore_errors=True)

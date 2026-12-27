"""Temporary branches for CI with the public tree. Before each push: a real git diff --name-only against the public classes, and secretscan on the
diff.

Classes come from file-owners (core, plugin:*, docs-public, as in public_export.PUBLIC), read at the fork point: a card must not be able to
declare a private path public in the same diff. engine-files.json would not do, because it has no tests.
A private path, a hit in the diff, or a problem in the public tree: no push, and the caller takes the next runner. The same without a public
remote.
If all is clean, also the folder, and the remote has a name and an address, the public tree and a workflow are pushed.
The branch has the id of the card. The workflow exists only there (no permissions; a newer run cancels the old one), not in the source repository.
The test step pushes only when 'ci' is one of its runners and the diff has no private file.

With ci_tree: full, push_full is used: the whole branch, with main merged in, goes to a private repository and runs that repository's workflow.
"""
import json, os, re, shutil, subprocess, tempfile, uuid

import public_export
import secretscan
import wt_git

WORKFLOW_PATH = '.github/workflows/ci.yml'
WORKFLOW = """\
name: ci
on: [push, pull_request]
permissions: {}
concurrency:
  group: ${{ github.head_ref || github.ref_name || github.run_id }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: tests/run.sh
"""

FULL_PREFIX = 'avalon-ci-'      # must fit the branch pattern in .github/workflows/ci.yml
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


def _git(repo, args, extra=None):
    try:
        got = wt_git.run(repo, *args, text=False, env=_env(extra), timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise _GitError('git failed')
    if got.returncode:
        raise _GitError('git failed')
    return got.stdout.decode('utf-8', 'replace')


def _lines(repo, args):
    return [p for p in _git(repo, args).splitlines() if p]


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
        data = json.loads(_git(repo, ['cat-file', 'blob', '%s:orchestration/file-owners.json' % ref]))
    except (_GitError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('groups'), list) else None


def _private(repo, base, sha, paths):
    if not paths:
        return False
    owners = _owners(repo, base) or _owners(repo, sha)
    if not owners:
        return True
    try:
        kinds = public_export.classes(owners, paths)
    except (KeyError, TypeError, ValueError):
        return True
    return any(not public_export.PUBLIC.match(kinds.get(p, 'private') or '') for p in paths)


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
        _git(repo, ['commit', '-q', '-m', 'Public tree ' + branch], extra)
        _git(repo, ['push', '--quiet', url, 'HEAD:refs/heads/' + branch])
        return _git(repo, ['rev-parse', 'HEAD']).strip()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _own_workflow(repo, base):
    """Does the branch change anything under .github/? GitHub runs the workflow of the pushed commit: such a branch would check
    itself, with rights it gives itself. The test step runs it on the host instead (reason 'workflow')."""
    names = _lines(repo, ['diff', '--name-only', '--no-renames', base + '...HEAD'])
    return any(p.strip('"').startswith('.github/') for p in names)


def push(repo, card, remote=None, base='main'):
    """Push only when all checks passed and the remote has a name and an address. Returns {'pushed', 'next', 'reason', ...}."""
    branch = card if isinstance(card, str) and _REF.fullmatch(card) else ''
    if not branch or not isinstance(base, str) or not _BASE.fullmatch(base):
        return _no('diff')
    try:
        if _own_workflow(repo, base):
            return _no('workflow')
        sha = _git(repo, ['rev-parse', 'HEAD']).strip()
        committed = _lines(repo, ['diff', '--name-only', '%s...HEAD' % base])
        work = _lines(repo, ['diff', '--name-only'])
        staged = _lines(repo, ['diff', '--cached', '--name-only'])
        loose = _lines(repo, ['ls-files', '--others', '--exclude-standard'])
        diff = '\n'.join((
            _git(repo, ['diff', '%s...HEAD' % base]),
            _git(repo, ['diff']),
            _git(repo, ['diff', '--cached']),
        ))
        tracked = set(_lines(repo, ['ls-tree', '-r', '--name-only', 'HEAD']))
    except _GitError:
        return _no('diff')
    names = list(dict.fromkeys([*committed, *work, *staged, *loose]))
    if _private(repo, base, sha, names):
        return _no('private')
    if secretscan.scan_diff(diff) or _loose_secret(repo, names, tracked):
        return _no('secretscan')
    try:
        tree = public_export.public_tree(repo, sha)
        priv, host = public_export.privacy_regex(), public_export.host_regex()
        bad = public_export.problems(tree, priv, host)
        if bad:
            return _no('secretscan' if any('secretscan' in item for item in bad) else 'refused')
        if secretscan.scan_text(WORKFLOW_PATH, WORKFLOW) or priv.search(WORKFLOW) or host.search(WORKFLOW):
            return _no('secretscan')
    except (public_export.ExportError, OSError, ValueError):
        return _no('refused')
    if work or staged or loose:
        return _no('dirty')
    if not isinstance(remote, str) or not remote.strip():
        return _no('no remote', False)
    url = _url(repo, remote.strip())
    if not url:
        return _no('no remote')
    try:
        when = _git(repo, ['log', '-1', '--format=%cI', sha]).strip()
        pushed = _publish(tree, branch, url, when)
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
        if _git(repo, ['status', '--porcelain']).strip():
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
        _git(repo, ['push', '--quiet', '--force', url, '%s:refs/heads/%s' % (sha, name)])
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
        _git(repo, ['push', '--quiet', url, ':refs/heads/' + name])
    except _GitError:
        return False
    return not _has_branch(repo, url, name)

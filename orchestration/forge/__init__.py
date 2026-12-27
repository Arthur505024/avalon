"""Adapters for platforms such as GitHub: once a branch is pushed, ask about review request, CI, comments, and whether it was merged.
Four abilities; None = this adapter does not have it, and the caller (quest_runner) uses plain git instead.
Running tests on other machines does not belong here: that is another interface.
git = a function git(*args) of the caller -> stdout, or None on failure. An adapter never looks for a repository itself."""

CAPABILITIES = ('open_review_request', 'ci_status', 'review_comments', 'landed_state')


class Adapter:
    """Interface of an adapter. A subclass implements what its platform really has; the rest returns None."""
    name = 'base'

    def open_review_request(self, git, remote, branch, target, title, body):
        """Open a review request (PR / MR): {'url': ...} or None."""
        return None

    def ci_status(self, git, remote, branch, sha):
        """CI state of this commit: {'state': 'pending'|'success'|'failure', 'url': ...} or None."""
        return None

    def review_comments(self, git, remote, branch):
        """Review comments: [{'author', 'body', 'path', 'line'}] or None."""
        return None

    def landed_state(self, git, remote, branch, target, pushed, target_before):
        """Is the pushed branch in the target? Same result as git_landed_state."""
        return None


def _rev(git, ref):
    out = git('rev-parse', '--verify', '-q', ref)
    return out.strip() if out else None


def git_landed_state(git, remote, branch, target, pushed, target_before):
    """The same with plain git, after fetch --prune: {'state': ..., 'sha': ...}.
    landed   = pushed is an ancestor of <remote>/<target> (merge or fast-forward)
    squashed = branch deleted, and the target has moved since the push: probably a squash merge (git cannot prove it)
    deleted  = branch deleted, target unchanged: closed without a merge
    updated  = the branch has new commits (sha = its head)
    waiting  = none of these"""
    tgt = _rev(git, f'refs/remotes/{remote}/{target}')
    if tgt and git('merge-base', '--is-ancestor', pushed, tgt) is not None:
        return {'state': 'landed', 'sha': tgt}
    head = _rev(git, f'refs/remotes/{remote}/{branch}')
    if head is None:
        return {'state': 'squashed' if tgt and tgt != target_before else 'deleted', 'sha': tgt}
    if head != pushed:
        return {'state': 'updated', 'sha': head}
    return {'state': 'waiting', 'sha': head}


class NoneAdapter(Adapter):
    """'none': no platform, plain git only."""
    name = 'none'

    def landed_state(self, git, remote, branch, target, pushed, target_before):
        return git_landed_state(git, remote, branch, target, pushed, target_before)


ADAPTERS = {'none': NoneAdapter}
FALLBACK = {'landed_state': git_landed_state}     # plain git version of an ability


def get(name):
    """Adapter by name; 'none' for an unknown platform or one that is not written yet."""
    return ADAPTERS.get(name or 'none', NoneAdapter)()


def call(adapter, cap, *args):
    """Ask the adapter; if it returns None, use the plain git version, if there is one."""
    out = getattr(adapter, cap)(*args)
    if out is None and cap in FALLBACK:
        out = FALLBACK[cap](*args)
    return out

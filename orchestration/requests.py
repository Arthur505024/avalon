#!/usr/bin/env python3
"""Record authorized requests in the QUEST Backlog."""
import argparse
from contextlib import contextmanager
import fcntl
import fnmatch
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
import tempfile
import time

import brief as briefs
import nightly
import owner_wait
import paths
import post_merge as _pm
import review_findings


def valid_id(v):
    return isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', v) is not None


def _reject_links(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError(f'Symlink refused: {path}')


@contextmanager
def _lock(path, mode=0o600, block=True):
    """block=False: a lock that somebody holds raises BlockingIOError at once."""
    _reject_links(path)
    flags = os.O_RDWR | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, mode)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
        created = False
    with os.fdopen(fd, 'r+') as f:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
        if created or mode == 0o600:
            os.fchmod(f.fileno(), mode)
        yield


def _read(path, default=None):
    _reject_links(path)
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _write(path, record, mode=0o600):
    _reject_links(path)
    f = tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf-8')
    tmp = Path(f.name)
    try:
        with f:
            os.fchmod(f.fileno(), mode)
            json.dump(record, f, ensure_ascii=False, indent=1)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _state(state_dir):
    path = Path(state_dir or os.environ.get('AVALON_REQUESTS_DIR') or Path(paths.STATE) / 'requests').absolute()
    _reject_links(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _path(request_id, state_dir):
    if not valid_id(request_id):
        raise ValueError('Invalid request ID')
    return _state(state_dir) / f'{request_id}.json'


def _backlog(path, record, existing, block=True, grows_from=None):
    """grows_from = the card whose goal and milestone the new one gets. They are read under the lock, which a new order of the milestones holds too:
    a position read earlier could be that of another milestone by now."""
    path = Path(path).absolute()
    # Stable ID lets a submission recover if interrupted between the two atomic writes.
    tid = hashlib.sha256(('request:' + record['request_id']).encode()).hexdigest()[:16]
    with _lock(Path(f'{path}.lock'), mode=0o640, block=block):
        data = _read(path, {'tasks': []})
        tasks = data['tasks']
        if existing and any(t['id'] == existing for t in tasks):
            return existing
        if grows_from:
            goal, milestone = _live_goal(next((t for t in tasks if t.get('id') == grows_from.get('id')), grows_from))
            record.update({k: v for k, v in (('goal', goal), ('milestone', milestone)) if v is not None})
        if not any(t['id'] == tid for t in tasks):
            fields = '\n'.join(f'{k}: {record[k]}' for k in ('origin', 'region', 'reply_to'))
            tasks.append(dict(id=tid, title=record['title'], note=f'{record["note"]}\n\n{fields}',
                              agent=record['region'], status='todo', run_as=None, kind=record.get('kind') or 'write',
                              added=int(time.time()), added_by=f'counter:{record["origin"]}', source='api' if record.get('api') else 'request',
                              priority=record['priority'], grade=record['grade'], contract=record['contract'],
                              **{k: record[k] for k in ('brief', 'api', 'project', 'followup_of') if record.get(k)},
                              **{k: record[k] for k in ('goal', 'milestone') if record.get(k) is not None},
                              **({'after': list(record['after'])} if record.get('after') else {})))
            try:
                mode = path.stat().st_mode & 0o777
            except FileNotFoundError:
                mode = 0o640
            _write(path, data, mode)
    return tid


def _queue(path, record):
    record.update(status='queued', retryable=False)
    record.pop('defer_reason', None)
    _write(path, record)
    return record


# Never opened through the API, whatever the token says (POST /api/v1/quests, and the runner's scope step for source=api quests):
# engine guards, policies, settings, secrets, CI config (steps/ = the runner's split-out step modules). Whole paths, plus any path segment with one of these names.
API_NEVER = tuple('orchestration/' + f for f in ('policy.json', 'engine-files.json', 'heal.py', 'hooks', 'rules', 'schemas', 'deploy_guard.py', 'direct_guard.py',
                  'secretscan.py', 'secretscan-allow.txt', 'quest_runner.py', 'steps', 'requests.py', 'paths.py', 'paths_host.py', 'scheduler.py', 'goals_files.py')) + (
                  'hub-web/access.py', 'hub-web/server.py', 'hub-web/avalon/edition.py', 'hub-web/avalon/api_tokens.py', 'hub-web/avalon/api_v1.py',
                  'skills/dispatch/claude_sandbox.py', 'skills/dispatch/sandboxes.py')
# Only the file itself: a card may still ask for the whole tests/ folder of any project, and the changed files are checked against this list again
API_NEVER_FILES = ('tests/run.sh', 'install.sh')
API_NEVER_NAMES = ('.env*', '.git', '.github', '.gitlab-ci.yml', '.claude', 'policies', 'settings', 'AGENTS*.md', 'CLAUDE.md', 'GEMINI.md',
                   '*secret*', '*credential*', '*.pem', '*.key',
                   '.husky', '.githooks', '.lefthook*', 'lefthook.y*ml', 'lefthook.toml', 'lefthook.json*', 'lefthook-local.*', '.pre-commit-config.y*ml')     # git hooks


def api_never(p):
    p = p.strip('/').casefold()              # macOS and Windows disks open Policy.json when asked for policy.json
    return p in API_NEVER_FILES or any(p == f or p.startswith(f + '/') or f.startswith(p + '/') for f in map(str.casefold, API_NEVER)) or any(
        fnmatch.fnmatchcase(x, name.casefold()) for x in p.split('/') for name in API_NEVER_NAMES)


def never_rule(t):
    """The three lists of api_never in words, for a prompt; t = the prompts of a language (language.prompts)."""
    return t['goal_never'].format(paths=', '.join(API_NEVER), files=', '.join(API_NEVER_FILES), names=', '.join(API_NEVER_NAMES))


BRIEF_HINT = 'Plain words for the owner in the interface language: no code or file names (those go in contract.allowed_paths); steps 3-5 short lines.'


def work_line(project=None):
    """A line for prompts: the language for contracts, comments, commit messages and project documents."""
    import projects
    name = {'en': 'English', 'zh-TW': 'Traditional Chinese', 'zh-CN': 'Simplified Chinese', 'ja': 'Japanese'}[projects.work_language(project)]
    return f'Write contracts, code comments, commit messages and project docs in {name}.'

# The one list of fields a new card may carry: CLI submit, POST /api/v1/quests (hub-web/avalon/api_v1.py) and avalon plan/apply read it.
# name -> (JSON type, who may set it). 'owner' fields are refused through the API (422). A field added here is accepted everywhere,
# stored in the card's contract by submit(), and gets a --flag on the CLI (str/int types); no other edit needed.
CARD_FIELDS = {'request_id': ('str', 'any'), 'title': ('str', 'any'), 'note': ('str', 'any'), 'brief': ('object', 'any'),
               'priority': ('str', 'any'), 'grade': ('str', 'any'), 'project': ('str', 'any'), 'goal': ('str', 'any'),
               'milestone': ('int', 'any'), 'contract': ('object', 'any')}
CONTRACT_FIELDS = {'done_when': ('str', 'any'), 'allowed_paths': ('list', 'any'), 'verify': ('str', 'any'), 'max_diff_lines': ('int', 'any'),
                   'crew': ('list', 'any'), 'crew_by': ('str', 'any'), 'wide_scope_why': ('str', 'any'),
                   'verify_timeout_s': ('int', 'any'), 'verify_timeout_why': ('str', 'any'),
                   'confirm_before_deploy': ('bool', 'owner'), 'post_merge': ('list', 'owner'), 'live_checks': ('list', 'owner'),
                   'removes_tests': ('list', 'owner')}
CLI_HELP = {'goal': 'goal id this card works toward', 'milestone': "position of the goal's milestone, from 0; needs --goal"}
_JSON = {'str': (str,), 'int': (int,), 'bool': (bool,), 'list': (list,), 'object': (dict,)}


def type_ok(kind, value):
    return isinstance(value, _JSON[kind]) and not (kind == 'int' and isinstance(value, bool))


def _goal_problems(goal, milestone, e):
    """goal = id, milestone = its position from 0. Neither = the card belongs to no goal."""
    if goal is None:
        return [] if milestone is None else [e('milestone', 'milestone needs goal', 'add --goal, or leave --milestone out')]
    import goals
    miles = goals.miles_or_none(goal)
    if miles is None:
        return [e('goal', f'unknown goal {goal!r}', 'use the id of an existing goal (its folder name)')]
    if milestone is not None and (not isinstance(milestone, int) or isinstance(milestone, bool) or not 0 <= milestone < len(miles)):
        return [e('milestone', f'goal {goal} has no milestone {milestone!r}',
                  f'use 0 to {len(miles) - 1} (position, counted from 0)' if miles else 'the goal has no milestones yet; leave it out')]
    return []


def after_problems(after, backlog_path=None):
    """after = ids of the cards this one waits for; each must be in the work list. None = not given."""
    e = {'path': 'after', 'hint': 'use full ids of existing Backlog cards'}
    if after is None:
        return []
    if not isinstance(after, list) or not all(valid_id(a) for a in after):
        return [dict(e, message='must be a list of card ids')]
    ids = {t.get('id') for t in (_read(Path(backlog_path or nightly.BACKLOG).absolute(), {'tasks': []}) or {}).get('tasks', [])}
    return [dict(e, message=f'no backlog card {a}') for a in after if a not in ids]


CARD_KINDS = ('write', 'research', 'review', 'chore')   # and the kinds in pipelines.PIPELINES (change, report, plan, ...)


def kind_problems(kind):
    """kind of a card; None = write. An unknown one is refused, so that no card goes into the wrong pipeline."""
    import pipelines
    known = sorted({*CARD_KINDS, *pipelines.PIPELINES})
    return [] if kind is None or kind in known else [{'path': 'kind', 'message': f'unknown card kind {kind!r}',
                                                       'hint': 'use one of ' + ', '.join(known)}]


WIDE_SCOPE_FILES = 10     # a directory scope holding more tracked files than this needs wide_scope_why (docs/contract-admission.md)
PACKAGE_FILES = 20        # ...except a Python package (tracked __init__.py), one import unit, up to this many
REPO = str(Path(__file__).resolve().parents[1])


def _tracked(root):
    import subprocess
    try:
        r = subprocess.run(['git', '-C', root, 'ls-files'], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.split('\n') if r.returncode == 0 else None


def _recent(root, d):
    import subprocess
    try:
        out = subprocess.run(['git', '-C', root, 'log', '-n', '200', '--name-only', '--format=', '--', d],
                             capture_output=True, text=True, timeout=30).stdout.split('\n')
    except (OSError, subprocess.SubprocessError):
        return []
    return list(dict.fromkeys(f for f in out if f))


def _likely(root, d, under, text):
    """5 files under d: names that share a word with the title / done_when first, then the most recently changed."""
    words = {w for w in re.findall(r'[a-z0-9]{3,}', (text or '').lower())}
    named = [f for f in under if words & set(re.findall(r'[a-z0-9]{3,}', posixpath.basename(f).lower()))]
    return list(dict.fromkeys(named + [f for f in _recent(root, d) if f in under] + under))[:5]


def _would_wait_for(allowed_paths, backlog_path, files):
    """Running or queued cards whose declared scope overlaps, by the scheduler's own overlap function (information only)."""
    import scheduler
    out = []
    for t in (_read(Path(backlog_path or nightly.BACKLOG).absolute(), {'tasks': []}) or {}).get('tasks', []):
        theirs = (t.get('contract') or {}).get('allowed_paths')
        if t.get('status', 'todo') not in ('todo', 'running') or t.get('closed_as') or not theirs:
            continue
        hits = [h for h in scheduler.overlap(allowed_paths, theirs, files) if not scheduler._soft(h, list(scheduler.SOFT_OVERLAP), files)]
        if hits:
            out.append({'id': t.get('id'), 'title': t.get('title'), 'status': t.get('status', 'todo'), 'on': hits[:3]})
    return out


def _wide(d, under):
    """True when a directory scope is too wide: more than WIDE_SCOPE_FILES tracked files, or PACKAGE_FILES for a Python package."""
    return len(under) > (PACKAGE_FILES if f'{d}/__init__.py' in under else WIDE_SCOPE_FILES)


def admission(allowed_paths, title='', done_when='', wide_scope_why=None, root=None, backlog_path=None, extras=True):
    """Content checks on a contract's scope: {problems, related_tests, would_wait_for, warnings}. See docs/contract-admission.md."""
    root = root or REPO
    res = {'problems': [], 'related_tests': [], 'would_wait_for': [], 'warnings': []}
    tracked = _tracked(root)
    if tracked is None:
        res['warnings'].append(f'content checks skipped: {root} is not a readable git repo')
        return res
    files, why = set(tracked) - {''}, (wide_scope_why or '').strip() if isinstance(wide_scope_why, str) else ''
    if wide_scope_why is not None and (not why or '\n' in why):
        res['problems'].append({'path': 'contract.wide_scope_why', 'message': 'must be one non-empty line', 'hint': 'say why the card needs the whole directory'})
    for p in allowed_paths:
        d = p.rstrip('/')
        under = sorted(f for f in files if f.startswith(d + '/'))
        if _wide(d, under) and not why:
            res['problems'].append({'path': 'contract.allowed_paths', 'message': f'{p} is a whole directory with {len(under)} tracked files',
                                    'hint': f'list the files instead (likely: {", ".join(_likely(root, d, under, f"{title} {done_when}"))}), '
                                            'or add wide_scope_why (one line)'})
        elif d not in files and not under and not os.path.isdir(os.path.join(root, posixpath.dirname(d) or '.')):
            res['problems'].append({'path': 'contract.allowed_paths', 'message': f'{p}: not a tracked file and {posixpath.dirname(d)}/ does not exist',
                                    'hint': 'probable typo; new files are fine in an existing directory'})
    if not extras:                              # refusals only (problems()): skip the import map and the overlap preview
        return res
    import test_select
    try:                                    # tests that import it directly, and tests of the named files that are not Python
        res['related_tests'] = test_select.related(allowed_paths, root)
    except Exception as exc:  # noqa: BLE001 - the map is help, not a gate
        res['warnings'].append(f'related tests unavailable: {exc}')
    try:
        res['would_wait_for'] = _would_wait_for(allowed_paths, backlog_path, files)
    except Exception as exc:  # noqa: BLE001 - preview only
        res['warnings'].append(f'overlap preview unavailable: {exc}')
    return res


def _paths_ok(allowed_paths):
    return isinstance(allowed_paths, list) and bool(allowed_paths) and not any(
        not isinstance(p, str) or Path(p).is_absolute() or p in ('', '.') or set(p) & set('*?[]{}\\') or '..' in Path(p).parts
        or posixpath.normpath(p) != p.rstrip('/') for p in allowed_paths)


def problems(brief=None, allowed_paths=None, crew=None, crew_by=None, post_merge=None, live_checks=None, goal=None, milestone=None,
             title='', done_when='', wide_scope_why=None, content=True, root=None, verify_timeout_s=None, verify_timeout_why=None, **_):
    """The one set of quest rules (CLI submit, POST /api/v1/quests, avalon_cli new/edit, recheck): [{path, message, hint}], empty = acceptable.
    content=False skips the scope content checks (admission) for a caller that runs admission() itself."""
    e = lambda path, msg, hint: {'path': path, 'message': msg, 'hint': hint}  # noqa: E731
    out = [e('brief.' + m.split()[0] if m.split()[0] in briefs.FIELDS else 'brief', m, BRIEF_HINT) for m in (briefs.check(brief) if brief is not None else [])]
    if allowed_paths is not None and not _paths_ok(allowed_paths):
        out.append(e('contract.allowed_paths', 'must be a non-empty list of plain relative paths (no .., no ./ or //, no * ? [ ], not the root)',
                     'Supply the QUEST scope with --allowed-path (repeat for each file or directory)'))
    if crew and not crew_by:
        out.append(e('contract.crew_by', 'crew needs crew_by (who named the model and their words)', 'leave crew out to let the rules matrix pick'))
    out += _goal_problems(goal, milestone, e)
    out += _timeout_problems(verify_timeout_s, verify_timeout_why, e)
    if content and allowed_paths is not None and _paths_ok(allowed_paths):
        # Never-list paths are refused later (the API answers 403). They still get the directory checks:
        # a wide folder or a missing parent is a validation problem, not something the 403 replaces.
        out += admission(allowed_paths, title, done_when, wide_scope_why, root, extras=False)['problems']
    extra = {k: v for k, v in (('post_merge', post_merge), ('live_checks', live_checks)) if v is not None}
    return out + [e('contract.post_merge', m, 'Use only the allowed post-merge actions.') for m in (_pm.validate(extra, check_files=False) if extra else [])]


TIMEOUT_MIN, TIMEOUT_MAX = 60, 3600


def _timeout_problems(secs, why, e):
    """Time limit for tests in a contract: verify_timeout_s, a whole number from 60 to 3600, together with one line verify_timeout_why."""
    if secs is None:
        return [e('contract.verify_timeout_why', 'verify_timeout_why without verify_timeout_s', 'drop it or add verify_timeout_s')] if why is not None else []
    out = []
    if not isinstance(secs, int) or isinstance(secs, bool) or not TIMEOUT_MIN <= secs <= TIMEOUT_MAX:
        out.append(e('contract.verify_timeout_s', f'must be a whole number of seconds from {TIMEOUT_MIN} to {TIMEOUT_MAX}',
                     'leave it out to use the project setting'))
    if not isinstance(why, str) or not why.strip() or '\n' in why.strip():
        out.append(e('contract.verify_timeout_why', 'verify_timeout_s needs verify_timeout_why: one line saying why', 'e.g. "browser tests need about 20 minutes"'))
    return out


def _refuse(errs):
    if errs:
        raise ValueError('; '.join(f'{e["path"]}: {e["message"]}. {e["hint"]}' for e in errs))


def visual_default(allowed_paths):
    """Default of confirm_before_deploy: true when the scope has pages or styles (.html / .css in hub-web/, or a whole folder there)."""
    return any(p.rstrip('/') == 'hub-web' or p.startswith('hub-web/') and (p.endswith(('.html', '.css')) or '.' not in p.rsplit('/', 1)[-1])
               for p in allowed_paths or [])


def _root(project):
    if not project:
        return REPO
    import projects
    return projects.get(project)['repo']


def _test(project):
    """The project's own test command, for a card that says nothing about checking."""
    if not project:
        return 'tests/run.sh'
    import projects
    return projects.get(project).get('test') or "the project's tests"


def submit(request_id, title, note, origin, region='hub', reply_to='', backlog_id=None,
           state_dir=None, backlog_path=None, wait=False, allowed_paths=None, done_when=None, verify=None, brief=None, removes_tests=None,
           post_merge=None, live_checks=None, confirm_before_deploy=None, goal=None, milestone=None, wide_scope_why=None, after=None, kind=None, block=True, grows_from=None, **kwargs):
    brief = briefs.localize_goal_brief(brief)   # zh-TW sentences of goal planning become interface language first
    _refuse(problems(brief=brief, goal=goal, milestone=milestone) + after_problems(after, backlog_path) + kind_problems(kind))
    path = _path(request_id, state_dir)
    with _lock(path.with_suffix('.lock'), block=block):
        record = _read(path)
        if record is not None:
            if (kwargs.get('api') or {}).get('digest') not in (None, (record.get('api') or {}).get('digest')):
                raise ValueError(f'request_id {request_id} was used with different content')
            return dict(record, deduplicated=True)
        if allowed_paths is None:               # guessed from the text: the named paths themselves, then the same content checks
            root = Path(__file__).resolve().parents[1]
            named = re.findall(r'(?<![\w./-])[\w.-]+(?:/[\w.-]+)*/?', f'{title}\n{note}')
            allowed_paths = sorted({p.rstrip('/') for p in named if ('/' in p and (root / p).exists() or (root / p).is_file()) and not p.startswith('.')})
        _refuse(problems(allowed_paths=allowed_paths or [], crew=kwargs.get('crew'), crew_by=kwargs.get('crew_by'),
                         post_merge=post_merge, live_checks=live_checks, content=False,
                         verify_timeout_s=kwargs.get('verify_timeout_s'), verify_timeout_why=kwargs.get('verify_timeout_why')))
        adm = admission(allowed_paths, title, done_when or note, wide_scope_why, _root(kwargs.get('project')), backlog_path)
        _refuse(adm.get('problems'))
        record = dict(request_id=request_id, title=title, note=note, origin=origin,
                      region=region, reply_to=reply_to, attempts=0, grade=kwargs.get('grade') or 'dev',
                      priority=kwargs.get('priority') or 'P1', contract=dict(
                          done_when=done_when or note.strip() or title, allowed_paths=allowed_paths,
                          verify=verify or f'Run {_test(kwargs.get("project"))} and verify the requested behavior.'))
        if kwargs.get('crew'):                  # a crew needs crew_by: who said it, and the words or reason
            record['contract'].update(crew=kwargs['crew'], crew_by=kwargs['crew_by'])
        record['contract']['confirm_before_deploy'] = bool(visual_default(allowed_paths) if confirm_before_deploy is None
                                                           else str(confirm_before_deploy).lower() in ('1', 'true', 'yes', 'on'))
        if removes_tests:
            record['contract']['removes_tests'] = list(removes_tests)
        if wide_scope_why:
            record['contract']['wide_scope_why'] = wide_scope_why.strip()
        if adm.get('related_tests') and not kwargs.get('api'):   # the scope step lets the card edit (not delete or skip) these;
            record['contract'].update(related_tests=adm['related_tests'], related_for=list(allowed_paths))  # API cards: never
        record['contract'].update({k: v for k, v in (('post_merge', post_merge), ('live_checks', live_checks),
                                                     ('max_diff_lines', kwargs.get('max_diff_lines'))) if v is not None})
        record['contract'].update({k: kwargs[k] for k in (*CONTRACT_FIELDS, 'private_tests')     # private_tests: not in the API (docs/settings/projects.md); any other listed field (e.g. verify_timeout_s) as given
                                   if k not in record['contract'] and k not in ('crew', 'crew_by') and kwargs.get(k) is not None})
        record.update({k: kwargs[k] for k in ('project', 'api', 'followup_of') if kwargs.get(k)})
        if brief is not None:
            record['brief'] = brief
        record.update({k: v for k, v in (('goal', goal), ('milestone', milestone)) if v is not None})
        if after:
            record['after'] = list(after)
        if kind:
            record['kind'] = kind
        record['backlog_id'] = _backlog(backlog_path or nightly.BACKLOG, record, backlog_id, block, grows_from)
        out = _queue(path, record)
        return dict(out, related_tests=adm.get('related_tests', []), would_wait_for=adm.get('would_wait_for', []), warnings=adm.get('warnings', []))


def _landing_commit(git, target, pushed, before):
    """Find the commit that introduced the pushed changes on the remote target."""
    if target == pushed:
        return pushed
    if git('merge-base', '--is-ancestor', pushed, target) is not None:
        descendants = (git('rev-list', '--first-parent', '--ancestry-path', '--reverse', f'{pushed}..{target}') or '').split()
        if descendants:
            first = descendants[0]
            parent = (git('rev-parse', f'{first}^1') or '').strip()
            if parent:
                return pushed if parent == pushed else first
        return None

    if not before or git('merge-base', '--is-ancestor', before, target) is None:
        return None
    common = (git('merge-base', pushed, target) or '').strip()
    diff = ('diff', '--raw', '--no-abbrev', '--no-renames')
    expected = common and git(*diff, common, pushed)
    if not expected:
        return None
    # A deleted branch and a changed target alone do not establish a squash merge.
    commits = (git('rev-list', '--first-parent', '--no-merges', f'{before}..{target}') or '').split()
    for sha in reversed(commits):
        parent = f'{sha}^1'
        if git(*diff, parent, sha) == expected:
            return sha
        # A clean squash can also incorporate changes to the same file on the target.
        tree = git('merge-tree', '--write-tree', '--no-messages', parent, pushed)
        if tree and tree == git('rev-parse', f'{sha}^{{tree}}'):
            return sha
    return None


def _surviving_merge(st, git, remote_target, was_rolled_back):
    sha = st.get('merge_sha')
    target = 'HEAD'
    if remote_target:
        target = (git('rev-parse', '--verify', '-q', remote_target) or '').strip()
        sha = _landing_commit(git, target, st['pushed'], st.get('target_before')) if target and st.get('pushed') else None
    if not sha or was_rolled_back(sha) or git('merge-base', '--is-ancestor', sha, target) is None:
        return None
    commits = sorted({sha, st.get('pushed')} - {None}) if remote_target else [sha]
    greps = [f'--grep=This reverts commit {commit}' for commit in commits]
    return sha if git('rev-list', '-1', *greps, target) == '' else None


def after_merge(st, now, backlog_path, git, remote_target, was_rolled_back, note, note_once):
    """Check the merge before opening cards, independently of the parent's closing status."""
    if not (sha := _surviving_merge(st, git, remote_target, was_rolled_back)):
        note_once(st, 'followup-skipped', 'merge could not be confirmed or was reverted')
        return
    tasks = _read(Path(backlog_path or nightly.BACKLOG).absolute(), {'tasks': []})['tasks']
    task = next(t for t in tasks if t.get('id') == st['id'])
    st['merge_sha'] = sha
    open_followups(st, task, now, backlog_path, note, note_once)


def _live_goal(task):
    """(goal, milestone) a follow-up of `task` inherits, also when only a milestone lists `task`; a goal or milestone that is gone is left out, so the card still opens."""
    import goals
    goal, milestone = goals.place_of(task)
    if goal is None or _goal_problems(goal, None, lambda *a: a):
        return None, None
    return goal, None if _goal_problems(goal, milestone, lambda *a: a) else milestone


def open_followups(st, task, now, backlog_path, note, note_once):
    """Merged and verified: open one card per deferred real problem (BLOCKER ... (could be a follow-up)); plain FOLLOWUPs (wording,
    docs, naming, small cleanups) only go to followups-index.jsonl for bulk review. Cards are never opened from a follow-up's
    plain findings. request_id comes from (card id, normalised finding text), so reruns and restarts never duplicate cards
    or index rows; a failed submit is only noted and never blocks or rolls back the merge."""
    ids, c = st.setdefault('followup_cards', []), task.get('contract') or {}
    parent = list(c.get('allowed_paths') or [])
    api = task.get('api') or ({'source': 'api'} if task.get('source') == 'api' else None)
    under = lambda p: any(p.strip('/') == x.strip('/') or p.startswith(x.rstrip('/') + '/') for x in parent)  # noqa: E731
    seen = set()
    for f in st.get('followups') or []:
        text = re.sub(r'^(?:FOLLOWUP|BLOCKER):\s*', '', f.get('text') or '').strip()
        normal = ' '.join(text.lower().split())
        if normal in seen:
            continue
        seen.add(normal)
        rid = 'fu-' + hashlib.sha256(f'{st["id"]}\n{normal}'.encode()).hexdigest()[:24]
        # Older findings can omit filenames next to sentence-ending periods. Recover them before choosing the scope.
        recovered = review_findings._files(re.sub(r'\.+(?=[^\w./-]|$)', '', text))
        files = dict.fromkeys([*(f.get('files') or []), *recovered])
        if not review_findings.deferred_blocker(f):        # plain FOLLOWUP (also a follow-up card's own): index row, no card
            _index_followup(st, task, rid, text, list(files), now, note_once)
            continue
        named = [p for p in files if not api or (under(p) and not api_never(p))]   # API parent: stay inside its admitted scope
        paths = named or parent
        if api and not paths:
            note_once(st, 'followup-failed', f'{text[:200]}: API parent has no admitted scope to inherit')
            continue
        try:
            title = text.replace(review_findings.COULD_BE_FOLLOWUP, '').strip()
            r = submit(rid, title[:200] or 'review follow-up', f'Review follow-up of {st["id"]} (merged at {st.get("merge_sha")}): {text}',
                       f'review follow-up of {st["id"]}', backlog_path=backlog_path, followup_of=st['id'], grade='dev',
                       priority=f.get('priority') or 'P2', project=st.get('project') or task.get('project'), api=api,
                       allowed_paths=paths, grows_from=task, wide_scope_why=None if named else c.get('wide_scope_why'))
            cid = r['backlog_id']
        except Exception as e:                                # noqa: BLE001  a card that cannot be opened does not undo the merge
            note_once(st, 'followup-failed', f'{text[:200]}: {type(e).__name__}: {str(e)[:300]}')
            continue
        if cid not in ids:
            ids.append(cid)
            note(st, 'followup-opened', f'{cid}: {text[:200]}', now)


def followups_index_path():
    """<STATE>/followups-index.jsonl (next to the requests directory, so AVALON_REQUESTS_DIR moves both)."""
    return _state(None).parent / 'followups-index.jsonl'


def _index_followup(st, task, rid, text, files, now, note_once):
    """Append one plain FOLLOWUP to the index; the same request_id is written once."""
    path = followups_index_path()
    try:
        with _lock(path.with_suffix('.lock')):
            try:
                seen = {json.loads(line).get('request_id') for line in path.read_text().splitlines() if line.strip()}
            except FileNotFoundError:
                seen = set()
            if rid in seen:
                return
            row = {'request_id': rid, 'card': st['id'], 'merge_sha': st.get('merge_sha'), 'text': text, 'files': files,
                   'date': time.strftime('%Y-%m-%d', time.localtime(now if now is not None else time.time())),
                   **({'followup_of': task['followup_of']} if task.get('followup_of') else {})}
            with open(path, 'a') as f:
                f.write(json.dumps(row, ensure_ascii=False) + '\n')
    except Exception as e:                                    # noqa: BLE001  the index never blocks the merge either
        note_once(st, 'followup-index-failed', f'{text[:200]}: {type(e).__name__}: {str(e)[:300]}')


def retry(request_id, state_dir=None, wait=False, **kwargs):
    path = _path(request_id, state_dir)
    with _lock(path.with_suffix('.lock')):
        record = _required(path)
        if record['status'] != 'deferred':
            return dict(record, deduplicated=True)
        return _queue(path, record)


def _required(path):
    record = _read(path)
    if record is None:
        raise ValueError(f'Unknown request: {path.stem}')
    return record


def finish(request_id, rc, summary=None, state_dir=None):
    path = _path(request_id, state_dir)
    with _lock(path.with_suffix('.lock')):
        record = _required(path)
        if record['status'] == 'running':
            record.update(status='done' if rc == 0 else 'failed', rc=rc, finished_at=time.time(), summary=summary)
            _write(path, record)
        return record


CLOSE_AS = ('cancelled', 'superseded', 'merged_into')


def close(backlog_id, as_, reason, into=None, backlog_path=None, runs_dir=None, now=None):
    """Close a card without doing it: status done plus closed_as / closed_reason / closed_into / closed_at."""
    if not valid_id(backlog_id) or (into is not None and not valid_id(into)):
        raise ValueError('Invalid backlog ID')
    if as_ not in CLOSE_AS:
        raise ValueError(f'--as must be one of {", ".join(CLOSE_AS)}')
    reason = (reason or '').strip()
    if len(reason.splitlines()) != 1:
        raise ValueError('Supply a plain one-line --reason')
    runs = Path(runs_dir or Path(paths.STATE) / 'quest-runs')
    runs.parent.mkdir(parents=True, exist_ok=True)
    path = Path(backlog_path or nightly.BACKLOG).absolute()
    # Match tick's lock order so a start or adoption cannot race with closing the card.
    with _lock(runs.parent / 'scheduler.lock', mode=0o640), _lock(Path(f'{path}.lock'), mode=0o640):
        if (runs / f'{backlog_id}.json').exists():
            raise ValueError(f'{backlog_id} is running; wait for it to finish or park first')
        if owner_wait.reason(str(runs.parent), backlog_id):     # merged, not live: once closed nobody could answer it, and it would hold every deploy
            raise ValueError(f'{backlog_id} is merged and waits for a confirmation; confirm it or send it back instead of closing it')
        data = _read(path, {'tasks': []})
        task = next((t for t in data['tasks'] if t.get('id') == backlog_id), None)
        if task is None:
            raise ValueError(f'Unknown backlog card: {backlog_id}')
        if task.get('status') in ('done', 'running'):
            raise ValueError(f'{backlog_id} is already {task["status"]}')
        task.update(status='done', closed_as=as_, closed_reason=reason, closed_into=into,
                    closed_at=int(time.time() if now is None else now))
        _write(path, data, path.stat().st_mode & 0o777)
    return task


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('submit', 'retry', 'status', 'list', 'finish'):
        p = commands.add_parser(command)
        if command != 'list':
            p.add_argument('request_id')
        if command in ('submit', 'retry'):
            p.add_argument('--no-launch', action='store_true')
            p.add_argument('--wait', action='store_true')
        if command == 'submit':
            p.add_argument('--allowed-path', dest='allowed_paths', action='append')
            p.add_argument('--confirm-before-deploy', choices=('true', 'false'), default=argparse.SUPPRESS,
                           help='wait for the owner before deploying (default: true when the scope has hub-web pages or styles)')
            p.add_argument('--private-tests', action='store_true', default=argparse.SUPPRESS,
                           help='never test this card on the public repository, for example the repair of a security fault')
            p.add_argument('--crew', action='append', default=argparse.SUPPRESS, help='vendor then model; needs --crew-by')
            for key in ('origin', 'region', 'reply-to', 'backlog-id', 'brief'):
                p.add_argument(f'--{key}', required=key == 'origin', default=argparse.SUPPRESS)
            for key, (kind, _) in {**CARD_FIELDS, **CONTRACT_FIELDS}.items():   # every str/int field, from the one list (e.g. --project)
                if kind in ('str', 'int') and key != 'request_id':
                    p.add_argument(f'--{key.replace("_", "-")}', type=int if kind == 'int' else str, required=key in ('title', 'note'),
                                   default=argparse.SUPPRESS, help=CLI_HELP.get(key))
        if command == 'finish':
            p.add_argument('--rc', type=int, required=True)
            p.add_argument('--summary')
    p = commands.add_parser('close')
    p.add_argument('backlog_id')
    p.add_argument('--as', dest='as_', choices=CLOSE_AS, required=True)
    p.add_argument('--reason', required=True)
    p.add_argument('--into')
    args = vars(parser.parse_args())
    command = args.pop('command')
    try:
        if command == 'list':
            result = [_required(p) for p in sorted(_state(None).glob('*.json')) if valid_id(p.stem)]
        elif command == 'status':
            result = _required(_path(args['request_id'], None))
        else:
            if 'brief' in args:
                args['brief'] = json.loads(args['brief'])
            result = {'submit': submit, 'retry': retry, 'finish': finish, 'close': close}[command](**args)
    except (OSError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

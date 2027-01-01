"""Asks GitHub Actions about one commit. The vault is read and a request sent only with vault name, workflow id and remote URL.
The secret comes from the output of the vault tool only; it is never in arguments, logs, errors or git.
GET /repos/{owner}/{repo}/actions/workflows/{id}/runs?head_sha={sha}.
Failed tests, failed steps and their last lines come from the failed jobs (only with parse). is_private: anything but a clear yes is False.
Without a token (anonymous) only a public repository answers, without logs; steps/test.py spaces those questions.
304 means unchanged, not finished, and is free in the primary rate limit. One request at a time per process. forge.get stays as it is."""
import contextlib, http.client, json, os, re, subprocess, threading, urllib.parse

import paths
from . import ci

poll_lock = threading.Lock()
_API = 'https://api.github.com'
_NAME = re.compile(r'^[A-Za-z0-9_.-]+$')
_STAMP = re.compile(r'^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?', re.M)     # time at the start of each line of an Actions log
TAIL_LINES = 30
_PREFIXES = ('https://github.com/', 'https://www.github.com/', 'ssh://git@github.com/',
             'git://github.com/', 'git@github.com:')


class PollError(Exception):
    """Asking failed. The text never contains the secret."""


def _text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ''


def _stopped(in_flight=False):
    return {'in_flight': in_flight, 'unchanged': False, 'finished': False, 'counts_primary': False}


def _etag_of(caller):
    if caller is None:
        return None
    value = caller.get('etag') if isinstance(caller, dict) else getattr(caller, 'etag', None)
    return value if isinstance(value, str) and value else None


def _keep_etag(caller, etag, secret):
    if caller is None or not isinstance(etag, str) or not etag or (secret and secret in etag):
        return
    if isinstance(caller, dict):
        caller['etag'] = etag
    else:
        caller.etag = etag


def _header(headers, name):
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return value
    return None


def _repo_url(remote):
    rest = next((remote[len(p):] for p in _PREFIXES if remote.startswith(p)), None)
    if rest is None:
        raise PollError('remote URL has no owner/repo')
    rest = rest.split('?', 1)[0].split('#', 1)[0].strip('/')
    if rest.endswith('.git'):
        rest = rest[:-4]
    owner, sep, repo = rest.partition('/')
    if not sep or '/' in repo or not _NAME.fullmatch(owner) or not _NAME.fullmatch(repo):
        raise PollError('remote URL has no owner/repo')
    return f'{_API}/repos/{owner}/{repo}'


def _runs_url(remote, workflow, sha):
    base = _repo_url(remote)
    wf = urllib.parse.quote(workflow, safe='')
    query = urllib.parse.urlencode({'head_sha': sha})
    return f'{base}/actions/workflows/{wf}/runs?{query}'


def vault_stdout(name):
    """The value is the standard output. Arguments are only the tool, get, and the name of the entry."""
    tool = os.path.join(paths.get('CORE'), 'skills', 'vault', 'vault')
    try:
        proc = subprocess.run([tool, 'get', name], capture_output=True, text=True, timeout=30)
    except Exception:
        raise PollError('vault read failed') from None
    out = proc.stdout
    if proc.returncode != 0 or not isinstance(out, str) or not out.strip():
        raise PollError('vault read failed')
    return out.strip()


def _redact(exc, secret):
    text = str(exc)
    if secret:
        text = text.replace('Bearer ' + secret, '')
        if len(secret) >= 8:
            text = text.replace(secret, '')
    return PollError(' '.join(text.split())[:180] or 'github poll failed')


def _https_get(url, headers):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise PollError('github poll needs https')
    path = parts.path + ('?' + parts.query if parts.query else '')
    conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=30)
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def _match(body, sha):
    if isinstance(body, str):
        body = body.encode()
    try:
        data = json.loads(body or b'{}')
    except (ValueError, TypeError):
        raise PollError('github response was not json')
    runs = data.get('workflow_runs') if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return None
    for run in runs:
        if isinstance(run, dict) and run.get('head_sha') == sha:
            return run
    return None


def _headers(secret, etag):
    headers = {'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + secret,
               'User-Agent': 'avalon-forge'}
    if not secret:
        del headers['Authorization']
    if etag:
        headers['If-None-Match'] = etag
    return headers


def _secret(read_vault, vault_name):
    secret = read_vault(vault_name)
    secret = secret.strip() if isinstance(secret, str) else ''
    if not secret:
        raise PollError('vault read failed')
    return secret


def _get(transport, url, headers, secret):
    try:
        got = transport(url, headers)
    except Exception as exc:
        raise _redact(exc, secret) from None
    try:
        return int(got[0]), got[1], got[2]
    except (TypeError, ValueError):
        raise PollError('github poll failed') from None


def is_private(remote, vault_name, *, transport=None, read_vault=None):
    """GET /repos/{owner}/{repo}. True only for 200, the same repository, and private = true; public, no answer or anything unclear is False."""
    try:
        url, secret = _repo_url(_text(remote)), _secret(read_vault or vault_stdout, _text(vault_name))
        status, _, body = _get(transport or _https_get, url, _headers(secret, None), secret)
        data = json.loads(body) if status == 200 else None
    except (PollError, ValueError, TypeError):
        return False
    return (isinstance(data, dict) and data.get('private') is True and data.get('visibility', 'private') == 'private'
            and str(data.get('full_name')).lower() == url[len(_API + '/repos/'):].lower())


def _last_lines(log):
    """The end of the step that failed: what stands before the runner's first '##[error]' line (that line included), from the
    end of the step's own header on."""
    lines = log.splitlines()
    end = next((i for i, line in enumerate(lines) if line.startswith('##[error]')), None)
    if end is None:
        return []
    start = next((i for i in range(end, -1, -1) if lines[i].startswith('##[endgroup]')), -1) + 1
    return [line[:300] for line in lines[max(start, end - TAIL_LINES + 1):end + 1]]


def _trace(log):
    """The first three failures of a unittest log: the FAIL / ERROR line and the end of its traceback."""
    blocks = re.findall(r'^={70}\n((?:FAIL|ERROR): .*?)(?=^={70}$|^-{70}\nRan |\Z)', log, re.M | re.S)
    return [line[:300] for b in blocks[:3] for head, *rest in [b.strip().splitlines()] for line in [head, *rest[-9:]]]


def _jobs(base, run, secret, transport):
    """The jobs of a run; None = not readable (no permission, not found, not the documented shape)."""
    status, _, body = _get(transport, f'{base}/actions/runs/{run.get("id")}/jobs', _headers(secret, None), secret)
    try:
        jobs = json.loads(body)['jobs'] if status == 200 else None
    except (ValueError, TypeError, KeyError):
        return None
    return jobs if isinstance(jobs, list) and all(isinstance(j, dict) for j in jobs) else None


def _refused(jobs):
    """A failed run in which no job ever got a runner: GitHub did not start it, so it says nothing about the code.
    GitHub's billing page: without a payment method "usage is blocked once you consume the included compute usage". It does
    not say how such a run looks, and the reason is only on a page this token cannot read. What the REST reference does say
    of a job: runner_id is null when no runner has been assigned. So the reason stays unknown (minutes, payment, outage)."""
    return jobs is not None and all('runner_id' in j and not j['runner_id'] and not j.get('steps') for j in jobs)


def _logs(base, jobs, secret, transport):
    """Logs of these jobs, one each. The redirect to another host gets no credentials. No access or no log: skipped; connection errors are raised."""
    texts = []
    for job in [j['id'] for j in jobs if 'id' in j]:
        status, headers, body = _get(transport, f'{base}/actions/jobs/{job}/logs', _headers(secret, None), secret)
        if status in (301, 302, 307, 308) and (where := _header(headers, 'location')):
            status, _, body = _get(transport, where, {'User-Agent': 'avalon-forge'}, secret)
        if status == 200:
            text = body.decode('utf-8', 'replace') if isinstance(body, bytes) else str(body)
            texts.append(_STAMP.sub('', text.replace('\r\n', '\n')))
    return texts


def _failure(base, jobs, secret, transport, parse):
    """Failed jobs -> failed_tests (names), failed_steps (names), log_tail (last lines of the first failed step),
    trace (error text of the first failed tests)."""
    jobs = [j for j in jobs or [] if j.get('conclusion') == 'failure']
    steps = [s['name'] for j in jobs for s in j.get('steps') or []
             if isinstance(s, dict) and s.get('conclusion') == 'failure' and isinstance(s.get('name'), str)]
    names, tail, trace = [], [], []
    for text in _logs(base, jobs, secret, transport) if secret else []:       # GitHub gives logs only to a signed-in reader
        names += parse(text)
        tail, trace = tail or _last_lines(text), trace or _trace(text)
    return {'failed_tests': list(dict.fromkeys(names)), 'failed_steps': steps, 'log_tail': tail, 'trace': trace}


def _with_jobs(base, run, secret, transport, parse, skips):
    """What the jobs of a finished run add to it: was it refused, why it failed, which or how many tests were skipped. A pass is still a pass
    when the log of one of its jobs cannot be read, not even at a second try: then skips gets an empty text."""
    verdict = ci.from_run(run)['verdict']
    if verdict is None or verdict == 'success' and not skips:
        return {}
    if verdict == 'success':
        for _ in range(2 if secret else 0):      # GitHub gives logs only to a signed-in reader
            with contextlib.suppress(PollError):
                jobs = _jobs(base, run, secret, transport) or []
                logs = _logs(base, jobs, secret, transport)
                if len(logs) >= sum(j.get('conclusion') == 'success' for j in jobs):
                    return {'skipped': skips('\n'.join(logs))}
        return {'skipped': skips('')}
    jobs = _jobs(base, run, secret, transport)
    if _refused(jobs):
        return {'refused': 'no_runner' if jobs else 'no_jobs'}
    return _failure(base, jobs, secret, transport, parse) if parse else {}


def _poll(caller, sha, vault_name, workflow, remote, transport, read_vault, parse, skips):
    url = _runs_url(remote, workflow, sha)
    secret = _secret(read_vault, vault_name) if vault_name else ''
    got = _get(transport, url, _headers(secret, _etag_of(caller)), secret)
    status, run, why = got[0], None, {}
    if status == 200:
        run = _match(got[2], sha)
        if why := _with_jobs(_repo_url(remote), run, secret, transport, parse, skips):
            run = dict(run, **{k: why.pop(k) for k in ('failed_tests', 'refused') if k in why})
    # Keep the etag only after the names are read: after a broken connection the next tick must get the result again, not a 304
    _keep_etag(caller, _header(got[1], 'etag'), secret)
    # 304 does not count for the primary rate limit and does not mean finished
    if status == 304:
        return {'in_flight': False, 'unchanged': True, 'finished': False, 'counts_primary': False}
    if status != 200:
        return {'in_flight': False, 'unchanged': False, 'finished': False, 'counts_primary': True}
    done = isinstance(run, dict) and run.get('status') == 'completed' and run.get('conclusion') is not None
    out = ci.from_run(run)
    out.update(why, in_flight=False, unchanged=False, finished=done, counts_primary=True)
    return out


def poll(caller, sha, vault_name=None, workflow=None, remote=None, *, transport=None, read_vault=None, parse=None, skips=None, anonymous=False):
    """skips(log text) -> `skipped`, what the logs of a passed run say of skipped tests (test_loops.skips, skipped_files); not given = not read.
    anonymous: ask without a vault name too, else nothing is read. parse(log text) -> names of failed tests; not given: no log is read. One request at a time."""
    vault_name, workflow, remote, sha = _text(vault_name), _text(workflow), _text(remote), _text(sha)
    if not ((vault_name or anonymous) and workflow and remote and sha):
        return _stopped()
    if not poll_lock.acquire(blocking=False):
        return _stopped(in_flight=True)
    try:
        return _poll(caller, sha, vault_name, workflow, remote, transport or _https_get, read_vault or vault_stdout, parse, skips)
    finally:
        poll_lock.release()

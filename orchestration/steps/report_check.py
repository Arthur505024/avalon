"""Report checker (docs/report-format.md): every {cite:...} is found in the project's references/ text, every
{num:...} is reproduced by re-running the repo script it names, and no bare number is left untied.
Pure apart from running the scripts (on the CPU test slot); never touches the network."""
import decimal, glob, json, os, re, subprocess, sys

CITE = re.compile(r'\{cite:\s*([^}]+?)\s*\}')
NUM = re.compile(r'\{num:\s*([^|}]*?)\s*(?:\|\s*([^#}]*?)\s*(?:#\s*([^}]*?)\s*)?)?\}')
BARE = re.compile(r'(?<![\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?%?(?!\w|\.\d)')   # a sentence-ending period still counts
SKIP = re.compile(r'`[^`]*`|^\s*(?:#+\s*)?\d+(?:\.\d+)*[.)]\s', re.M)   # code spans, heading / list numbering
TEXT_EXT = ('.txt', '.md', '.tex', '.rst')


def _norm(s):
    return re.sub(r'\s+', ' ', s).strip().lower()


def references_text(repo):
    """All text under <repo>/references/, whitespace-normalised and lower-cased."""
    out = []
    for p in sorted(glob.glob(os.path.join(repo, 'references', '**', '*'), recursive=True)):
        if p.endswith(TEXT_EXT) and os.path.isfile(p):
            with open(p, encoding='utf-8', errors='replace') as f:
                out.append(_norm(f.read()))
    return '\n'.join(out)


def script_values(output):
    """Values a script prints: one JSON object, or lines of `key=value` / `key: value`."""
    try:
        v = json.loads(output)
        if isinstance(v, dict):
            return {str(k): str(x) for k, x in v.items()}
    except ValueError:
        pass
    return {m.group(1): m.group(2) for m in re.finditer(r'^\s*([\w.-]+)\s*[=:]\s*(\S+)\s*$', output, re.M)}


def same_number(shown, got):
    """The script value, rounded to the precision the report shows (1e-3 -> 0.001, 0.42 -> 0.01), equals it."""
    try:
        a = decimal.Decimal(shown.strip().rstrip('%'))
        q = decimal.Decimal(1).scaleb(a.as_tuple().exponent)
        b = decimal.Decimal(str(got).strip().rstrip('%')).quantize(q, decimal.ROUND_HALF_EVEN)
        return b == a.quantize(q)
    except (decimal.InvalidOperation, ValueError):
        return False


def run_script(path, repo, timeout=300):
    """Re-run one repo script on the CPU test slot (docs/test-slot.md) -> stdout. Raises RuntimeError when it fails."""
    import test_select
    held = os.environ.get(test_select.ENV) == 'held'
    slot = None if held else test_select.take(test_select.limit())
    if slot is None and not held:
        raise RuntimeError('test slot busy; script not re-run')
    try:
        cmd = [sys.executable, path] if path.endswith('.py') else [os.path.join(repo, path)]
        r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout, pass_fds=() if held else (slot,),
                           env=dict(os.environ, **{test_select.ENV: 'held'}))
    finally:
        slot is None or os.close(slot)
    if r.returncode:
        raise RuntimeError(f'exit {r.returncode}: {(r.stderr or r.stdout).strip()[-200:]}')
    return r.stdout


def check_report(report_text, project_repo, run=run_script):
    """Problems found in a report (empty list = passes). run(path, repo) -> stdout re-runs a script; each script runs once."""
    problems, refs, outputs = [], None, {}
    for m in CITE.finditer(report_text):
        refs = references_text(project_repo) if refs is None else refs
        if not re.search(r'(?<![\w.])' + re.escape(_norm(m.group(1))) + r'(?!\w|\.\d)', refs):   # 4.1 is not 4.10
            problems.append(f'citation not found in references/: {m.group(1)}')
    for m in NUM.finditer(report_text):
        shown, script, key = m.group(1), m.group(2) or '', m.group(3) or ''
        if not script or not key:
            problems.append(f'number {shown} names no script and output key')
            continue
        full = os.path.realpath(os.path.join(project_repo, script))
        if not full.startswith(os.path.realpath(project_repo) + os.sep) or not os.path.isfile(full):
            problems.append(f'number {shown}: script {script} not in the repo')
            continue
        if script not in outputs:
            try:
                outputs[script] = script_values(run(script, project_repo))
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                outputs[script] = e
        out = outputs[script]
        if isinstance(out, Exception):
            problems.append(f'number {shown}: re-running {script} failed ({out})')
        elif key not in out:
            problems.append(f'number {shown}: {script} printed no {key}')
        elif not same_number(shown, out[key]):
            problems.append(f'number {shown}: re-running {script} gives {key}={out[key]}')
    rest = SKIP.sub(' ', NUM.sub(' ', CITE.sub(' ', report_text)))
    problems += [f'number {b} has no script marker' for b in BARE.findall(rest)]
    return problems


if __name__ == '__main__':     # check-report runs this detached (steps/report.py): <draft> <project> -> one CHECK_PROBLEMS line
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(sys.argv[1], encoding='utf-8') as f:
        print('CHECK_PROBLEMS ' + json.dumps(check_report(f.read(), sys.argv[2]), ensure_ascii=False))

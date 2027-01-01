"""`avalon setup`: first-run guide in the terminal (docs/setup.md).

Steps: (1) which vendor CLIs are installed and signed in, (2) interface and work language, (3) what protects
the machine from workers today (permission modes are not built yet, so none is offered or saved),
(4) write the first roster, then `avalon doctor` (it reads that roster), (5) offer a demo card. Every question has a flag; --yes takes the default for the rest.
Probes, writers and the doctor are replaceable (the `probes` argument of main), so tests never touch the network."""
import argparse, functools, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(os.path.dirname(HERE), 'skills', 'dispatch'))   # readiness.py
if __name__ == '__main__':
    sys.dont_write_bytecode = True       # a stop on the next line writes nothing
    __import__('paths').stop_if_broken('avalon setup')      # before the next import: it may read the paths too
import claude_sandbox  # noqa: E402

LANGS = ('en', 'zh-TW', 'zh-CN', 'ja')
NOT_YET = ('code-only', 'bundles', 'strict')      # designed, but nothing enforces them: never offered, never saved
# Where credentials usually live, relative to HOME; reported as hidden or readable after looking from inside the sandbox.
CREDENTIALS = claude_sandbox.SIGN_INS
VISIBLE = '''import json, os, sys
def seen(p):
    try:
        return bool(os.listdir(p)) if os.path.isdir(p) else os.path.getsize(p) > 0 and os.access(p, os.R_OK)
    except OSError:
        return False
print(json.dumps([p for p in sys.argv[1:] if seen(p)]))'''
# name, label, binary, provider name in sign-in records, install line, sign-in command
VENDORS = [
    ('claude', 'Claude Code', 'claude', 'claude', 'npm install -g @anthropic-ai/claude-code', 'claude'),
    ('codex', 'Codex', 'codex', 'codex', 'npm install -g @openai/codex', 'codex login'),
    ('gemini', 'Gemini (Antigravity)', 'agy', 'antigravity', "install Antigravity from Google's official download page", 'agy'),
    ('grok', 'Grok', 'grok', 'grok', "install the Grok CLI from xAI's official source", 'grok'),
    ('local', 'Local model (Ollama)', 'ollama', None, 'download Ollama from https://ollama.com/download', None),
]
DISPATCH = os.path.join(os.path.dirname(HERE), 'skills', 'dispatch', 'dispatch')
ROSTER_TIMEOUT_S = 300
# The demo card works in its own small project, <STATE>/sample-project: nothing is merged into the install folder, whose main must
# stay the published one for install.sh to update it.
SAMPLE = 'avalon-sample'
SAMPLE_FILES = {
    'README.md': '# Sample project\n\nA small project made by `avalon setup` for the first demo card. It is safe to change or delete.\n',
    'test_sample.py': '''import pathlib
import unittest


class Sample(unittest.TestCase):
    def test_readme_has_a_title(self):
        self.assertTrue(pathlib.Path(__file__).with_name('README.md').read_text(encoding='utf-8').startswith('# '))


if __name__ == '__main__':
    unittest.main()
''',
    '.gitignore': '__pycache__/\n'}
# P1: the scheduler starts P0 and P1 at any quota level; P2 and P3 may never start on a new install.
DEMO_CARD = {'project': SAMPLE, 'title': 'Demo: add a one-line welcome note to the README', 'origin': 'avalon setup (first demo card)',
             'note': 'First card after setup. Add one line at the end of README.md that says this install works.',
             'priority': 'P1', 'grade': 'simple',
             'contract': {'allowed_paths': ['README.md'], 'max_diff_lines': 5,
                          'done_when': 'README.md ends with one welcome line; nothing else changed',
                          'verify': 'The diff adds one welcome line at the end of README.md and touches no other file.'}}
DEMO_BRIEF = {      # brief.py refuses a brief that is not in the interface language
    'en': {'what': 'Add one welcome line at the end of the project introduction.',
           'why': 'A small first card shows that this install can finish work from start to end.',
           'steps': ['Add the welcome line.', 'Check that nothing else changed.', 'Report the result.'],
           'see': ['The project introduction ends with a welcome line.'], 'scope': 'Only the project introduction.'},
    'zh-TW': {'what': '在專案介紹的最後加上一行歡迎訊息。', 'why': '用一張小卡確認這次安裝能從頭到尾完成工作。',
              'steps': ['加上歡迎訊息', '確認其他內容沒有變動', '回報結果'],
              'see': ['專案介紹的最後多了一行歡迎訊息'], 'scope': '只改專案介紹'},
    'zh-CN': {'what': '在项目介绍的最后加上一行欢迎信息。', 'why': '用一张小卡确认这次安装能从头到尾完成工作。',
              'steps': ['加上欢迎信息', '确认其他内容没有变动', '汇报结果'],
              'see': ['项目介绍的最后多了一行欢迎信息'], 'scope': '只改项目介绍'},
    'ja': {'what': 'プロジェクト紹介の最後に歓迎のメッセージを一行追加します。',
           'why': '小さなカードで、この環境が作業を最後まで完了できることを確かめます。',
           'steps': ['歓迎のメッセージを追加します。', 'ほかに変更がないことを確認します。', '結果を報告します。'],
           'see': ['プロジェクト紹介の最後に歓迎のメッセージがあります。'], 'scope': 'プロジェクト紹介だけを変更します。'},
}


def agent_prompt(label, install, login):
    """A sentence the user can paste to the coding agent they already use."""
    tail = f', then run `{login}` once and finish the sign-in in the browser' if login else ''
    return (f'Please set up {label} on this computer: {install}{tail}. '
            'Use only the official source, do not paste any token into this chat, and tell me the version it prints.')


def probe_installed(binary):
    """Installed or not, via the dispatch readiness check (falls back to PATH when that module is unavailable)."""
    try:
        import readiness
        return bool(readiness.check_cli(binary)[0]['ok'])
    except Exception:  # noqa: BLE001 - a fresh install may lack the dispatch state folders
        return bool(shutil.which(binary))


def probe_signed_in(vendor, provider):
    """True / False from the readiness state or the sign-in records; None = cannot tell here (e.g. a keychain login)."""
    if provider is None:
        return True
    try:
        import readiness
        st = readiness.load()['agents'].get(vendor, {}).get('state')
        if st in ('ready', 'signed_in', 'verifying'):
            return True
        if st == 'not_signed_in':
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        import paths
        with open(os.path.join(paths.STATUS, 'logins.json')) as f:
            rows = json.load(f).get('agents', [])
        me = os.environ.get('USER')
        for a in rows:
            for p in a.get('providers', []) if a.get('account') == me else []:
                if p.get('provider') == provider:
                    return bool(p.get('logged_in'))
    except (OSError, ValueError, ImportError, AttributeError):
        pass
    return None


def save_languages(interface, work):
    import config_store, projects
    config_store.update('projects.json', projects.FILE, lambda data: dict(data, interface_language=interface, work_language=work),
                        'avalon setup', f'languages: interface {interface}, work {work}')


def probe_protection():
    """What the worker sandbox does on this machine: {'state': on / off / broken, 'why', 'hidden', 'readable'}.
    Looks from inside the sandbox whether each credential folder still shows content; never reads the content."""
    import doctor, paths
    mac = {'mac': True} if doctor.MAC else {}
    if not mac and os.path.exists(os.path.join(paths.STATE, 'claude-sandbox.off')):       # on macOS dispatch ignores that file
        return {'state': 'off'}
    ok, why = doctor.probe_sandbox()
    if not ok:
        return {'state': 'broken', 'why': why, **mac}
    look = [sys.executable, '-c', VISIBLE]
    home = os.path.expanduser('~')
    try:
        here = json.loads(doctor._run(look + [os.path.join(home, c) for c in CREDENTIALS]).stdout)
        inside = json.loads(doctor._in_worker_sandbox(look + here, 20).stdout)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return {'state': 'on', 'hidden': None, 'readable': None, **mac}
    names = [(p, '~' + p[len(home):]) for p in here]
    return {'state': 'on', 'hidden': [n for p, n in names if p not in inside], 'readable': [n for p, n in names if p in inside], **mac}


def mac_protection_lines(got):
    """protection_lines on macOS (skills/dispatch/mac_sandbox.py): read-only Claude jobs are in the sandbox too, other tools get no write jobs."""
    if got['state'] == 'on':
        lines = ['Claude jobs, read-only ones too, run in a macOS sandbox. They see the programs of the system, the folder they are started in and '
                 'a private home folder made for it. They can change only these two and the test-slot folder; a read-only job cannot change the folder.',
                 'That folder is a separate work copy only for jobs started with --worktree or --use-worktree; '
                 'otherwise it is the project folder itself, and the job changes your files directly.',
                 'The rest of your home folder, other disks and the keychain are closed.']
        if got['hidden'] is None:
            lines.append('Could not check the credential folders from inside; assume they are readable.')
        else:
            lines.append(f'Credential folders checked just now: hidden {", ".join(got["hidden"]) or "none found to hide"}; '
                         f'still readable {", ".join(got["readable"]) or "none of the usual ones"}.')
        lines.append('The network is open: a job can reach the internet, programs on this Mac and any company network it is connected to.')
    else:
        lines = [f'The macOS sandbox for Claude jobs does not work here ({got["why"]}): Avalon refuses to start those jobs.']
    return lines + ['No other tool gets write jobs on macOS. Codex and Grok read-only jobs use only the sandbox built into those tools; '
                    'Avalon does not hide credential folders from them.',
                    'Gemini read-only jobs run without a sandbox: they can read what this account can read.']


def protection_lines(got):
    """probe_protection() in plain words. Says only what is true today (skills/dispatch/providers.json, sandboxes.py)."""
    if got.get('mac'):
        return mac_protection_lines(got)
    if got['state'] == 'on':
        lines = [f'Claude write jobs run in a sandbox: they can change only {", ".join(claude_sandbox.WRITABLE_WORDS)} '
                 f'and {claude_sandbox.CREDENTIALS_WORDS}.',
                 'That folder is a separate work copy only for jobs started with --worktree or --use-worktree; '
                 'otherwise it is the project folder itself, and the job changes your files directly.']
        if got['hidden'] is None:
            lines.append('Could not check which credential folders are hidden there; assume they are readable.')
        else:
            lines += [f'Credential folders hidden there: {", ".join(got["hidden"]) or "none found to hide"}.',
                      f'Credential folders still readable there: {", ".join(got["readable"]) or "none of the usual ones"}.']
        lines.append('The rest of the home folder is hidden there, except Claude\'s program and settings (read-only). '
                     'Files outside the home folder that this account can read stay readable, and the network is open.')
    elif got['state'] == 'off':
        lines = ['The sandbox for Claude write jobs is switched off (claude-sandbox.off): no credential folder is hidden, the network is open. '
                 'The switch does not count for other tools: their write jobs run in a sandbox or are refused.']
    else:
        lines = [f'The sandbox for write jobs does not work here ({got["why"]}): Avalon refuses to start those jobs, for every tool.']
    return lines + ['Codex and Grok read-only and conductor jobs use only the sandbox built into those tools; Avalon does not hide credential folders from them.',
                    'Gemini read-only jobs, and Claude read-only and conductor jobs, run without a sandbox: they can read what this account can read.',
                    'The local model and Google AI Studio only answer questions: they get no write jobs.']


def run_doctor():
    import doctor
    res = doctor.run_checks()
    return doctor.render(res), res


def read_roster():
    """Write the first roster.json with `dispatch who --due`. Returns None, or why it failed.
    AVALON_AUTOMATION=usage: without it, a setup run inside a Claude Code conversation counts as a person's call
    (spend_origin.py) and a failed free reading could send a paid probe.
    With it, the probe is refused unless the owner turned the `usage` automation on (off on a new install)."""
    import paths
    start = int(time.time())
    try:
        r = subprocess.run([sys.executable, DISPATCH, 'who', '--due'], capture_output=True, text=True, timeout=ROSTER_TIMEOUT_S,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, AVALON_AUTOMATION='usage', AVALON_NO_MODEL_FETCH='1'))
        if r.returncode:
            return f'dispatch who exited {r.returncode}'
        with open(os.path.join(paths.STATE, 'roster.json')) as f:      # dispatch exits 0 even when it cannot write the file
            roster = json.load(f)
        if (roster.get('checked_at') or 0) < start:
            return 'the roster was not updated'
        import decide       # `who` also exits 0 when a quota reading failed: ask the start gate; left None = unreadable
        blind = [x['agent'] for x in roster['agents'] if x.get('ready_unverified') and any(
            not g['ok'] and g['left'] is None for g in (decide.gate(x['agent'], w, 'simple', time.time(), roster=roster) for w in ('5h', 'week')))]
        return f'no usable quota reading for {", ".join(blind)}' if blind else None
    except subprocess.TimeoutExpired:
        return f'no answer in {ROSTER_TIMEOUT_S} seconds'
    except (OSError, ValueError, AttributeError, KeyError) as e:
        return f'the roster is missing or unreadable ({type(e).__name__})'


def read_models():
    """Fetch the public list of models and prices (models.dev): roles such as `strongest` in the model matrix need it. None, or why it failed."""
    import model_catalogue
    try:
        ok, why = model_catalogue.refresh()
    except OSError as e:                        # fetched, but the state folder cannot be written
        ok, why = False, f'cannot save it: {e.strerror or e}'
    return None if ok else why


def demo_card(lang):
    return dict(DEMO_CARD, brief=DEMO_BRIEF[lang])


def make_sample_project():
    """Create <STATE>/sample-project (a git repository with one commit) and register it as a project. Returns its path.
    Running it again changes nothing: a repository that already has a commit is kept as it is."""
    import config_store, paths, projects
    config_store.check_file('projects.json')
    repo = os.path.join(paths.STATE, 'sample-project')
    os.makedirs(repo, exist_ok=True)
    try:
        if not os.path.isdir(os.path.join(repo, '.git')):
            raise FileNotFoundError(repo)           # without its own .git, git would answer for a repository around the state folder
        config_store._git(repo, 'rev-parse', '--verify', '-q', 'HEAD')
    except (FileNotFoundError, subprocess.CalledProcessError):      # new, or an earlier run stopped half way
        config_store._git(repo, 'init', '-q')
        config_store._git(repo, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        config_store._git(repo, 'config', 'commit.gpgsign', 'false')
        for name, text in SAMPLE_FILES.items():
            with open(os.path.join(repo, name), 'w', encoding='utf-8') as f:
                f.write(text)
        config_store._git(repo, 'add', '--', *SAMPLE_FILES)
        config_store._git(repo, '-c', f'user.name={config_store.IDENTITY[0]}', '-c', f'user.email={config_store.IDENTITY[1]}',
                          'commit', '-q', '-m', 'Sample project for the first demo card')
    repo = paths.true_folder(repo)
    entry = lambda data: dict({'test': 'python3 -m unittest'}, **dict(data.get(SAMPLE) or {}, repo=repo))
    config_store.update('projects.json', projects.FILE, lambda data: dict(data, **{SAMPLE: entry(data)}),
                        'avalon setup', 'sample project for the demo card')
    return repo


def open_demo(lang):
    try:
        repo = make_sample_project()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        why = (getattr(e, 'stderr', None) or str(e)).strip().splitlines() or [type(e).__name__]
        return f'could not create the sample project ({why[-1]}); no card was opened.'
    avalon = os.path.join(os.path.dirname(HERE), 'bin', 'avalon')
    with tempfile.TemporaryDirectory(prefix='avalon-demo-') as d:   # the card file is only needed by `apply`
        p = os.path.join(d, 'card.json')
        with open(p, 'w') as f:
            json.dump(demo_card(lang), f, indent=1)
        r = subprocess.run([avalon, 'apply', '-f', p], capture_output=True, text=True, timeout=120)
    return f'sample project: {repo}\n  ' + ((r.stdout + r.stderr).strip() or f'avalon apply exited {r.returncode}')


PROBES = {'installed': probe_installed, 'signed_in': probe_signed_in, 'save_languages': save_languages,
          'protection': probe_protection, 'doctor': run_doctor, 'read_roster': read_roster, 'read_models': read_models,
          'open_demo': open_demo, 'ask': input}


def detect(p):
    rows = []
    for key, label, binary, provider, install, login in VENDORS:
        inst = bool(p['installed'](binary))
        signed = p['signed_in'](key, provider) if inst else False
        rows.append({'vendor': key, 'label': label, 'installed': inst, 'signed_in': signed,
                     'usable': inst and signed is not False, 'install': install, 'login': login})
    return rows


def _choose(p, out, question, choices, default, given, yes):
    if given is not None:
        return given
    if yes:
        return default
    while True:
        got = (p['ask'](f'{question} [{"/".join(choices)}] (default {default}): ') or '').strip()
        if not got:
            return default
        match = [c for c in choices if c.lower() == got.lower()]
        if match:
            return match[0]
        out(f'  please answer one of: {", ".join(choices)}')


def main(argv=None, probes=None, out=functools.partial(print, flush=True)):      # flush: a pipe shows each line before the step it announces
    ap = argparse.ArgumentParser(prog='avalon setup', description='First-run guide (docs/setup.md).')
    ap.add_argument('--yes', '-y', action='store_true', help='take the default for every question not given by a flag')
    ap.add_argument('--interface-language', choices=LANGS, help='language of pages and reports for people')
    ap.add_argument('--work-language', choices=LANGS, help='language of prompts, contracts, comments and commits')
    ap.add_argument('--permission-mode', choices=['auto', *NOT_YET],
                    help='only auto (how Avalon works today; nothing is saved); the others are not available yet')
    demo = ap.add_mutually_exclusive_group()
    demo.add_argument('--demo', dest='demo', action='store_const', const=True, help='open the first demo card')
    demo.add_argument('--no-demo', dest='demo', action='store_const', const=False)
    a = ap.parse_args(argv)
    if a.permission_mode in NOT_YET:
        out(f'Permission mode {a.permission_mode} is not available yet: nothing would enforce it. Nothing was saved. '
            'Run `avalon setup` without --permission-mode to see what protects this machine today.')
        return 2
    p = dict(PROBES, **(probes or {}))

    out('Step 1/5  AI tools')
    rows = detect(p)
    for r in rows:
        state = ('ready' if r['signed_in'] else 'installed; sign-in not confirmed (run it once to sign in)') if r['usable'] else \
            'installed, not signed in' if r['installed'] else 'not installed'
        out(f"  {'ok ' if r['usable'] else '-- '} {r['label']}: {state}")
        if not r['usable']:
            out(f"      install: {r['install']}" if not r['installed'] else f"      sign in: {r['login']}")
            out(f"      or paste to your coding agent: {agent_prompt(r['label'], r['install'], r['login'])}")
    if not any(r['usable'] for r in rows):
        out('No AI tool is ready yet. Set up one of the above, then run `avalon setup` again.')
        return 1

    out('Step 2/5  Languages')
    iface = _choose(p, out, '  Interface language (what you read)', LANGS, 'en', a.interface_language, a.yes)
    work = _choose(p, out, '  Work language (what the models write)', LANGS, 'en', a.work_language, a.yes)
    try:
        p['save_languages'](iface, work)
    except OSError as e:                        # e.g. a read-only home folder
        out(f'Setup stopped: cannot write {e.filename or "the settings"} ({e.strerror or e}). '
            'Make your home folder writable for this account, then run `avalon setup` again.')
        return 1
    except ValueError as e:                     # a settings file that was edited by hand and is not valid now
        out(f'Setup stopped and left your settings file as it is: {e}. Correct it, then run `avalon setup` again.')
        return 1
    out(f'  saved: interface {iface}, work {work}')

    out('Step 3/5  What protects this machine from workers today')
    for line in protection_lines(p['protection']()):
        out(f'  - {line}')
    out('  There is no permission mode to choose yet; nothing to save here.')

    out('Step 4/5  avalon doctor')
    out('  reading which AI tools are ready and their quota (can take a few minutes)')
    why = p['read_roster']()                    # before doctor: its ai-tools check reads this
    out('  roster saved; the scheduler can use it for 15 minutes.' if why is None else
        f'  could not read the AI tools ({why}); a card starts only on a tool with a fresh reading. '
        f'Next: run `AVALON_AUTOMATION=usage "{DISPATCH}" who --due`; if it still fails, open that tool once and sign in.')
    out('  reading the public list of models and prices from models.dev (one request; it says nothing about you)')
    why = p['read_models']()
    out('  list of models saved; it is read again once a day.' if why is None else
        f'  could not read it ({why}). Cards still run on the models of orchestration/scheduler.json; roles in the model settings work after '
        f'`python3 "{os.path.join(HERE, "model_catalogue.py")}" refresh`.')
    text, res = p['doctor']()
    out('\n'.join('  ' + line for line in text.splitlines()))
    if any(r.get('level') == 'fail' for r in res):
        out('  doctor found a problem: follow its "next" lines, then run `avalon doctor` again.')

    out('Step 5/5  First card')
    want = a.demo if a.demo is not None else False if a.yes else \
        _choose(p, out, '  Open a demo card now?', ['y', 'n'], 'n', None, False) == 'y'
    out('  ' + p['open_demo'](iface) if want else '  skipped; run `avalon setup --demo` later to open one.')

    out('Next: docs/your-project.md takes you to a first card for your own project. Register the project before you open the card, and name '
        'it in the card: a card without a `project` changes Avalon itself. `avalon open` shows the board in your browser.')
    return 0


if __name__ == '__main__':
    sys.exit(main())

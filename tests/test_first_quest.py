"""A fresh install takes the demo card to the end, in the sample project, and can still be updated (docs/setup.md).
install.sh clones a repository that holds only the exported files, then `avalon setup --yes --demo` and scheduler ticks run with an empty HOME and a fake claude CLI.
Opening this repo or the real state fails the test: every Python process loads the audit hook of test_public_boot.py, and every
command runs under strace, which also sees what shells, Git and every other child open, up to the end of the detached build.
Not covered, because the ticks run with AVALON_TESTS_RUNNING: the worker sandbox around the claude job (dispatch skips it) and the on-demand
quota refresh (scheduler.refresh_quota skips it). Setup runs without that flag: with it, brief.py expects
this host's Chinese instead of the saved language. install.sh runs with --no-services, so no timer or site is covered either."""
import _util
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import demo
import paths
import public_export
from test_public_boot import FORBIDDEN, GUARD, real

# FORBIDDEN has this host's state; add what a real public install uses: install.sh's default folder, the neutral defaults, the settings.
OFF_LIMITS = sorted({*FORBIDDEN, *(real(p) for p in ('~/.local/share/avalon', '~/.config/avalon', *(paths.NEUTRAL[k] for k in ('STATE', 'PRIVATE', 'GOAL_DATA'))))})
TRACE = ['strace', '-f', '-q', '-y', '--seccomp-bpf', '-e', 'signal=none', '-e', 'trace=?open,openat,?openat2,?creat,execve,?execveat', '-o']
ASKED = re.compile(r'\w+\((?:(?:AT_FDCWD|\d+)<(.*?)>, )?"((?:[^"\\]|\\.)*)"')      # the folder it is relative to, the path
OPENED = re.compile(r' = \d+<(/.*)>$')                                               # where it really is, links followed

LINE = 'Welcome: this install works.'
LIMIT_S = 120                   # for one command, and for the detached build
# Answers the free calls; anything else is a prompt, allowed only inside a work copy: the build adds the line, the review accepts.
CLAUDE = '''#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
free = {'--version': '2.0.0 (Claude Code)', 'auth --help': 'Usage: claude auth [command]',
        'auth status': json.dumps({'loggedIn': True}), '-p /usage': os.environ['FAKE_USAGE']}
answer = free.get(' '.join(args))
with open(os.environ['FAKE_CALLS'], 'a') as f:
    f.write(json.dumps({'args': args, 'cwd': os.getcwd(), 'prompt': answer is None}) + chr(10))
if answer is None:
    if os.path.basename(os.path.dirname(os.getcwd())) != 'worktrees':
        sys.exit('fake claude: a prompt outside a work copy')
    said = 'VERDICT: ACCEPT'
    if 'plan' not in args:                      # plan = read only: the review
        said = 'Added the welcome line.'
        with open('README.md', 'a') as f:
            f.write(os.environ['FAKE_LINE'] + chr(10))
    answer = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': said,
                         'session_id': 'fake', 'usage': {'input_tokens': 1, 'output_tokens': 1}})
print(answer)
'''
# What a new install has: no automation on, enforce. Without the file, spend_origin.py only records under a temporary HOME.
ENFORCE = '''import json, os, paths, spend_origin
p = os.path.join(paths.get('PRIVATE'), 'settings', spend_origin.NAME)
os.makedirs(os.path.dirname(p))
with open(p, 'w') as f: json.dump(spend_origin.defaults(), f)
assert spend_origin.settings()['mode'] == 'enforce'
'''


@unittest.skipUnless(shutil.which('strace'), 'strace is not installed: without it, files opened by shells and Git go unseen')
class FirstQuest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='avalon-first-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.stop_leftovers)
        home, guard, source, root = (os.path.join(self.tmp, d) for d in ('home', 'guard', 'source', 'installed'))
        self.source, self.root = source, root
        self.core, self.state = os.path.join(root, 'core'), os.path.join(root, 'state')
        self.refused, self.calls_log = os.path.join(self.tmp, 'refused.log'), os.path.join(self.tmp, 'calls.jsonl')
        self.write(os.path.join(guard, 'sitecustomize.py'), GUARD)
        self.write(os.path.join(home, '.local', 'bin', 'claude'), CLAUDE, 0o755)
        reset = lambda h: time.strftime('%b %d, %I:%M%p (UTC)', time.gmtime(demo.NOW + h * 3600))     # noqa: E731
        self.env = {'PATH': os.pathsep.join([os.path.join(home, '.local', 'bin'), os.path.dirname(sys.executable), '/usr/bin', '/bin']),
                    'HOME': home, 'TMPDIR': self.tmp, 'LANG': 'C.UTF-8', 'https_proxy': 'http://127.0.0.1:1', 'PYTHONPATH': guard, 'PYTHONDONTWRITEBYTECODE': '1',
                    'BOOT_BAD': os.pathsep.join(OFF_LIMITS), 'BOOT_LOG': self.refused, 'BOOT_NOW': str(demo.NOW),
                    'FAKE_CALLS': self.calls_log, 'FAKE_LINE': LINE,
                    'FAKE_USAGE': f'Current session: 10% used · resets {reset(3)}\nCurrent week (all models): 10% used · resets {reset(72)}'}
        for rel, (_, data) in public_export.worktree_tree(_util.CORE).items():
            if rel == 'orchestration/scheduler.json':       # a busy test host must not block the start
                data = json.dumps(dict(json.loads(data), psi_cpu_max=1000, psi_mem_max=1000)).encode()
            src = os.path.join(_util.CORE, rel)
            self.write(os.path.join(source, rel), data, 0o755 if os.access(src, os.X_OK) else 0o644)
        git = ['git', '-C', source, '-c', 'user.name=t', '-c', 'user.email=t@localhost']
        self.run_ok('git', 'init', '-q', '-b', 'main', source, cwd=self.tmp)
        self.run_ok(*git, 'add', '-A', '-f', cwd=self.tmp)
        self.run_ok(*git, 'commit', '-q', '-m', 'Public export', cwd=self.tmp)
        self.run_ok('sh', 'install.sh', '--dir', root, '--repo', source, '--no-services', cwd=source)
        self.run_ok(sys.executable, '-c', ENFORCE, cwd=os.path.join(self.core, 'orchestration'))

    def write(self, path, data, mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_bytes(data if isinstance(data, bytes) else data.encode())
        os.chmod(path, mode)

    def run_ok(self, *cmd, cwd=None, **env):
        """Run under strace, which returns only when every descendant has ended (a detached build too), at most LIMIT_S."""
        cwd, trace = cwd or self.core, os.path.join(self.tmp, 'trace.log')
        r = subprocess.run([*TRACE, trace, *cmd], cwd=cwd, env=dict(self.env, **env), capture_output=True, text=True,
                           timeout=LIMIT_S, stdin=subprocess.DEVNULL)
        with open(trace, errors='replace') as lines, open(self.refused, 'a') as refused:
            for line in lines:
                asked, opened = ASKED.search(line), OPENED.search(line)
                for p in ([os.path.normpath(os.path.join(cwd, asked[1] or '', asked[2]))] if asked else []) + ([opened[1]] if opened else []):
                    if any(p == b or p.startswith(b + os.sep) for b in OFF_LIMITS):
                        refused.write(p + '\n')
        self.assertEqual(r.returncode, 0, f'{cmd}\n{r.stdout}\n{r.stderr}')
        self.assertNotIn('Traceback', r.stdout + r.stderr, cmd)
        return r.stdout

    def stop_leftovers(self):
        """Kill every process that still carries this test's environment (the build is detached, in its own session)."""
        mark = f'BOOT_LOG={self.refused}'.encode()
        for _ in range(100):                        # again until none is left: one may have started another meanwhile
            found = False
            for p in Path('/proc').glob('[0-9]*/environ'):
                with contextlib.suppress(OSError):
                    if mark in p.read_bytes().split(b'\0'):
                        found = True
                        os.kill(int(p.parent.name), signal.SIGKILL)
            if not found:
                return

    def prompts(self):
        return [c for c in map(json.loads, Path(self.calls_log).read_text().splitlines()) if c['prompt']]

    def test_guard_sees_every_child(self):
        """Shell, Git, a link, and the state of a default install (a name below a file that cannot exist: nothing real is read)."""
        doc, link = os.path.join(_util.CORE, 'docs', 'setup.md'), os.path.join(self.tmp, 'link')
        os.symlink(doc, link)
        roster = real('~/.local/share/avalon/state/roster.json')
        for cmd, want in ((('sh', '-c', 'read -r x < "$1"', 'sh', doc), doc), (('cat', link), doc),
                          (('sh', '-c', 'cd "$1" && read -r x < setup.md', 'sh', os.path.dirname(doc)), doc),
                          (('git', '-c', 'safe.directory=*', '-C', _util.CORE, 'show', 'HEAD:docs/setup.md'), _util.CORE),
                          (('sh', '-c', '(read -r x < "$1") 2>/dev/null || true', 'sh', roster + '/none'), roster),
                          ((sys.executable, '-c', 'import sys\ntry: open(sys.argv[1])\nexcept PermissionError: pass', roster), roster)):
            Path(self.refused).write_text('')
            self.run_ok(*cmd)
            self.assertIn(want, Path(self.refused).read_text(), cmd)

    def test_demo_card_reaches_its_first_commit(self):
        """Then the merge into the sample project; the install folder gets no commit and still updates."""
        git = lambda repo, *a: self.run_ok('git', '-C', repo, *a).strip()      # noqa: E731
        sample, installed = os.path.join(self.state, 'sample-project'), git(self.core, 'log', '--all', '--format=%H')
        said = self.run_ok('bin/avalon', 'setup', '--yes', '--demo')
        self.assertIn('roster saved', said)
        cards = json.loads(Path(self.core, 'backlog', 'tasks.json').read_text())['tasks']
        self.assertEqual(len(cards), 1, said)
        run, seen = Path(self.state, 'quest-runs', cards[0]['id'] + '.json'), []
        for n in range(1, 4):                       # the timer ticks once a minute
            self.assertEqual(self.prompts(), [], 'claude got a prompt before the build')
            seen.append(self.run_ok(sys.executable, 'orchestration/scheduler.py', 'tick',
                                    BOOT_NOW=str(demo.NOW + 60 * n), AVALON_TESTS_RUNNING='1'))
            if run.exists():
                break
        shadow = Path(self.state, 'shadow_decisions.jsonl')
        self.assertTrue(run.exists(), f'the card never started: {seen}\n{shadow.read_text() if shadow.exists() else ""}')
        st = json.loads(run.read_text())
        self.assertEqual(st['step'], 'build', st)
        log = Path(st['log']).read_text()
        self.assertEqual(Path(st['log'] + '.rc').read_text().strip(), '0', log)
        branch = git(sample, 'for-each-ref', '--format=%(refname:short)', 'refs/heads/avalon/').split()
        self.assertEqual(len(branch), 1, log)
        self.assertEqual(git(sample, 'rev-list', '--count', f'main..{branch[0]}'), '1')
        self.assertEqual(git(sample, 'diff', '--name-only', f'main...{branch[0]}').split(), ['README.md'])
        self.assertEqual(git(sample, 'show', f'{branch[0]}:README.md').splitlines()[-1], LINE)
        self.assertEqual([os.path.basename(c['cwd']) for c in self.prompts()], [branch[0].removeprefix('avalon/')])
        for n in range(n + 1, n + 12):              # scope, tests, review, merge, tests on main
            seen.append(self.run_ok(sys.executable, 'orchestration/scheduler.py', 'tick',
                                    BOOT_NOW=str(demo.NOW + 60 * n), AVALON_TESTS_RUNNING='1'))
            if not run.exists():
                break
        self.assertTrue((run.parent / 'done' / run.name).exists(), seen)
        self.assertEqual(git(sample, 'show', 'main:README.md').splitlines()[-1], LINE)
        self.assertEqual([t['status'] for t in json.loads(Path(self.core, 'backlog', 'tasks.json').read_text())['tasks']], ['done'])
        self.assertEqual(git(self.core, 'log', '--all', '--format=%H'), installed)      # no commit and no branch in the install folder
        self.write(os.path.join(self.source, 'NEW.md'), 'new\n')
        git(self.source, 'add', 'NEW.md')
        git(self.source, '-c', 'user.name=t', '-c', 'user.email=t@localhost', 'commit', '-q', '-m', 'Next release')
        self.run_ok('sh', 'install.sh', '--dir', self.root, '--repo', self.source, '--no-services', cwd=self.source)
        self.assertEqual(git(self.core, 'rev-parse', 'HEAD'), git(self.source, 'rev-parse', 'HEAD'))
        self.assertEqual(Path(self.refused).read_text(), '', 'opened files outside the installed tree')


if __name__ == '__main__':
    unittest.main()

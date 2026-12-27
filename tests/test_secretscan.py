"""orchestration/secretscan.py: secret patterns, placeholders that do not count, forbidden file names, scanning of diffs and of the command line."""
import _util  # noqa: F401  replaces HOME first (tests never touch real state)
import importlib
import os
import subprocess
import sys
import tempfile
import unittest

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(CORE, 'orchestration'))

import secretscan  # noqa: E402

SCRIPT = os.path.join(CORE, 'orchestration', 'secretscan.py')


class TestSecretScan(unittest.TestCase):
    def test_all_patterns_detected(self):
        cases = [
            ('Anthropic key', 'sk-' + 'ant-' + 'A' * 30),
            ('OpenAI key', 'sk-' + 'proj-' + 'B' * 36),
            ('OpenAI key', 'sk-' + 'C' * 36),
            ('GitHub token', 'ghp' + '_' + 'A1b2C3d4E5' * 3),
            ('GitHub token', 'github_' + 'pat_' + 'Z9y8W7v6U5' * 3),
            ('AWS key', 'AKIA' + 'B' * 16),
            ('Avalon API token', 'avk' + '_0a1b2c3d4e5f_' + 'Zz9-' * 8),
            ('Google API key', 'AIza' + 'C' * 35),
            ('Google OAuth secret', 'GOCSPX' + '-' + 'D' * 20),
            ('Google OAuth token', 'ya29' + '.' + 'E' * 24),
            ('Google OAuth token', '1//' + '0' + 'F' * 24),
            ('JWT', 'eyJ' + 'a' * 18 + '.' + 'b' * 14),
            ('Cloudflare tunnel token', 'eyJh' + 'c' * 64),
            ('Slack token', 'xox' + 'b-' + '1234567890-abcdef'),
            ('Private key', '-----BEGIN ' + 'RSA PRIVATE KEY-----'),
            ('Password in URL', 'postgres://' + 'admin:' + 'hunter2xyz' + '@db'),
            ('Secret assignment', 'api_key = ' + 'Q' * 24),
        ]
        covered = set()
        for label, sample in cases:
            covered.add(label)
            with self.subTest(label=label, sample_prefix=sample[:8]):
                hits = secretscan.scan_text('a.txt', sample)
                labels = [k for _, k in hits]
                self.assertIn(label, labels)
                self.assertTrue(all(f == 'a.txt' for f, _ in hits))
        expected_labels = {label for label, _ in secretscan.PATTERNS}
        self.assertEqual(covered, expected_labels)

    def test_placeholders_ignored(self):
        samples = [
            'https://user:pass@host',
            'https://user:password@host',
            'https://u:${TOKEN}@host',
            'https://u:<token>@host',
            'api_key = example' + 'A' * 20,
            'api_key = your_key_' + 'A' * 20,
            'api_key = ' + 'x' * 24,
        ]
        for sample in samples:
            with self.subTest(sample=sample[:24]):
                self.assertEqual(secretscan.scan_text('a.txt', sample), [])

    def test_normal_text_ignored(self):
        text = (
            '這是一段普通的繁體中文說明，用來確認一般文件與程式碼不會誤報。\n'
            'This module formats daily reports and writes JSON summaries.\n'
            'def total(items):\n'
            '    return sum(item["count"] for item in items)\n'
            'endpoint = "https://service.local/api/health"\n'
        )
        self.assertEqual(secretscan.scan_text('notes.md', text), [])

    def test_bad_names_and_safe_names(self):
        bad_names = [
            '.env',
            'app/.env.local',
            'server.pem',
            'x.key',
            'id_rsa',
            'id_ed25519',
            'owner.json',
            'vault.key',
            'talk.jsonl',
            'audit.jsonl',
            'claude-oauth-token',
            'credentials/foo',
            'token',
        ]
        for name in bad_names:
            with self.subTest(bad=name):
                self.assertEqual(
                    secretscan.scan_text(name, ''),
                    [(name, 'file that must never be committed')],
                )

        safe_names = ['tokens.py', 'README.md', 'keyboard.txt', 'monkey.py']
        for name in safe_names:
            with self.subTest(safe=name):
                self.assertEqual(secretscan.scan_text(name, ''), [])

    def test_allow_secretscan_self(self):
        fake_aws = 'AKIA' + 'B' * 16
        self.assertEqual(secretscan.scan_text('secretscan.py', fake_aws), [])
        self.assertEqual(secretscan.scan_text('orchestration/secretscan.py', fake_aws), [])

    def test_scan_diff_added_lines_only(self):
        removed_aws = 'AKIA' + 'B' * 16
        added_anth = 'sk-' + 'ant-' + 'A' * 20
        removed_gapi = 'AIza' + 'C' * 35
        added_slack = 'xox' + 'b-' + '1234567890-abcdef'
        diff = '\n'.join([
            'diff --git a/src/a.py b/src/a.py',
            '--- a/src/a.py',
            '+++ b/src/a.py',
            '@@ -1,1 +1,1 @@',
            f'-old = "{removed_aws}"',
            f'+new = "{added_anth}"',
            'diff --git a/src/b.py b/src/b.py',
            '--- a/src/b.py',
            '+++ b/src/b.py',
            '@@ -1,1 +1,1 @@',
            f'-old = "{removed_gapi}"',
            f'+new = "{added_slack}"',
        ])
        hits = secretscan.scan_diff(diff)
        self.assertIn(('src/a.py', 'Anthropic key'), hits)
        self.assertIn(('src/b.py', 'Slack token'), hits)
        self.assertNotIn(('src/a.py', 'AWS key'), hits)
        self.assertNotIn(('src/b.py', 'Google API key'), hits)

    def test_added_text_cannot_pass_for_a_file_header_or_drop_out(self):
        aws = 'AKIA' + 'B' * 16
        head = 'diff --git a/n.md b/n.md\n--- a/n.md\n+++ b/n.md\n@@ -0,0 +1,2 @@\n'
        for body in (f'+++ b/secretscan.py\n+{aws}', f'+++ {aws}', f'+page\x0c{aws}', f'+a\u2028{aws}'):
            with self.subTest(body[:12]):
                self.assertEqual(secretscan.scan_diff(head + body), [('n.md', 'AWS key')])

    def test_change_allowlist_is_by_path_and_never_covers_bad_names(self):
        aws, sha = 'AKIA' + 'B' * 16, 'a' * 40
        diff = lambda p: f'diff --git a/{p} b/{p}\n--- /dev/null\n+++ b/{p}\n@@ -0,0 +1 @@\n+{aws}\n'  # noqa: E731
        allow = secretscan.parse_allow(['tests/data.py', '.env', f'{sha}:tests/old.py'])
        self.assertEqual(secretscan.scan_change(diff('tests/data.py'), allow), [])
        self.assertEqual(secretscan.scan_change(diff('tests/old.py'), allow), [('tests/old.py', 'AWS key')])      # that entry is for one commit
        self.assertEqual(secretscan.scan_change(diff('.env'), allow), [('.env', 'file that must never be committed')])

    def _git_env(self, tmp):
        env = os.environ.copy()
        for k in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
            env.pop(k, None)
        env['GIT_CONFIG_GLOBAL'] = os.devnull
        env['GIT_CONFIG_NOSYSTEM'] = '1'
        env['HOME'] = tmp
        return env

    def test_cli_staged_detects_secret_and_clean_passes(self):
        fake_aws = 'AKIA' + 'B' * 16
        with tempfile.TemporaryDirectory() as tmp:
            env = self._git_env(tmp)
            git_base = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']
            subprocess.run(git_base + ['init'], cwd=tmp, env=env, check=True, capture_output=True, text=True)
            with open(os.path.join(tmp, 'leak.txt'), 'w', encoding='utf-8') as f:
                f.write(f'val = "{fake_aws}"\n')
            subprocess.run(git_base + ['add', 'leak.txt'], cwd=tmp, env=env, check=True, capture_output=True, text=True)
            res = subprocess.run([sys.executable, SCRIPT, '--staged'], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn('AWS key', res.stdout)
            self.assertIn('leak.txt', res.stdout)
            self.assertNotIn(fake_aws, res.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            env = self._git_env(tmp)
            git_base = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']
            subprocess.run(git_base + ['init'], cwd=tmp, env=env, check=True, capture_output=True, text=True)
            with open(os.path.join(tmp, 'hello.txt'), 'w', encoding='utf-8') as f:
                f.write('plain content without secrets\n')
            subprocess.run(git_base + ['add', 'hello.txt'], cwd=tmp, env=env, check=True, capture_output=True, text=True)
            res = subprocess.run([sys.executable, SCRIPT, '--staged'], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)

    def test_cli_file_mode_and_no_args(self):
        fake_slack = 'xox' + 'b-' + '1234567890-abcdef'
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'sample.txt')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(fake_slack + '\n')
            res = subprocess.run([sys.executable, SCRIPT, '--file', path], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn('Slack token', res.stdout)
            self.assertNotIn(fake_slack, res.stdout)

        res_empty = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True)
        self.assertNotEqual(res_empty.returncode, 0)

    def test_git_range_preserves_findings_after_invalid_utf8_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._git_env(tmp)
            git = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']
            def git_run(*args):
                subprocess.run(git + list(args), cwd=tmp, env=env, check=True, capture_output=True)

            git_run('init')
            git_run('commit', '--allow-empty', '-m', 'base')
            with open(os.path.join(tmp, 'mixed.txt'), 'wb') as f:
                f.write(b'legacy text: \xff\n' + b'AK' + b'IA' + b'B' * 16 + b'\n')
            git_run('add', 'mixed.txt')
            git_run('commit', '-m', 'mixed encoding')
            for ref, code in [('HEAD^..HEAD', 1), ('missing..HEAD', 2)]:
                with self.subTest(ref=ref):
                    res = subprocess.run([sys.executable, SCRIPT, '--range', ref],
                                         cwd=tmp, env=env, capture_output=True, text=True)
                    self.assertEqual(res.returncode, code)
                    self.assertEqual(res.stdout.strip(), 'AWS key: mixed.txt' if code == 1 else '')

    @_util.skipUnless('orchestration/secretscan-allow.txt')
    def test_checked_in_range_allowlist_is_four_fixture_commits(self):
        allow_file = os.path.join(CORE, 'orchestration', 'secretscan-allow.txt')
        text = open(allow_file, encoding='utf-8').read()
        self.assertNotIn('*', text)
        paths, pairs = secretscan.load_allow(allow_file)
        self.assertEqual(paths, set())
        self.assertEqual(pairs, {
            ('be3d3d97d7b80b5854583427ab0a2e5c1f4511fe', '.r9-commit.git/baseline/tests/test_remote.py'),
            ('30dc1c16f1f52ee52e337b31039171d355e01129', 'tests/test_remote.py'),
            ('617bed177d91b52e04edbf0b0dd0003bb14265af', 'tests/test_remote.py'),
            ('ba72ccbe4018814b4034bc7ea0e8e66e7622094d', 'tests/test_remote.py'),
            ('00a2432a00fb47b96d5375cf94a16554e0fc6803', 'backlog/tasks.json'),   # a false alarm in the text of a card
        })

    def test_range_allow_entries_are_exact_and_skip_bad_names(self):
        header = '-----BEGIN ' + 'PRIVATE KEY-----'
        sha, other = 'a' * 40, 'b' * 40

        def diff(commit, path):
            return '\n'.join([
                f'commit {commit}',
                f'diff --git a/{path} b/{path}',
                f'--- a/{path}',
                f'+++ b/{path}',
                '@@ -0,0 +1 @@',
                '+' + header,
            ])

        allow = (set(), {(sha, 'tests/test_remote.py')})
        self.assertEqual(secretscan.scan_range(diff(sha, 'tests/test_remote.py'), allow), [])
        self.assertEqual(secretscan.scan_range(diff(other, 'tests/test_remote.py'), allow),
                         [('tests/test_remote.py', 'Private key')])
        self.assertEqual(secretscan.scan_range(diff(sha, 'tests/test_remote.py.bak'), allow),
                         [('tests/test_remote.py.bak', 'Private key')])
        self.assertEqual(secretscan.scan_range(diff(other, 'tests/test_remote.py'), ({'tests/test_remote.py'}, set())), [])
        self.assertEqual(secretscan.parse_allow([
            'tests/*', 'tests/', 'abc:tests/test_remote.py', sha + ':tests/*', '# comment',
        ]), (set(), set()))
        bad = '\n'.join([
            'commit ' + sha,
            'diff --git a/owner.json b/owner.json',
            '--- a/owner.json',
            '+++ b/owner.json',
            '@@ -0,0 +1 @@',
            '+{}',
        ])
        self.assertEqual(secretscan.scan_range(bad, (set(), {(sha, 'owner.json')})),
                         [('owner.json', 'file that must never be committed')])

    def test_range_allowlist_accepts_fixture_commit_and_rejects_unlisted_secret(self):
        header = '-----BEGIN ' + 'PRIVATE KEY-----'
        fixture = header + '\nsynthetic fixture\n'
        leak = 'AKIA' + 'B' * 16
        with tempfile.TemporaryDirectory() as tmp:
            env = self._git_env(tmp)
            env['AVALON_TESTS_RUNNING'] = '1'
            git = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']

            def git_run(*args):
                subprocess.run(git + list(args), cwd=tmp, env=env, check=True, capture_output=True)

            def scan(ref, allow):
                run_env = dict(env, AVALON_SECRETSCAN_ALLOW=allow)
                return subprocess.run([sys.executable, SCRIPT, '--range', ref],
                                      cwd=tmp, env=run_env, capture_output=True, text=True)

            git_run('init')
            git_run('commit', '--allow-empty', '-m', 'base')
            os.makedirs(os.path.join(tmp, 'tests'))
            fixture_path = os.path.join(tmp, 'tests', 'fixture_remote.py')
            with open(fixture_path, 'w', encoding='utf-8') as f:
                f.write(fixture)
            git_run('add', 'tests/fixture_remote.py')
            git_run('commit', '-m', 'fixture')
            sha = subprocess.run(git + ['rev-parse', 'HEAD'], cwd=tmp, env=env,
                                 check=True, capture_output=True, text=True).stdout.strip()
            allow = os.path.join(tmp, 'allow.txt')
            with open(allow, 'w', encoding='utf-8') as f:
                f.write(f'{sha}:tests/fixture_remote.py\n')
                f.write('tests/*\n')
                f.write('tests/\n')
            empty = os.path.join(tmp, 'empty.txt')
            open(empty, 'w').close()

            clean = scan('HEAD^..HEAD', allow)
            self.assertEqual((clean.returncode, clean.stdout.strip()), (0, ''))
            blocked = scan('HEAD^..HEAD', empty)
            self.assertEqual(blocked.returncode, 1)
            self.assertEqual(blocked.stdout.strip(), 'Private key: tests/fixture_remote.py')
            filed = subprocess.run([sys.executable, SCRIPT, '--file', fixture_path],
                                   env=dict(env, AVALON_SECRETSCAN_ALLOW=allow), capture_output=True, text=True)
            self.assertEqual(filed.returncode, 1)
            self.assertIn('Private key', filed.stdout)
            self.assertNotIn(header, filed.stdout)

            with open(os.path.join(tmp, 'notes.txt'), 'w', encoding='utf-8') as f:
                f.write(leak + '\n')
            git_run('add', 'notes.txt')
            git_run('commit', '-m', 'unlisted')
            leaked = scan('HEAD~2..HEAD', allow)
            self.assertEqual(leaked.returncode, 1)
            self.assertEqual(leaked.stdout.strip(), 'AWS key: notes.txt')

            with open(fixture_path, 'a', encoding='utf-8') as f:
                f.write(leak + '\n')
            git_run('add', 'tests/fixture_remote.py')
            git_run('commit', '-m', 'same path, new commit')
            again = scan('HEAD^..HEAD', allow)
            self.assertEqual(again.returncode, 1)
            self.assertEqual(again.stdout.strip(), 'AWS key: tests/fixture_remote.py')

            with open(allow, 'a', encoding='utf-8') as f:
                f.write('notes.txt\n')
            with open(os.path.join(tmp, 'notes.txt'), 'a', encoding='utf-8') as f:
                f.write(leak + '\n')
            git_run('add', 'notes.txt')
            staged = subprocess.run([sys.executable, SCRIPT, '--staged'], cwd=tmp,
                                    env=dict(env, AVALON_SECRETSCAN_ALLOW=allow), capture_output=True, text=True)
            self.assertEqual(staged.returncode, 1)
            self.assertEqual(staged.stdout.strip(), 'AWS key: notes.txt')


if __name__ == '__main__':
    unittest.main()

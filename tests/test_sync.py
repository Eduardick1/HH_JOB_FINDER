import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sync as app

ROOT = Path(__file__).resolve().parents[1]


def command(root, *args):
    result = subprocess.run(['git', '-c', 'core.quotepath=false', *args], cwd=root, capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr.decode('utf-8', errors='replace'))
    return result.stdout.decode('utf-8', errors='replace').strip()


@contextlib.contextmanager
def repository(seed=True):
    with tempfile.TemporaryDirectory(prefix='hh-sync-test-') as folder:
        base = Path(folder)
        remote, work = base / 'remote.git', base / 'work'
        command(base, 'init', '--bare', '--initial-branch=main', str(remote))
        command(base, 'clone', str(remote), str(work))
        command(work, 'config', 'user.name', 'Test User')
        command(work, 'config', 'user.email', 'test@example.invalid')
        command(work, 'config', 'core.autocrlf', 'false')
        command(work, 'config', 'commit.gpgsign', 'false')
        for name in ('match.py', 'sync.py', 'privacy.py', '.gitignore', 'requirements.txt'):
            shutil.copy2(ROOT / name, work / name)
        shutil.copytree(ROOT / 'rules', work / 'rules')
        if seed:
            (work / 'shared.md').write_text('baseline\n', encoding='utf-8')
            command(work, 'add', '--all')
            command(work, 'commit', '-m', 'Test baseline')
            command(work, 'push', '--set-upstream', 'origin', 'main')
        yield work, remote, base


def remote_head(remote):
    result = subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', 'refs/heads/main'], capture_output=True)
    return result.stdout.decode().strip() if result.returncode == 0 else None


def make_peer(base, remote):
    peer = base / 'peer'
    command(base, 'clone', str(remote), str(peer))
    command(peer, 'config', 'user.name', 'Peer Test')
    command(peer, 'config', 'user.email', 'peer@example.invalid')
    command(peer, 'config', 'commit.gpgsign', 'false')
    return peer


class SyncTests(unittest.TestCase):
    def run_quiet(self, root, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return app.run_sync(root, **kwargs)

    def test_preview_is_read_only_and_does_not_pull(self):
        with repository() as (work, remote, base):
            head = command(work, 'rev-parse', 'HEAD')
            with patch('sync.pull', side_effect=AssertionError('Preview must not pull')):
                self.assertEqual(self.run_quiet(work, preview=True), 0)
            self.assertEqual(command(work, 'rev-parse', 'HEAD'), head)
            self.assertEqual(remote_head(remote), head)
            self.assertFalse((work / 'tracker.csv').exists())
            self.assertEqual(command(work, 'diff', '--cached', '--name-only'), '')

    def test_decline_has_no_commit_or_push(self):
        with repository() as (work, remote, base):
            head = command(work, 'rev-parse', 'HEAD')
            (work / 'note.md').write_text('A local change\n', encoding='utf-8')
            def decline(prompt):
                self.assertEqual(command(work, 'rev-parse', 'HEAD'), head)
                self.assertEqual(command(work, 'diff', '--cached', '--name-only'), '')
                self.assertEqual(remote_head(remote), head)
                return 'нет'
            self.assertEqual(self.run_quiet(work, confirm=decline), 0)
            self.assertEqual(command(work, 'rev-parse', 'HEAD'), head)
            self.assertEqual(remote_head(remote), head)

    def test_yes_commits_and_pushes_clean_output_not_inbox(self):
        with repository() as (work, remote, base):
            (work / 'inbox').mkdir()
            (work / 'inbox/private.html').write_text('<header>ACCOUNT OWNER</header><main><h1>Frontend developer</h1><p>Company: Example</p><p>Work format: remote</p><p>HTML React TypeScript</p></main>', encoding='utf-8')
            old_head = remote_head(remote)
            self.assertEqual(self.run_quiet(work, confirm=lambda prompt: 'да'), 0)
            self.assertNotEqual(remote_head(remote), old_head)
            self.assertEqual(remote_head(remote), command(work, 'rev-parse', 'HEAD'))
            files = command(work, 'ls-tree', '-r', '--name-only', 'HEAD').splitlines()
            self.assertFalse(any(name.startswith('inbox/') for name in files))
            output = next((work / 'output').glob('*.json'))
            self.assertNotIn('ACCOUNT', output.read_text(encoding='utf-8'))
            self.assertIn(output.relative_to(work).as_posix(), files)

    def test_secret_stops_before_confirmation(self):
        with repository() as (work, remote, base):
            private_value = 'ghp_' + 'Z' * 36
            (work / 'notes.md').write_text(private_value, encoding='utf-8')
            head = remote_head(remote)
            with self.assertRaises(app.SyncError), patch('builtins.input', side_effect=AssertionError('No confirmation for secrets')):
                self.run_quiet(work, confirm=lambda prompt: self.fail('Secret reached approval'))
            self.assertEqual(remote_head(remote), head)
            self.assertEqual(command(work, 'diff', '--cached', '--name-only'), '')

    def test_files_changed_during_confirmation_stop(self):
        with repository() as (work, remote, base):
            head = remote_head(remote)
            def changed(prompt):
                (work / 'new.md').write_text('Not in the shown list', encoding='utf-8')
                return 'да'
            with self.assertRaisesRegex(app.SyncError, 'изменились'):
                self.run_quiet(work, confirm=changed)
            self.assertEqual(remote_head(remote), head)

    def test_rebase_conflict_stops_without_push(self):
        with repository() as (work, remote, base):
            peer = make_peer(base, remote)
            (peer / 'shared.md').write_text('Remote edit\n', encoding='utf-8')
            command(peer, 'commit', '-am', 'Remote edit')
            command(peer, 'push')
            expected = remote_head(remote)
            (work / 'shared.md').write_text('Local edit\n', encoding='utf-8')
            command(work, 'commit', '-am', 'Local edit')
            with self.assertRaises(app.SyncError):
                self.run_quiet(work, confirm=lambda prompt: self.fail('Conflict reached approval'))
            self.assertEqual(remote_head(remote), expected)
            self.assertTrue(command(work, 'ls-files', '--unmerged'))

    def test_autostash_conflict_stops_even_if_pull_exits_zero(self):
        with repository() as (work, remote, base):
            peer = make_peer(base, remote)
            (peer / 'shared.md').write_text('Remote change\n', encoding='utf-8')
            command(peer, 'commit', '-am', 'Remote change')
            command(peer, 'push')
            expected = remote_head(remote)
            (work / 'shared.md').write_text('Uncommitted local change\n', encoding='utf-8')
            with self.assertRaises(app.SyncError):
                self.run_quiet(work, confirm=lambda prompt: self.fail('Conflict reached approval'))
            self.assertEqual(remote_head(remote), expected)
            self.assertTrue(command(work, 'ls-files', '--unmerged'))

    def test_preexisting_conflict_stops_before_network(self):
        with repository() as (work, remote, base):
            marker = work / '.git/rebase-merge'
            marker.mkdir()
            with patch('sync.pull', side_effect=AssertionError('Must stop before pull')):
                with self.assertRaises(app.SyncError):
                    self.run_quiet(work, confirm=lambda prompt: 'да')

    def test_match_error_prevents_approval(self):
        with repository() as (work, remote, base):
            (work / 'inbox').mkdir()
            (work / 'inbox/bad.html').write_text('<div>Account and unscoped content</div>', encoding='utf-8')
            head = remote_head(remote)
            with self.assertRaisesRegex(app.SyncError, 'match.py'):
                self.run_quiet(work, confirm=lambda prompt: self.fail('match failure reached approval'))
            self.assertEqual(remote_head(remote), head)

    def test_private_paths_and_caches_ignored(self):
        with repository() as (work, remote, base):
            names = ['.env', '.env.local', 'private.pem', 'api-token.json', 'cookies.txt', 'inbox/page.html', 'inbox/nested/assets.html', '__pycache__/app.pyc']
            for name in names:
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('local-only', encoding='utf-8')
                self.assertEqual(app.git(work, 'check-ignore', '--no-index', name, check=False).returncode, 0, name)
            current = app.manifest(work)
            self.assertFalse(set(names) & set(current.files))

    def test_previously_tracked_inbox_removed_only_from_index(self):
        with repository() as (work, remote, base):
            (work / 'inbox').mkdir()
            private_path = work / 'inbox/old.txt'
            private_path.write_text('Synthetic local page', encoding='utf-8')
            command(work, 'add', '--force', 'inbox/old.txt')
            command(work, 'commit', '-m', 'Test old tracked page')
            command(work, 'push')
            self.assertIn('inbox/old.txt', app.manifest(work).excluded)
            self.assertEqual(self.run_quiet(work, confirm=lambda prompt: 'да'), 0)
            self.assertTrue(private_path.exists())
            self.assertNotIn('inbox/old.txt', command(work, 'ls-files').splitlines())

    def test_secret_in_unpushed_history_is_blocked(self):
        with repository() as (work, remote, base):
            head = remote_head(remote)
            private_value = 'ghp_' + 'V' * 36
            path = work / 'notes.md'
            path.write_text(private_value, encoding='utf-8')
            command(work, 'add', 'notes.md')
            command(work, 'commit', '-m', 'Test secret history')
            path.unlink()
            with self.assertRaises(app.SyncError):
                self.run_quiet(work, preview=True)
            self.assertEqual(remote_head(remote), head)

    def test_first_commit_with_empty_remote(self):
        with repository(seed=False) as (work, remote, base):
            self.assertIsNone(remote_head(remote))
            self.assertEqual(self.run_quiet(work, confirm=lambda prompt: 'да'), 0)
            self.assertIsNotNone(remote_head(remote))


if __name__ == '__main__':
    unittest.main()

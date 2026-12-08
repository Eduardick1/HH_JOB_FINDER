import contextlib
import io
from pathlib import Path
import unittest
from unittest.mock import patch

from match import CSV_FIELDS
import sync as app
from test_sync import command, make_peer, remote_head, repository


class LearningSyncTests(unittest.TestCase):
    def run_quiet(self, root, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return app.run_learning_sync(root, **kwargs)

    def add_learning(self, work):
        folder = work / 'learning'
        folder.mkdir(exist_ok=True)
        path = folder / 'suggestions.md'
        path.write_text('# Learning notes\nNo pending suggestions.\n', encoding='utf-8')
        return path

    def test_auto_push_only_allowed_files_without_running_match(self):
        with repository() as (work, remote, base):
            old_head = command(work, 'rev-parse', 'HEAD')
            original_code = (work / 'match.py').read_text(encoding='utf-8')
            (work / 'match.py').write_text(original_code + '\n# Unrelated local edit\n', encoding='utf-8')
            (work / 'inbox').mkdir()
            (work / 'inbox/not-a-job.html').write_text('<div>Unscoped page: match would fail</div>', encoding='utf-8')
            (work / 'output').mkdir()
            (work / 'output/draft.md').write_text('Local draft', encoding='utf-8')
            self.add_learning(work)
            (work / 'README.md').write_text('# Learning\n', encoding='utf-8')
            (work / 'tracker.csv').write_text(','.join(CSV_FIELDS) + '\n', encoding='utf-8')
            with (work / 'rules/markers.txt').open('a', encoding='utf-8') as stream:
                stream.write('\nshare an example # vacancy=hh_1; date=2026-12-08\n')
            calls = []
            original_git = app.git
            def record(root, *args, **kwargs):
                calls.append(args)
                return original_git(root, *args, **kwargs)
            with patch('builtins.input', side_effect=AssertionError('No extra confirmation')), patch('sync.git', side_effect=record):
                self.assertEqual(self.run_quiet(work), 0)
            new_head = command(work, 'rev-parse', 'HEAD')
            self.assertEqual(remote_head(remote), new_head)
            changed = command(work, 'diff', '--name-only', old_head, new_head).splitlines()
            self.assertTrue(changed)
            self.assertTrue(all(app.is_learning_path(name) for name in changed))
            self.assertIn('learning/suggestions.md', changed)
            self.assertIn('rules/markers.txt', changed)
            self.assertEqual(command(work, 'show', 'HEAD:match.py'), original_code.strip())
            self.assertIn('Unrelated local edit', (work / 'match.py').read_text(encoding='utf-8'))
            self.assertNotIn('output/draft.md', command(work, 'ls-files').splitlines())
            adds = [args for args in calls if args[0] == 'add']
            self.assertTrue(adds)
            self.assertTrue(all('--all' not in args and '-A' not in args for args in adds))

    def test_preview_is_read_only(self):
        with repository() as (work, remote, base):
            self.add_learning(work)
            before = app.git(work, 'ls-files', '--stage', '-z').stdout
            head = remote_head(remote)
            with patch('sync.pull', side_effect=AssertionError('No pull during preview')):
                self.assertEqual(self.run_quiet(work, preview=True), 0)
            self.assertEqual(app.git(work, 'ls-files', '--stage', '-z').stdout, before)
            self.assertEqual(remote_head(remote), head)

    def test_foreign_staged_change_stops_before_pull_and_keeps_index(self):
        with repository() as (work, remote, base):
            self.add_learning(work)
            (work / 'notes.md').write_text('Unrelated staged note', encoding='utf-8')
            command(work, 'add', 'notes.md')
            before = app.git(work, 'ls-files', '--stage', '-z').stdout
            head = remote_head(remote)
            with patch('sync.pull', side_effect=AssertionError('Must stop before pull')):
                with self.assertRaisesRegex(app.SyncError, 'staged'):
                    self.run_quiet(work)
            self.assertEqual(app.git(work, 'ls-files', '--stage', '-z').stdout, before)
            self.assertEqual(remote_head(remote), head)

    def test_unpushed_foreign_commit_stops_before_pull(self):
        with repository() as (work, remote, base):
            expected = remote_head(remote)
            (work / 'notes.md').write_text('Unrelated commit', encoding='utf-8')
            command(work, 'add', 'notes.md')
            command(work, 'commit', '-m', 'Unrelated local work')
            self.add_learning(work)
            with patch('sync.pull', side_effect=AssertionError('Must stop before pull')):
                with self.assertRaisesRegex(app.SyncError, 'Неотправленный commit'):
                    self.run_quiet(work)
            self.assertEqual(remote_head(remote), expected)

    def test_rename_from_foreign_path_is_not_allowed(self):
        with repository() as (work, remote, base):
            (work / 'learning').mkdir()
            command(work, 'mv', 'shared.md', 'learning/shared.md')
            with self.assertRaisesRegex(app.SyncError, 'shared.md'):
                self.run_quiet(work, preview=True)

    def test_no_changes_creates_no_empty_commit_and_no_push(self):
        with repository() as (work, remote, base):
            original_git = app.git
            def reject_writes(root, *args, **kwargs):
                if args[0] in {'commit', 'push'}:
                    self.fail('No commit/push is needed')
                return original_git(root, *args, **kwargs)
            with patch('sync.git', side_effect=reject_writes):
                self.assertEqual(self.run_quiet(work), 0)

    def test_conflict_during_rebase_stops(self):
        self.check_pull_conflict(committed=True)

    def test_conflict_restoring_autostash_stops(self):
        self.check_pull_conflict(committed=False)

    def check_pull_conflict(self, committed):
        with repository() as (work, remote, base):
            peer = make_peer(base, remote)
            marker = Path('rules/markers.txt')
            (peer / marker).write_text('# Remote marker update\nshare an example\n', encoding='utf-8')
            command(peer, 'commit', '-am', 'Remote marker update')
            command(peer, 'push')
            expected = remote_head(remote)
            (work / marker).write_text('# Local marker update\nprovide a sample\n', encoding='utf-8')
            if committed:
                command(work, 'commit', '-am', 'Local marker update')
            with self.assertRaises(app.SyncError):
                self.run_quiet(work)
            self.assertTrue(command(work, 'ls-files', '--unmerged'))
            self.assertEqual(remote_head(remote), expected)

    def test_secret_blocks_commit_without_exposing_value(self):
        with repository() as (work, remote, base):
            private_value = 'ghp_' + 'L' * 36
            path = self.add_learning(work)
            path.write_text(private_value, encoding='utf-8')
            expected = remote_head(remote)
            with self.assertRaises(app.SyncError) as result:
                self.run_quiet(work)
            self.assertNotIn(private_value, str(result.exception))
            self.assertEqual(remote_head(remote), expected)
            self.assertEqual(command(work, 'rev-parse', 'HEAD'), expected)

    def test_push_failure_reports_commit_and_retry_does_not_duplicate_it(self):
        with repository() as (work, remote, base):
            self.add_learning(work)
            expected = remote_head(remote)
            original_git = app.git
            def fail_push(root, *args, **kwargs):
                if args[0] == 'push':
                    raise app.SyncError('Simulated push failure')
                return original_git(root, *args, **kwargs)
            with patch('sync.git', side_effect=fail_push):
                with self.assertRaises(app.SyncError) as result:
                    self.run_quiet(work)
            created = command(work, 'rev-parse', 'HEAD')
            self.assertNotEqual(created, expected)
            self.assertIn(created, str(result.exception))
            self.assertEqual(remote_head(remote), expected)
            self.assertEqual(self.run_quiet(work), 0)
            self.assertEqual(command(work, 'rev-parse', 'HEAD'), created)
            self.assertEqual(remote_head(remote), created)

    def test_commit_failure_reports_no_new_commit(self):
        with repository() as (work, remote, base):
            self.add_learning(work)
            expected = remote_head(remote)
            original_git = app.git
            def fail_commit(root, *args, **kwargs):
                if args[0] == 'commit':
                    raise app.SyncError('Simulated commit failure')
                return original_git(root, *args, **kwargs)
            with patch('sync.git', side_effect=fail_commit):
                with self.assertRaisesRegex(app.SyncError, 'не создан'):
                    self.run_quiet(work)
            self.assertEqual(command(work, 'rev-parse', 'HEAD'), expected)
            self.assertEqual(remote_head(remote), expected)

    def test_hook_cannot_publish_a_foreign_file(self):
        with repository() as (work, remote, base):
            self.add_learning(work)
            expected = remote_head(remote)
            original_git = app.git
            def hook(root, *args, **kwargs):
                if args[0] == 'commit':
                    (root / 'notes.md').write_text('Unexpected hook output', encoding='utf-8')
                    original_git(root, 'add', '--', 'notes.md')
                return original_git(root, *args, **kwargs)
            with patch('sync.git', side_effect=hook):
                with self.assertRaisesRegex(app.SyncError, 'посторонние пути'):
                    self.run_quiet(work)
            self.assertEqual(remote_head(remote), expected)
            self.assertNotEqual(command(work, 'rev-parse', 'HEAD'), expected)

    def test_allowed_deletion_is_committed(self):
        with repository() as (work, remote, base):
            path = self.add_learning(work)
            command(work, 'add', 'learning/suggestions.md')
            command(work, 'commit', '-m', 'Initial learning note')
            command(work, 'push')
            path.unlink()
            self.assertEqual(self.run_quiet(work), 0)
            self.assertNotIn('learning/suggestions.md', command(work, 'ls-files').splitlines())
            self.assertEqual(remote_head(remote), command(work, 'rev-parse', 'HEAD'))

    def test_initial_code_publication_needs_normal_sync(self):
        with repository(seed=False) as (work, remote, base):
            self.add_learning(work)
            with self.assertRaisesRegex(app.SyncError, 'обычным sync.py'):
                self.run_quiet(work)
            self.assertIsNone(remote_head(remote))


if __name__ == '__main__':
    unittest.main()

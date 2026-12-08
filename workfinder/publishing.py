"""Publish only learning results under the user's existing scoped policy."""

import subprocess

from .config import WorkFinderError


def publish_learning(settings):
    if not settings.auto_publish_learning:
        return
    paths = ["workfinder", "prompts", "AGENTS.md", "rules/runtime.yaml", ".gitignore",
             "match.py", "sync.py", "privacy.py", "requirements.txt"]
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", "workfinder/__main__.py", "prompts/analyze.md", "rules/runtime.yaml"],
                             cwd=settings.root, capture_output=True)
    clean = subprocess.run(["git", "diff", "HEAD", "--quiet", "--", *paths], cwd=settings.root, capture_output=True)
    if tracked.returncode or clean.returncode:
        raise WorkFinderError("Автопубликация обучения остановлена: сначала опубликуйте новую версию кода/AGENTS.md обычным sync.py с подтверждением. Результаты сохранены локально.")
    from sync import run_learning_sync, SyncError
    try:
        run_learning_sync(settings.root, message="Update vacancy observations and markers")
    except SyncError as error:
        raise WorkFinderError(str(error)) from error

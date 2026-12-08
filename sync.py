"""Git pull --rebase, локальный match.py, проверка файлов, подтверждение, commit и push."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from privacy import Finding, redact_text, scan_bytes, secret_findings

LEARNING_PATHS = ("learning/", "rules/", "tracker.csv", "README.md")


class SyncError(RuntimeError):
    pass


def decode(data):
    return data.decode("utf-8", errors="replace")


def git(root, *args, check=True, input_data=None):
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        literal = ["--literal-pathspecs"] if args and args[0] in {"add", "rm"} else []
        result = subprocess.run(["git", *literal, "-c", "core.quotepath=false", *args],
                                cwd=root, input=input_data, capture_output=True, env=environment, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SyncError("Git недоступен или команда не завершилась за 120 секунд.") from error
    if check and result.returncode:
        details = redact_text(decode(result.stderr or result.stdout))[0].strip()
        raise SyncError(f"Git {' '.join(args[:3])}: {details}")
    return result


def paths(data):
    return {item.decode("utf-8", errors="strict") for item in data.split(b"\0") if item}


def protected_path(name):
    parts = name.replace("\\", "/").casefold().split("/")
    directories = {".git", "inbox", ".local", ".venv", "venv", "env", "__pycache__", ".cache", "tmp", "secrets", ".secrets", "credentials", ".credentials", "keys", ".keys", "tokens", ".ssh", ".aws", ".azure"}
    patterns = (".env", ".env.*", "*.env", "*.env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", "_netrc", ".npmrc", ".pypirc", "*cookie*", "storage_state*.json", "storage-state*.json", "browser_state*.json", "browser-state*.json", "credentials*.json", "credentials*.yaml", "credentials*.yml", "credentials*.txt", "api_key*", "apikey*", "token", "token.*", "tokens.*", "secret.*", "*token*.json", "*token*.txt", "*token*.yaml", "*token*.yml", "*secret*.json", "*secret*.txt", "*secret*.yaml", "*secret*.yml", "*password*.txt", "*password*.json", "*password*.yaml", "*password*.yml", "*.pyc", "*.pyo", "*.tmp")
    return bool(set(parts[:-1]) & directories) or any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in patterns)


def check_conflicts(root):
    if git(root, "ls-files", "--unmerged", "-z").stdout:
        raise SyncError("В Git есть неразрешённые конфликты. Остановка; commit и push не выполняются.")
    for marker in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        path = Path(decode(git(root, "rev-parse", "--git-path", marker).stdout).strip())
        if not path.is_absolute():
            path = root / path
        if path.exists():
            raise SyncError("Есть незавершённый merge/rebase/cherry-pick. Завершите его вручную и повторите sync.py.")


@dataclass(frozen=True)
class Manifest:
    files: tuple[str, ...]
    deleted: tuple[str, ...]
    excluded: tuple[str, ...]


def manifest(root):
    tracked = paths(git(root, "ls-files", "--cached", "-z").stdout)
    untracked = paths(git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout)
    candidates = tracked | untracked
    payload = b"".join(name.encode("utf-8") + b"\0" for name in sorted(candidates))
    ignored = set()
    if payload:
        result = git(root, "check-ignore", "--no-index", "-z", "--stdin", check=False, input_data=payload)
        if result.returncode not in (0, 1):
            raise SyncError("Не удалось проверить .gitignore.")
        ignored = paths(result.stdout)
    ignored |= {name for name in candidates if protected_path(name)}
    selected = candidates - ignored
    files = tuple(sorted(name for name in selected if (root / name).exists() or (root / name).is_symlink()))
    deleted = tuple(sorted(name for name in selected if not (root / name).exists() and not (root / name).is_symlink()))
    return Manifest(files, deleted, tuple(sorted(tracked & ignored)))


def cloud_json_findings(data, name):
    if not (name.startswith("output/") and name.endswith(".json")):
        return []
    try:
        value = json.loads(data.decode("utf-8-sig"))
        valid = (isinstance(value, dict) and value.get("schema_version") == 2
                 and isinstance(value.get("text"), str) and bool(value["text"].strip())
                 and isinstance(value.get("text_extraction"), dict)
                 and value["text_extraction"].get("version") == 1
                 and value["text_extraction"].get("method") in {"plain_text", "json_ld", "jobposting_microdata", "article", "main", "hh_api"}
                 and "source_files" not in value)
    except (UnicodeError, ValueError):
        valid = False
    return [] if valid else [Finding(name, 0, "vacancy JSON must be regenerated by match.py (schema 2)")]


def scan_worktree(root, current):
    findings = []
    for name in current.files:
        path = root / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            findings.append(Finding(name, 0, "symlink, submodule or external path cannot be checked"))
            continue
        data = path.read_bytes()
        findings.extend(scan_bytes(data, name))
        findings.extend(cloud_json_findings(data, name))
    return findings


def tree_entries(root, revision=None):
    if revision is None:
        raw = git(root, "ls-files", "--stage", "-z").stdout
    else:
        raw = git(root, "ls-tree", "-r", "-z", "--full-tree", revision).stdout
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        info, name = entry.split(b"\t", 1)
        mode, kind_or_oid, oid_or_stage = info.decode("ascii").split()
        oid = kind_or_oid if revision is None else oid_or_stage
        if revision is None and oid_or_stage != "0":
            raise SyncError("В индексе Git есть конфликт.")
        yield mode, oid, name.decode("utf-8")


def scan_git_tree(root, revision=None, seen=None):
    findings = []
    seen = seen if seen is not None else set()
    for mode, oid, name in tree_entries(root, revision):
        label = name if revision is None else f"history:{revision[:10]}/{name}"
        if protected_path(name):
            findings.append(Finding(label, 0, "private or ignored path in Git tree"))
            continue
        if mode != "100644" and mode != "100755":
            findings.append(Finding(label, 0, "symlink or submodule cannot be checked"))
            continue
        if (oid, name) in seen:
            continue
        seen.add((oid, name))
        data = git(root, "cat-file", "blob", oid).stdout
        findings.extend(scan_bytes(data, label))
        # Historical output may predate schema 2; secrets are still checked there.
        if revision is None:
            findings.extend(cloud_json_findings(data, name))
    return findings


def pending_commits(root):
    head = git(root, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode:
        return []
    upstream = git(root, "rev-parse", "--verify", "@{upstream}", check=False)
    revision = "@{upstream}..HEAD" if upstream.returncode == 0 else "HEAD"
    return decode(git(root, "rev-list", revision).stdout).splitlines()


def scan_pending_history(root):
    findings, seen = [], set()
    for revision in pending_commits(root):
        findings.extend(scan_git_tree(root, revision, seen))
    return findings


def show_findings(findings):
    if findings:
        print("Проверка не пройдена; значения секретов скрыты:")
        for item in sorted(set(findings), key=lambda entry: (entry.path, entry.line, entry.kind)):
            print(f"  {json.dumps(item.path, ensure_ascii=False)}:{item.line}: {item.kind}")
        raise SyncError("Исправьте отмеченные файлы. Публикация остановлена.")


def fingerprint(root, current):
    digest = hashlib.sha256()
    digest.update(git(root, "rev-parse", "--verify", "HEAD", check=False).stdout)
    digest.update(git(root, "ls-files", "--stage", "-z").stdout)
    digest.update(repr(current).encode("utf-8"))
    for name in current.files:
        path = root / name
        digest.update(name.encode("utf-8"))
        digest.update(str(path.stat().st_mode).encode("ascii"))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.digest()


def show_review(root, current):
    print("Файлы, которые будут в репозитории после commit:")
    for name in current.files:
        print("  " + json.dumps(name, ensure_ascii=False))
    for name in current.deleted:
        print("  Удаление: " + json.dumps(name, ensure_ascii=False))
    for name in current.excluded:
        print("  Исключение из Git, локальный файл остаётся: " + json.dumps(name, ensure_ascii=False))
    print("Изменения:")
    status = git(root, "status", "--short", "--untracked-files=all").stdout
    print(redact_text(decode(status))[0].rstrip() or "  Нет изменений файлов.")


def remote_target(root):
    branch = decode(git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout).strip()
    if not branch:
        raise SyncError("Detached HEAD: переключитесь на ветку перед синхронизацией.")
    remotes = decode(git(root, "remote").stdout).splitlines()
    remote = decode(git(root, "config", "--get", f"branch.{branch}.remote", check=False).stdout).strip()
    if not remote:
        if len(remotes) != 1:
            raise SyncError("Нужен один настроенный remote либо upstream текущей ветки.")
        remote = remotes[0]
    if remote not in remotes:
        raise SyncError("Upstream не указывает на настроенный remote.")
    target = decode(git(root, "config", "--get", f"branch.{branch}.merge", check=False).stdout).strip()
    target = target.removeprefix("refs/heads/") or branch
    urls = (decode(git(root, "remote", "get-url", "--all", remote).stdout).splitlines()
            + decode(git(root, "remote", "get-url", "--push", "--all", remote).stdout).splitlines())
    for url in urls:
        if secret_findings(url, "Git remote URL"):
            raise SyncError("Remote URL содержит встроенные учётные данные. Настройте credential manager или SSH.")
    return remote, target


def pull(root):
    remote, target = remote_target(root)
    refs = git(root, "ls-remote", "--heads", remote, "refs/heads/" + target).stdout
    if refs.strip():
        print("Выполняю git pull --rebase --autostash…", flush=True)
        result = git(root, "pull", "--rebase", "--autostash", remote, target)
        print(redact_text(decode(result.stdout))[0].rstrip())
        check_conflicts(root)
    else:
        print("Удалённой ветки пока нет: pull пропущен, первый push возможен после подтверждения.")
    return remote, target


def is_learning_path(name):
    return name in {"tracker.csv", "README.md"} or name.startswith(("learning/", "rules/"))


def check_learning_scope(root):
    if git(root, "rev-parse", "--verify", "HEAD", check=False).returncode or git(root, "rev-parse", "--verify", "@{upstream}", check=False).returncode:
        raise SyncError("Для автопубликации обучения сначала опубликуйте проект обычным sync.py и настройте upstream.")
    changed = paths(git(root, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout)
    foreign = sorted(name for name in changed if not is_learning_path(name))
    if foreign:
        names = ", ".join(json.dumps(name, ensure_ascii=False) for name in foreign)
        raise SyncError("В индексе есть посторонние staged-изменения: " + names + ". Индекс не изменён.")
    for revision in pending_commits(root):
        changed = paths(git(root, "diff-tree", "--root", "--no-commit-id", "--name-only", "--no-renames", "-z", "-r", "-m", revision).stdout)
        foreign = sorted(name for name in changed if not is_learning_path(name))
        if foreign:
            names = ", ".join(json.dumps(name, ensure_ascii=False) for name in foreign)
            raise SyncError(f"Неотправленный commit {revision[:10]} затрагивает посторонние пути: {names}. Используйте обычную синхронизацию.")


def learning_manifest(root):
    full = manifest(root)
    selected = Manifest(*(tuple(name for name in group if is_learning_path(name))
                          for group in (full.files, full.deleted, full.excluded)))
    if selected.excluded:
        raise SyncError("В путях обучения есть отслеживаемые игнорируемые файлы. Исключите их из индекса вручную или обычным sync.py.")
    return selected


def show_learning_review(root, current):
    print("Автопубликация обучения: только learning/, rules/, tracker.csv и README.md.")
    for name in current.files:
        print("  " + json.dumps(name, ensure_ascii=False))
    for name in current.deleted:
        print("  Удаление: " + json.dumps(name, ensure_ascii=False))
    status = git(root, "status", "--short", "--untracked-files=all", "--", *LEARNING_PATHS).stdout
    print("Изменения в разрешённых путях:")
    print(redact_text(decode(status))[0].rstrip() or "  Нет изменений.")


def run_learning_sync(root, preview=False, message="Update vacancy learning"):
    """Авторизация пользователя ограничена результатами обучения, включая всю исходящую историю."""
    root = root.resolve()
    created_commit = None
    try:
        actual = Path(decode(git(root, "rev-parse", "--show-toplevel").stdout).strip()).resolve()
        if actual != root:
            raise SyncError("sync.py должен находиться в корне отдельного Git-репозитория.")
        check_conflicts(root)
        check_learning_scope(root)
        remote, target = remote_target(root)
        destination = decode(git(root, "remote", "get-url", "--push", remote).stdout).strip()
        print(f"Получатель: {destination}; ветка: {target}.")
        if not preview:
            remote, target = pull(root)
            check_learning_scope(root)
        current = learning_manifest(root)
        show_learning_review(root, current)
        show_findings(scan_worktree(root, current) + scan_pending_history(root))
        print(f"Проверено файлов обучения: {len(current.files)}; секретов не обнаружено.")
        if preview:
            print("Только просмотр обучения: pull, staging, commit и push не запускались.")
            return 0
        before = fingerprint(root, current)
        check_conflicts(root)
        check_learning_scope(root)
        reviewed = learning_manifest(root)
        if fingerprint(root, reviewed) != before:
            raise SyncError("Файлы обучения или индекс изменились во время проверки; повторите запуск.")
        selected = list(reviewed.files + reviewed.deleted)
        for start in range(0, len(selected), 100):
            git(root, "add", "--", *selected[start:start + 100])
        # A parallel git add or a hook must not broaden the authorised scope.
        check_learning_scope(root)
        show_findings(scan_git_tree(root))
        difference = git(root, "diff", "--cached", "--quiet", check=False)
        if difference.returncode == 1:
            head_before = git(root, "rev-parse", "HEAD").stdout
            try:
                result = git(root, "commit", "-m", message)
                print(redact_text(decode(result.stdout))[0].rstrip())
            finally:
                head_after = git(root, "rev-parse", "--verify", "HEAD", check=False)
                if head_after.returncode == 0 and head_after.stdout != head_before:
                    created_commit = decode(head_after.stdout).strip()
            print("Создан локальный commit: " + str(created_commit))
        elif difference.returncode:
            raise SyncError("Не удалось проверить индекс Git.")
        if not pending_commits(root):
            print("Изменений и ожидающих коммитов обучения нет; пустой commit и push не выполняются.")
            return 0
        check_conflicts(root)
        check_learning_scope(root)
        show_findings(scan_pending_history(root))
        print("Выполняю git push результатов обучения…", flush=True)
        result = git(root, "push", "--set-upstream", remote, "HEAD:refs/heads/" + target)
        print(redact_text(decode(result.stdout))[0].rstrip())
        print("Обучение опубликовано.")
        return 0
    except (SyncError, OSError, ValueError, UnicodeError, KeyboardInterrupt) as error:
        state = ("В этом запуске создан локальный commit " + created_commit + "; он сохранён локально."
                 if created_commit else "В этом запуске новый локальный commit не создан.")
        raise SyncError(f"{error}\n{state} Успешный push не выполнен.") from error


def run_sync(root, preview=False, message="Sync HH assistant files", confirm=input):
    root = root.resolve()
    actual = Path(decode(git(root, "rev-parse", "--show-toplevel").stdout).strip()).resolve()
    if actual != root:
        raise SyncError("sync.py должен находиться в корне отдельного Git-репозитория.")
    check_conflicts(root)
    remote, target = remote_target(root)
    destination = decode(git(root, "remote", "get-url", "--push", remote).stdout).strip()
    print(f"Получатель: {destination}; ветка: {target}.")
    if not preview:
        remote, target = pull(root)
        print("Запускаю локальный match.py…", flush=True)
        environment = dict(os.environ, PYTHONUTF8="1")
        result = subprocess.run([sys.executable, "-B", str(root / "match.py")], cwd=root, env=environment)
        if result.returncode:
            raise SyncError("match.py завершился с ошибкой. Commit и push не выполняются.")
    current = manifest(root)
    findings = scan_worktree(root, current) + scan_pending_history(root)
    show_review(root, current)
    show_findings(findings)
    print(f"Проверено файлов: {len(current.files)}; признаков паролей и токенов не найдено.")
    if preview:
        print("Только просмотр: pull, match.py, staging, commit и push не запускались.")
        return 0
    before = fingerprint(root, current)
    try:
        answer = confirm('Создать commit и выполнить push перечисленных файлов? Введите «да»: ')
    except EOFError:
        answer = ""
    if answer.strip().casefold() != "да":
        print("Отменено. Commit и push не выполнены.")
        return 0
    check_conflicts(root)
    reviewed = manifest(root)
    if fingerprint(root, reviewed) != before:
        raise SyncError("После показа списка файлы или HEAD изменились. Повторите sync.py и проверьте новый список.")
    show_findings(scan_worktree(root, reviewed))
    for name in reviewed.excluded:
        git(root, "rm", "--cached", "--ignore-unmatch", "--", name)
    selected = list(reviewed.files + reviewed.deleted)
    for start in range(0, len(selected), 100):
        git(root, "add", "--all", "--", *selected[start:start + 100])
    show_findings(scan_git_tree(root))
    difference = git(root, "diff", "--cached", "--quiet", check=False)
    if difference.returncode == 1:
        print(redact_text(decode(git(root, "commit", "-m", message).stdout))[0].rstrip())
    elif difference.returncode:
        raise SyncError("Не удалось проверить индекс Git.")
    else:
        print("Новых изменений для commit нет.")
    # Also check committed content in case a commit hook changed the index.
    show_findings(scan_pending_history(root))
    print("Выполняю git push…", flush=True)
    result = git(root, "push", "--set-upstream", remote, "HEAD:refs/heads/" + target)
    print(redact_text(decode(result.stdout))[0].rstrip())
    print("Синхронизация завершена.")
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="Показать файлы и проверить секреты без pull, match.py и записи в Git")
    parser.add_argument("--learning", action="store_true", help="Без подтверждения опубликовать только learning/, rules/, tracker.csv и README.md")
    parser.add_argument("-m", "--message", help="Сообщение commit")
    args = parser.parse_args()
    try:
        root = Path(__file__).resolve().parent
        if args.learning:
            return run_learning_sync(root, args.preview, args.message or "Update vacancy learning")
        return run_sync(root, args.preview, args.message or "Sync HH assistant files")
    except (SyncError, OSError, UnicodeError, ValueError, KeyboardInterrupt) as error:
        print("ОСТАНОВКА: " + redact_text(str(error))[0], file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import uuid

from match import atomic_write
from .config import WorkFinderError, private_dir


def now():
    return datetime.now(timezone(timedelta(hours=4))).isoformat(timespec="seconds")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise WorkFinderError("Файл блокировки не может быть символической ссылкой.")
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise WorkFinderError("Другой процесс уже использует этот сеанс/файл. Параллельный запуск запрещён.") from error
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class Store:
    def __init__(self, root):
        self.folder = private_dir(root)
        self.folder.mkdir(exist_ok=True)
        self.path = self.folder / "state.json"
        if self.path.is_symlink():
            raise WorkFinderError("state.json не может быть символической ссылкой.")

    def read(self):
        if not self.path.exists():
            return {"version": 1, "sessions": {}, "actions": {}, "questions": {}, "feedback": {}}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if value.get("version") != 1 or any(not isinstance(value.get(key), dict) for key in ("sessions", "actions", "questions", "feedback")):
                raise ValueError("Invalid state")
            return value
        except (ValueError, TypeError) as error:
            raise WorkFinderError("Повреждён .local/state.json; файл не перезаписан.") from error

    @contextmanager
    def transaction(self):
        with file_lock(self.folder / "state.lock"):
            state = self.read()
            yield state
            atomic_write(self.path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")

    def create_session(self, settings, autopilot, resume=None):
        with self.transaction() as state:
            if resume:
                session = state["sessions"].get(resume)
                if session is None:
                    raise WorkFinderError("Неизвестный ID сеанса.")
                if session["policy_hash"] != settings.policy_hash():
                    raise WorkFinderError("Правила изменились. Начните новый сеанс; старые действия остаются в журнале.")
                session["autopilot"] = bool(autopilot)
                session["status"] = "running"
                session["updated_at"] = now()
            else:
                identifier = uuid.uuid4().hex[:16]
                session = {"id": identifier, "created_at": now(), "updated_at": now(), "status": "running",
                           "policy_hash": settings.policy_hash(), "autopilot": bool(autopilot),
                           "limits": {"application": settings.applications, "message": settings.messages},
                           "jobs": {}, "chat_targets": {}}
                state["sessions"][identifier] = session
            return dict(session)

    def update_session(self, identifier, **values):
        with self.transaction() as state:
            state["sessions"][identifier].update(values, updated_at=now())

    def job(self, run_id, vacancy_id, status, **details):
        with self.transaction() as state:
            state["sessions"][run_id]["jobs"][vacancy_id] = {"status": status, "updated_at": now(), **details}

    def remember_chat(self, run_id, vacancy_id, url):
        with self.transaction() as state:
            state["sessions"][run_id]["chat_targets"][vacancy_id] = url

    def reserve(self, run_id, kind, key, **details):
        if kind not in {"application", "message"}:
            raise WorkFinderError("Неизвестный тип внешнего действия.")
        with self.transaction() as state:
            session = state["sessions"][run_id]
            if not session["autopilot"]:
                raise WorkFinderError("Отправка разрешена только с --autopilot.")
            for action in state["actions"].values():
                if action["kind"] == kind and action["key"] == key and action["status"] in {"pending", "uncertain", "confirmed"}:
                    return None
            used = sum(action["run_id"] == run_id and action["kind"] == kind and action["status"] in {"pending", "uncertain", "confirmed"}
                       for action in state["actions"].values())
            if used >= session["limits"][kind]:
                raise WorkFinderError("Достигнут лимит сеанса: " + kind)
            identifier = uuid.uuid4().hex
            state["actions"][identifier] = {"id": identifier, "run_id": run_id, "kind": kind,
                                            "key": key, "status": "pending", "created_at": now(), **details}
            return identifier

    def finish_action(self, identifier, status, proof=""):
        if status not in {"confirmed", "failed", "uncertain"}:
            raise WorkFinderError("Недопустимый результат действия.")
        with self.transaction() as state:
            state["actions"][identifier].update(status=status, proof=proof, updated_at=now())

    def question(self, vacancy_id, text, context=""):
        identifier = digest(vacancy_id + "\n" + text.strip().casefold())[:16]
        with self.transaction() as state:
            state["questions"].setdefault(identifier, {"id": identifier, "vacancy_id": vacancy_id, "text": text,
                                                       "context": context, "answer": None, "created_at": now()})
        return identifier

    def answer(self, identifier, answer):
        from privacy import secret_findings
        if not answer.strip() or secret_findings(answer, "user answer"):
            raise WorkFinderError("Пустой ответ или возможный секрет: ответ не сохранён.")
        with self.transaction() as state:
            if identifier not in state["questions"]:
                raise WorkFinderError("Неизвестный ID вопроса.")
            state["questions"][identifier].update(answer=answer.strip(), answered_at=now())

    def usage(self, run_id):
        state = self.read()
        return {kind: sum(action["run_id"] == run_id and action["kind"] == kind and action["status"] in {"pending", "uncertain", "confirmed"}
                          for action in state["actions"].values()) for kind in ("application", "message")}

    def owned(self, vacancy_id):
        return any(action.get("vacancy_id") == vacancy_id and action["kind"] == "application" and action["status"] == "confirmed"
                   for action in self.read()["actions"].values())

    def outstanding(self, vacancy_id):
        return [action for action in self.read()["actions"].values()
                if action.get("vacancy_id") == vacancy_id and action["status"] in {"pending", "uncertain"}]

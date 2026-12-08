from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
from urllib.parse import urlsplit

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class WorkFinderError(RuntimeError):
    pass


def hh_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower()
        return url.scheme == "https" and not url.username and not url.password and url.port in (None, 443) and (host == "hh.ru" or host.endswith(".hh.ru"))
    except ValueError:
        return False


def private_dir(root: Path) -> Path:
    root = root.resolve()
    path = root / ".local"
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise WorkFinderError(".local должен быть обычной папкой внутри проекта.")
    return path


@dataclass(frozen=True)
class Settings:
    root: Path
    applications: int
    messages: int
    vacancies: int
    channel: str
    headless: bool
    browser_timeout: int
    max_steps: int
    api_base: str
    api_timeout: int
    user_agent: str
    codex_command: str
    codex_model: str | None
    codex_timeout: int
    auto_publish_learning: bool = True

    @property
    def private(self):
        return private_dir(self.root)

    def policy_hash(self):
        digest = hashlib.sha256()
        names = ["rules/" + name for name in ("runtime.yaml", "search.yaml", "blacklist.txt", "whitelist.txt")]
        names += ["AGENTS.md", "profile/facts.md", "profile/resume.md"]
        names += ["prompts/" + name + ".md" for name in ("analyze", "verify", "form", "chat")]
        for name in names:
            path = self.root / name
            digest.update(name.encode())
            digest.update(path.read_bytes() if path.exists() else b"<missing>")
        return digest.hexdigest()


def load_settings(root: Path = PROJECT_ROOT) -> Settings:
    root = root.resolve()
    path = root / "rules/runtime.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("Нужен version: 1")
        limits, browser, api, codex = (data[key] for key in ("limits", "browser", "api", "codex"))
        integers = [limits["applications"], limits["messages"], limits["vacancies"], browser["timeout_ms"], browser["max_steps"], api["timeout_seconds"], codex["timeout_seconds"]]
        if any(type(value) is not int or value <= 0 for value in integers):
            raise ValueError("Лимиты и таймауты должны быть положительными целыми числами")
        if type(browser["headless"]) is not bool or browser["channel"] not in {"chrome", "chromium"}:
            raise ValueError("Недопустимые настройки браузера")
        if api["base_url"].rstrip("/") != "https://api.hh.ru":
            raise ValueError("Разрешён только официальный HH API")
        if not isinstance(codex["command"], str) or not codex["command"].strip():
            raise ValueError("Не указан Codex CLI")
        if codex.get("model") is not None and not isinstance(codex["model"], str):
            raise ValueError("model должен быть строкой или null")
        if type(data.get("auto_publish_learning", True)) is not bool:
            raise ValueError("auto_publish_learning должен быть bool")
        private_dir(root)
        return Settings(root, *integers[:3], browser["channel"], browser["headless"], *integers[3:5],
                        api["base_url"].rstrip("/"), integers[5], str(api["user_agent"]),
                        codex["command"], codex.get("model"), integers[6], data.get("auto_publish_learning", True))
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        raise WorkFinderError(f"Некорректный rules/runtime.yaml: {error}") from error

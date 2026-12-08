"""File-backed HH assistant. External sends require run --autopilot."""

import argparse
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from privacy import redact_text
from .config import PROJECT_ROOT, WorkFinderError, load_settings
from .storage import Store, file_lock


def vacancy_id(value):
    match = re.fullmatch(r"(?:hh_)?(\d+)", value) or re.fullmatch(r"https://(?:[\w-]+\.)?hh\.ru/vacancy/(\d+)/?(?:\?[^\s]*)?", value)
    if not match:
        raise argparse.ArgumentTypeError("Нужен ID HH или ссылка https://hh.ru/vacancy/<id>")
    return "hh_" + match.group(1)


def doctor(settings):
    from .codex import cli_command, child_environment
    from .profile import FactBook
    from .matching import Matcher
    problems = []
    print("Python: " + sys.version.split()[0])
    for package in ("yaml", "playwright", "jsonschema"):
        present = importlib.util.find_spec(package) is not None
        print(package + ": " + ("OK" if present else "не установлен"))
        if not present:
            problems.append(package)
    try:
        command = cli_command(settings.codex_command)
        result = subprocess.run(command + ["login", "status"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", env=child_environment(), timeout=20)
        print("Codex CLI: " + ("вход выполнен" if result.returncode == 0 else "выполните codex login"))
        if result.returncode:
            problems.append("Codex login")
    except (WorkFinderError, OSError, subprocess.TimeoutExpired) as error:
        print("Codex CLI: " + str(error))
        problems.append("Codex CLI")
    chrome = [Path(os.environ.get(name, "C:/")) / suffix for name, suffix in (
        ("PROGRAMFILES", "Google/Chrome/Application/chrome.exe"),
        ("PROGRAMFILES(X86)", "Google/Chrome/Application/chrome.exe"),
        ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe"))]
    found = next((str(path) for path in chrome if path.is_file()), shutil.which("google-chrome"))
    print("Chrome: " + (found or "не найден; установите Chrome либо playwright install chromium"))
    if settings.channel == "chrome" and not found:
        problems.append("Chrome")
    facts = FactBook(settings.root)
    print("Контакты: " + str(facts.contacts()))
    print("Резюме HH: " + (facts.resume_url() or "не указано"))
    print("HH API: " + ("токен есть (значение скрыто)" if os.environ.get("HH_ACCESS_TOKEN") else "токена нет; браузерный резерв"))
    matcher = Matcher(settings.root)
    print(f"Порог: {matcher.rules['threshold']}; лимиты: {settings.applications} откликов / {settings.messages} сообщений.")
    print("Профиль браузера: " + str(settings.private / "browser-profile"))
    print("Вакансий в output/: " + str(len(list((settings.root / "output").glob("hh_*.json")))))
    if not all(facts.contacts().values()) or not facts.resume_url():
        problems.append("profile/facts.md")
    print("Диагностика не открывает HH и не вызывает модель.")
    return int(bool(problems))


def login(settings):
    if not sys.stdin.isatty():
        raise WorkFinderError("Запустите login в своём терминале: вход, пароль, OTP и CAPTCHA вводите в открывшемся Chrome сами.")
    from .browser import Browser
    with file_lock(settings.private / "agent.lock"), Browser(settings) as browser:
        # Opening the home page is intentional: authentication UI belongs to the user.
        # Leave manual SSO/login redirects to the person controlling this window.
        browser.context.unroute("**/*", browser._route)
        browser.page.goto("https://hh.ru", wait_until="domcontentloaded")
        print("Войдите в HH в отдельном окне Chrome. Личный профиль Chrome не используется.")
        input("После завершения входа нажмите Enter здесь: ")
        browser.check_human_step()
        print("Профиль сохранён локально. При отклике помощник дополнительно проверит собственное резюме.")
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT, help="Корень проекта")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Локальная диагностика без обращений к HH")
    sub.add_parser("login", help="Ручной вход в отдельном Chrome")
    run = sub.add_parser("run", help="Поиск, письма и явно включаемый автопилот")
    run.add_argument("--source", choices=("auto", "api", "browser", "cached"), default="auto")
    run.add_argument("--autopilot", action="store_true", help="Разрешить отправку в пределах сеанса")
    run.add_argument("--resume", metavar="SESSION_ID", help="Продолжить сеанс с прежними счётчиками")
    run.add_argument("--vacancy", type=vacancy_id, action="append", default=[], help="ID/ссылка; можно повторять. Разрешает чат именно этой вакансии")
    sub.add_parser("questions", help="Неотвеченные вопросы")
    sub.add_parser("sessions", help="Сеансы и использованные лимиты")
    answer = sub.add_parser("answer", help="Ответ пользователя для конкретной вакансии")
    answer.add_argument("id")
    answer.add_argument("text")
    feedback = sub.add_parser("feedback", help="Обратная связь по письму")
    feedback.add_argument("vacancy", type=vacancy_id)
    feedback.add_argument("label", choices=("approve", "reject", "interview"))
    feedback.add_argument("--note", default="")
    resolve = sub.add_parser("resolve", help="После ручной проверки разрешить неизвестный исход отправки")
    resolve.add_argument("action_id")
    resolve.add_argument("--result", choices=("sent", "not-sent"), required=True)
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.root)
        if args.command == "doctor":
            return doctor(settings)
        if args.command == "login":
            return login(settings)
        if args.command == "run":
            from .workflow import Workflow
            workflow = Workflow(settings)
            identifier = workflow.run(args.source, args.autopilot, args.resume, args.vacancy)
            return int(workflow.store.read()["sessions"][identifier]["status"] != "completed")
        store = Store(settings.root)
        if args.command == "answer":
            store.answer(args.id, args.text)
            print("Ответ сохранён для этой вакансии. Повторите run --resume <сеанс> с тем же --vacancy при необходимости.")
        elif args.command == "questions":
            for value in store.read()["questions"].values():
                if value["answer"] is None:
                    print(f"{value['id']} / {value['vacancy_id']}: {value['text']}")
        elif args.command == "sessions":
            for value in store.read()["sessions"].values():
                print(f"{value['id']}: {value['status']}; {store.usage(value['id'])}; {value['created_at']}")
        elif args.command == "feedback":
            from .memory import Memory
            Memory(settings, store).feedback(args.vacancy, args.label, args.note)
            print("Обратная связь сохранена локально; отправка сама по себе не считается удачным письмом.")
        elif args.command == "resolve":
            with file_lock(settings.private / "agent.lock"):
                action = store.read()["actions"].get(args.action_id)
                if not action or action["status"] not in {"pending", "uncertain"}:
                    raise WorkFinderError("Нет такого неподтверждённого действия.")
                store.finish_action(args.action_id, "confirmed" if args.result == "sent" else "failed", "Пользователь явно подтвердил ручную проверку: " + args.result)
                print("Результат ручной проверки сохранён.")
        return 0
    except (WorkFinderError, OSError, ValueError, KeyboardInterrupt) as error:
        print("ОСТАНОВКА: " + redact_text(str(error))[0], file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

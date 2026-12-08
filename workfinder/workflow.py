from __future__ import annotations

from contextlib import ExitStack
import json
import re

from match import atomic_write, norm, load_markers
from .browser import Browser, NeedsUser, ExternalForm
from .codex import Codex, validate_analysis, validate_plan
from .config import WorkFinderError
from .matching import Matcher
from .memory import Memory
from .profile import FactBook
from .publishing import publish_learning
from .sources import HHAPI, PlatformPause, SourceUnavailable, cached
from .storage import Store, digest, file_lock


class Workflow:
    def __init__(self, settings, codex=None, browser_factory=Browser, api=None, publisher=publish_learning):
        self.settings = settings
        self.store = Store(settings.root)
        self.matcher = Matcher(settings.root)
        self.codex = codex or Codex(settings)
        self.browser_factory = browser_factory
        self.api = api or HHAPI(settings)
        self.memory = Memory(settings, self.store)
        self.browser = None
        self.stack = None
        self.session = None
        self.explicit = set()
        self.added_markers = []
        self.learned = False
        self.publisher = publisher

    def get_browser(self):
        if self.browser is None:
            self.browser = self.stack.enter_context(self.browser_factory(self.settings))
        return self.browser

    def guard(self):
        if self.session["policy_hash"] != self.settings.policy_hash():
            raise PlatformPause("Правила изменились во время сеанса. Отправка остановлена.")

    def question(self, vacancy, text, context=""):
        identifier = self.store.question(vacancy["id"], text, context)
        print(f"Вопрос {identifier} ({vacancy['id']}): {text}")
        return identifier

    def sources(self, source, identifiers):
        queries = list(dict.fromkeys(query for role in self.matcher.rules["roles"] for query in role["queries"]))
        if source == "cached":
            yield from cached(self.settings.root, identifiers)
        elif source == "browser":
            yield from self.get_browser().collect(queries, self.settings.vacancies, self.matcher.markers, identifiers)
        else:
            try:
                yield from self.api.collect(queries, self.settings.vacancies, identifiers)
            except SourceUnavailable as error:
                if source == "api":
                    raise
                print(str(error))
                yield from self.get_browser().collect(queries, self.settings.vacancies, self.matcher.markers, identifiers)

    def run(self, source="auto", autopilot=False, resume=None, identifiers=()):
        self.explicit = set(identifiers)
        with file_lock(self.settings.private / "agent.lock"), ExitStack() as stack:
            self.stack = stack
            self.session = self.store.create_session(self.settings, autopilot, resume)
            run_id = self.session["id"]
            print(f"Сеанс {run_id}: {'АВТОПИЛОТ' if autopilot else 'ЧЕРНОВИКИ'}; пределы {self.session['limits']}.")
            seen = set()
            try:
                for vacancy in self.sources(source, identifiers):
                    if vacancy["id"] in seen:
                        continue
                    seen.add(vacancy["id"])
                    if len(seen) > self.settings.vacancies:
                        break
                    self.guard()
                    if autopilot and self.store.usage(run_id)["application"] >= self.session["limits"]["application"]:
                        print("Достигнут лимит откликов; оставшиеся вакансии будут доступны в следующем сеансе.")
                        break
                    try:
                        self.process(vacancy, autopilot)
                    except PlatformPause:
                        raise
                    except ExternalForm as error:
                        self.store.job(run_id, vacancy["id"], "external_form", reason=str(error))
                        self.matcher.track(vacancy, "нужна анкета", str(error))
                    except Exception as error:
                        self.store.job(run_id, vacancy["id"], "needs_user", reason=str(error))
                        self.question(vacancy, "Проверьте обработку вакансии: " + str(error))
                        print(vacancy["id"] + ": нужна проверка; другие вакансии продолжаются.")
                if autopilot:
                    self.follow_chats()
                self.store.update_session(run_id, status="completed")
            except (Exception, KeyboardInterrupt) as error:
                self.store.update_session(run_id, status="paused", reason=str(error))
                print("Сеанс приостановлен: " + str(error))
            finally:
                self.report(run_id)
                self.browser = None
                self.stack = None
        if self.learned:
            try:
                self.publisher(self.settings)
            except WorkFinderError as error:
                self.store.update_session(run_id, status="paused", reason=str(error))
                print("Публикация остановлена: " + str(error))
                self.report(run_id)
        return run_id

    def process(self, original, autopilot):
        vacancy = self.matcher.evaluate(original)
        self.matcher.save(vacancy)
        self.matcher.track(vacancy)
        if original.get("_archived") or original.get("_has_test"):
            reason = "Вакансия архивирована" if original.get("_archived") else "Вакансия требует теста; оставлена пользователю"
            self.store.job(self.session["id"], vacancy["id"], "skipped", reason=reason)
            return
        facts = FactBook(self.settings.root, self.store, vacancy["id"])
        analysis = self.codex.analyze(vacancy, facts, self.memory.examples(vacancy))
        self.added_markers.extend(self.memory.observe(vacancy, analysis, self.matcher.rules))
        self.learned = True
        self.matcher.markers = load_markers(self.settings.root)
        vacancy = self.matcher.evaluate(vacancy)
        self.matcher.save(vacancy)
        atomic_write(self.settings.private / "analysis" / f"{vacancy['id']}.json", json.dumps(analysis, ensure_ascii=False, indent=2) + "\n")
        if vacancy["decision"] != "подходит" or vacancy["score"] < self.matcher.rules["threshold"]:
            self.store.job(self.session["id"], vacancy["id"], "skipped", reason="; ".join(vacancy["reasons"]))
            print(f"{vacancy['id']}: {vacancy['decision']} ({vacancy['score']}/100)")
            return
        for text in analysis["questions"]:
            self.question(vacancy, text)
        for request in analysis["requests"]:
            if request["kind"] in {"ai_check", "sensitive", "test"}:
                self.question(vacancy, "Проверьте просьбу работодателя (" + request["kind"] + "): " + request["text"])
                if request["kind"] == "sensitive":
                    self.matcher.track(vacancy, "подозрительная", request["text"])
        if not validate_analysis(analysis, vacancy, facts):
            self.store.job(self.session["id"], vacancy["id"], analysis["decision"] if analysis["decision"] != "ready" else "skipped",
                           reason="Требования, просьбы или неизвестные сведения требуют проверки", requirements=analysis["requirements"])
            return
        self.codex.verify(analysis, facts, {"kind": "letter", "vacancy": vacancy})
        analysis["_verified"] = True
        atomic_write(self.settings.private / "analysis" / f"{vacancy['id']}.json", json.dumps(analysis, ensure_ascii=False, indent=2) + "\n")
        letter = analysis["letter"].strip()
        atomic_write(self.settings.root / "output" / f"{vacancy['id']}.md", letter + "\n")
        previous = __import__("match").read_tracker(self.settings.root / "tracker.csv")
        if previous[vacancy["id"]]["статус"] in {"подходит", "ниже порога", "проверить"}:
            self.matcher.track(vacancy, "черновик")
        self.store.job(self.session["id"], vacancy["id"], "draft", letter_path=f"output/{vacancy['id']}.md")
        if not autopilot:
            return
        self.apply(vacancy, letter, facts)

    def reconcile(self, vacancy):
        browser = self.get_browser()
        pending = self.store.outstanding(vacancy["id"])
        for action in pending:
            if action["kind"] == "application":
                browser.open(vacancy["url"])
                browser.job_identity(vacancy)
                if browser.status() == "confirmed":
                    self.store.finish_action(action["id"], "confirmed", "Проверено в HH после возобновления")
                else:
                    raise NeedsUser("Исход предыдущего отклика неизвестен. Проверьте HH и используйте resolve для действия " + action["id"])
            else:
                browser.open_chat(vacancy)
                if browser.message_exists(action["text"]):
                    self.store.finish_action(action["id"], "confirmed", "Сообщение найдено в чате HH")
                else:
                    raise NeedsUser("Исход сообщения неизвестен. Проверьте чат и используйте resolve для действия " + action["id"])

    def apply(self, vacancy, letter, facts):
        self.guard()
        self.reconcile(vacancy)
        browser = self.get_browser()
        resume_url = facts.resume_url()
        if not resume_url:
            self.question(vacancy, "Какое резюме HH использовать? Добавьте подтверждённую ссылку в профиль.")
            return
        browser.ensure_resume(vacancy, resume_url)
        key = vacancy["id"] + ":" + resume_url
        reservation = self.store.reserve(self.session["id"], "application", key, vacancy_id=vacancy["id"], resume_url=resume_url)
        if reservation is None:
            if self.store.owned(vacancy["id"]) or vacancy["id"] in self.explicit:
                self.chat(vacancy, letter, send_letter=True)
            return
        confirmed = False
        letter_in_form = False
        try:
            result = browser.start_application(vacancy)
            if result == "existing":
                self.store.finish_action(reservation, "failed", "Отклик существовал до действия; новый не отправлялся")
                if self.store.owned(vacancy["id"]) or vacancy["id"] in self.explicit:
                    self.chat(vacancy, letter, send_letter=True)
                else:
                    self.store.job(self.session["id"], vacancy["id"], "already_applied", reason="Источник старого отклика не подтверждён; чат не затронут")
                return
            for _ in range(self.settings.max_steps):
                self.guard()
                if result == "confirmed":
                    self.store.finish_action(reservation, "confirmed", browser.page.url)
                    confirmed = True
                    break
                if result == "reviewed":
                    self.store.finish_action(reservation, "failed", "HH сообщил, что отклик уже просмотрен")
                    if self.store.owned(vacancy["id"]) or vacancy["id"] in self.explicit:
                        self.chat(vacancy, letter, send_letter=True)
                    return
                if result != "form":
                    raise NeedsUser("HH не подтвердил отправку и не показал поддерживаемую форму.")
                snapshot = browser.snapshot()
                plan = self.codex.plan(vacancy, snapshot, facts, letter)
                for text in plan["questions"]:
                    self.question(vacancy, text, "HH form")
                validate_plan(plan, snapshot, facts)
                if plan["action"] == "wait":
                    raise NeedsUser("Форма ждёт ответа пользователя; повторный отклик не отправляется.")
                if plan["action"] not in {"submit", "next"}:
                    raise NeedsUser("Недопустимое действие для формы отклика.")
                self.codex.verify(plan, facts, {"kind": "form", "snapshot": snapshot})
                browser.fill(snapshot, plan["answers"], letter)
                letter_in_form = letter_in_form or any(re.search(r"сопровод|cover letter", field["label"], re.I) for field in snapshot["fields"])
                self.guard()
                result = browser.submit_form(snapshot, plan)
                if result == "unknown":
                    result = "form" if browser.snapshot()["dialog"] else "uncertain"
            if not confirmed:
                raise NeedsUser("Лимит шагов формы исчерпан без подтверждения отправки.")
        except BaseException:
            if self.store.read()["actions"][reservation]["status"] == "pending":
                self.store.finish_action(reservation, "uncertain", "Действие прервано; нужна сверка с HH")
            raise
        self.matcher.track(vacancy, "отправлено", "Отправка подтверждена в HH; письмо " + ("в форме" if letter_in_form else "нужно добавить в чат"))
        self.store.job(self.session["id"], vacancy["id"], "applied", letter_sent=letter_in_form)
        self.chat(vacancy, letter, send_letter=not letter_in_form)

    def send_message(self, vacancy, text):
        self.guard()
        if not (self.store.owned(vacancy["id"]) or vacancy["id"] in self.explicit):
            raise NeedsUser("Автоответ в постороннем чате запрещён.")
        browser = self.get_browser()
        browser.chat_identity(vacancy)
        if browser.message_exists(text):
            return True
        key = browser.page.url + ":" + digest(norm(text))
        action = self.store.reserve(self.session["id"], "message", key, vacancy_id=vacancy["id"], text=text, chat_url=browser.page.url)
        if action is None:
            old = [item for item in self.store.read()["actions"].values() if item["kind"] == "message" and item["key"] == key]
            return any(item["status"] == "confirmed" for item in old)
        try:
            success = browser.send_message(vacancy, text)
            self.store.finish_action(action, "confirmed" if success else "uncertain", browser.page.url)
            if not success:
                raise NeedsUser("Отправка сообщения не подтверждена. Повторная отправка заблокирована.")
            return True
        except BaseException:
            if self.store.read()["actions"][action]["status"] == "pending":
                self.store.finish_action(action, "uncertain", "Действие прервано")
            raise

    def chat(self, vacancy, letter, send_letter=False):
        browser = self.get_browser()
        snapshot = browser.open_chat(vacancy)
        self.store.remember_chat(self.session["id"], vacancy["id"], snapshot["url"])
        if send_letter:
            facts = FactBook(self.settings.root, self.store, vacancy["id"])
            self.codex.verify({"letter": letter}, facts, {"kind": "letter", "vacancy": vacancy})
            if self.send_message(vacancy, letter):
                self.matcher.track(vacancy, "письмо в чате", "Письмо подтверждено в чате: " + snapshot["url"])
        snapshot = browser.snapshot()
        if not snapshot["messages"]:
            return
        if any(item["direction"] == "unknown" for item in snapshot["messages"]):
            raise NeedsUser("Отправителей сообщений нельзя определить надёжно; автоответ не отправлен.")
        if not any(item["direction"] == "incoming" for item in snapshot["messages"]):
            return
        facts = FactBook(self.settings.root, self.store, vacancy["id"])
        plan = self.codex.plan(vacancy, snapshot, facts, letter, chat=True)
        validate_plan(plan, snapshot, facts, chat=True)
        for text in plan["questions"]:
            self.question(vacancy, text, snapshot["url"])
        if plan["action"] == "reply" and plan["message"].strip():
            self.codex.verify(plan, facts, {"kind": "chat", "snapshot": snapshot})
            browser.assert_snapshot(snapshot)
            self.send_message(vacancy, plan["message"].strip())
        if plan["questions"]:
            self.matcher.track(vacancy, "нужно уточнение", "Есть вопросы пользователю; чат: " + snapshot["url"])

    def follow_chats(self):
        targets = {action["vacancy_id"] for action in self.store.read()["actions"].values()
                   if action["kind"] == "application" and action["status"] == "confirmed"}
        targets |= self.explicit
        for identifier in sorted(targets):
            if self.store.usage(self.session["id"])["message"] >= self.session["limits"]["message"]:
                return
            values = list(cached(self.settings.root, [identifier]))
            if not values:
                continue
            vacancy = self.matcher.evaluate(values[0])
            letter_path = self.settings.root / "output" / f"{identifier}.md"
            if not letter_path.exists():
                continue
            try:
                self.chat(vacancy, letter_path.read_text(encoding="utf-8").strip())
            except PlatformPause:
                raise
            except Exception as error:
                self.store.job(self.session["id"], identifier, "chat_needs_user", reason=str(error))

    def report(self, identifier):
        state = self.store.read()
        session = state["sessions"][identifier]
        lines = ["# Сеанс " + identifier, "", "Статус: " + session["status"],
                 "Действия (подтверждённые и ожидающие проверки): " + str(self.store.usage(identifier)), ""]
        if session.get("reason"):
            lines += ["Причина остановки: " + session["reason"], ""]
        lines += ["| Вакансия | Оценка | Включено по просьбе | Что проверить | Файл |",
                  "| --- | ---: | --- | --- | --- |"]
        def cell(value):
            return str(value).replace("|", "\\|").replace("\n", " ")
        for vacancy_id, item in session["jobs"].items():
            path = self.settings.root / "output" / f"{vacancy_id}.json"
            vacancy = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            analysis_path = self.settings.private / "analysis" / f"{vacancy_id}.json"
            analysis = json.loads(analysis_path.read_text(encoding="utf-8")) if analysis_path.exists() else {}
            letter_path = self.settings.root / "output" / f"{vacancy_id}.md"
            requests = "; ".join(request["text"] for request in analysis.get("requests", []) if request["kind"] == "ordinary") if analysis.get("_verified") and letter_path.exists() else "текущее письмо не проверено"
            check = item["status"] + ("; " + item["reason"] if item.get("reason") else "")
            for requirement in item.get("requirements", []):
                if not requirement["supported"]:
                    check += "; требование не подтверждено: " + requirement["text"]
            columns = [vacancy.get("title", vacancy_id), vacancy.get("score", "?"), requests or "нет", check,
                       "output/" + vacancy_id + (".md" if letter_path.exists() else ".json")]
            lines.append("| " + " | ".join(cell(value) for value in columns) + " |")
        lines += ["", "## Часто просят, а у вас не указано"]
        missing = self.memory.frequently_missing()
        for item in missing:
            lines.append(f"- {item['name']} — {len(item['vacancies'])} вакансий. Есть ли у вас опыт? " + ", ".join(item["vacancies"].values()))
        if not missing:
            lines.append("Нет новых навыков с тремя подтверждениями.")
        lines += ["", "## Добавленные маркеры", *("- " + value for value in sorted(set(self.added_markers)))]
        if not self.added_markers:
            lines.append("Новых маркеров нет.")
        lines += ["", "## Вопросы пользователю"]
        for item in state["questions"].values():
            if item["answer"] is None:
                lines.append(f"- {item['id']} / {item['vacancy_id']}: {item['text']}")
        suggestions_path = self.settings.root / "learning/suggestions.md"
        suggestions = re.findall(r"(?m)^###\s+(.+)$", suggestions_path.read_text(encoding="utf-8")) if suggestions_path.exists() else []
        lines += ["", "## Предложения, ожидающие решения"]
        lines.extend("- " + value for value in suggestions)
        if not suggestions:
            lines.append("Предложений, ожидающих решения, нет.")
        lines.append("Подробности: learning/suggestions.md; отклонения: learning/rejected.md.")
        path = self.settings.private / "reports" / f"{identifier}.md"
        atomic_write(path, "\n".join(lines) + "\n")
        print("Локальный отчёт: " + str(path))

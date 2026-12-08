from __future__ import annotations

from html import escape
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, urljoin, urlencode

import match as legacy
from privacy import safe_url, redact_text
from .config import WorkFinderError, hh_url
from .sources import PlatformPause
from .storage import digest


class NeedsUser(WorkFinderError):
    pass


class ExternalForm(NeedsUser):
    pass


SNAPSHOT_JS = r"""() => {
  document.querySelectorAll('[data-workfinder-ref]').forEach(e=>e.removeAttribute('data-workfinder-ref'));
  const visible = e => !!(e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden';
  const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
  const root = dialogs.at(-1) || document.querySelector('main,[role="main"],article') || document.body;
  const label = e => (e.getAttribute('aria-label') || [...(e.labels || [])].map(l=>l.innerText).join(' ') || e.getAttribute('placeholder') || e.getAttribute('name') || '').trim();
  const fields = [...root.querySelectorAll('input,textarea,select,[contenteditable="true"]')]
    .filter(e=>visible(e) && !e.disabled && !e.readOnly && !['hidden','password','file','search'].includes(e.type))
    .map((e,i)=>{
      const ref='f'+i; e.setAttribute('data-workfinder-ref',ref);
      return {ref,label:label(e),type:e.type || (e.isContentEditable?'contenteditable':'text'),
        value:e.isContentEditable?e.innerText:(e.value||''),required:e.required || e.getAttribute('aria-required')==='true',
        options:e.tagName==='SELECT'?[...e.options].map(o=>({value:o.value,label:o.text})):[]};
    });
  const buttons = [...root.querySelectorAll('button,a[role="button"],input[type="submit"],a[href]')]
    .filter(e=>visible(e) && !e.disabled).map((e,i)=>{
      const ref='b'+i; e.setAttribute('data-workfinder-ref',ref);
      return {ref,label:(e.innerText || e.getAttribute('aria-label') || e.value || '').trim(),href:e.href||''};
    });
  const links = [...document.querySelectorAll('a[href]')].filter(visible)
    .map(e=>({text:(e.innerText || e.getAttribute('aria-label') || '').trim(),url:e.href,rel:e.rel||'',in_header:!!e.closest('header,[role="banner"]')}));
  const logs = [...document.querySelectorAll('[role="log"]')].filter(visible);
  const messageRoot = logs.at(-1) || root;
  const candidates = [...messageRoot.querySelectorAll('[data-sender],[data-direction],[role="listitem"],[data-qa]')]
    .filter(e=>visible(e) && (e.hasAttribute('data-sender') || e.hasAttribute('data-direction') || e.getAttribute('role')==='listitem' || /message/i.test(e.getAttribute('data-qa')||'')));
  const messages = candidates.filter(e=>!candidates.some(c=>c!==e && e.contains(c))).map((e,i)=>{
    const raw=(e.getAttribute('data-sender')||e.getAttribute('data-direction')||e.getAttribute('data-qa')||'').toLowerCase();
    const direction=/employer|incoming|inbound/.test(raw)?'incoming':/applicant|outgoing|outbound|own/.test(raw)?'outgoing':'unknown';
    return {id:e.getAttribute('data-message-id')||e.id||String(i),text:e.innerText.trim(),direction};
  }).filter(e=>e.text);
  const clone = root.cloneNode(true);
  clone.querySelectorAll('header,nav,footer,aside,script,style,[hidden],[aria-hidden="true"],[role="navigation"]').forEach(e=>e.remove());
  return {url:location.href,text:clone.innerText||clone.textContent||'',fields,buttons,links,messages,dialog:dialogs.length>0};
}"""


class Browser:
    def __init__(self, settings, page=None, test_origin=None):
        self.settings = settings
        self.page = page
        self.context = None
        self.playwright = None
        self.external_redirect = None
        self.internal_redirect = None
        self.navigation_error = None
        self.platform_pause = None
        self.authorized_chats = {}
        self.test_origin = test_origin  # Only injected by local tests; never exposed in runtime config/CLI.
        self.verified_resume = None

    def allowed(self, url):
        if hh_url(url):
            return True
        return bool(self.test_origin and urlsplit(url)[:2] == urlsplit(self.test_origin)[:2])

    def __enter__(self):
        if self.page is not None:
            return self
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        profile = self.settings.private / "browser-profile"
        if profile.is_symlink() or not profile.resolve().is_relative_to(self.settings.private):
            raise WorkFinderError("Недопустимый путь профиля браузера.")
        profile.mkdir(parents=True, exist_ok=True)
        import os
        environment = {key: value for key, value in os.environ.items()
                       if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "COMSPEC"}}
        try:
            self.context = self.playwright.chromium.launch_persistent_context(
                str(profile), channel="chrome" if self.settings.channel == "chrome" else None,
                headless=self.settings.headless, accept_downloads=False, env=environment)
            self.context.set_default_timeout(self.settings.browser_timeout)
            self.context.route("**/*", self._route)
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            return self
        except Exception as error:
            self.__exit__(None, None, None)
            raise WorkFinderError("Не удалось открыть отдельный Chrome. Проверьте doctor и закройте другой экземпляр профиля помощника.") from error

    def __exit__(self, *_):
        if self.context:
            self.context.close()
        if self.playwright:
            self.playwright.stop()

    def _route(self, route):
        request = route.request
        if not (request.is_navigation_request() and request.frame.parent_frame is None):
            route.continue_()
            return
        if not self.allowed(request.url):
            self.external_redirect = safe_url(request.url)
            route.fulfill(status=200, content_type="text/html", body="<main>Navigation paused by WorkFinder.</main>")
            return
        # Playwright routing does not intercept every URL in a server redirect chain.
        # Inspect each navigation response without following redirects; follow HH GETs explicitly.
        try:
            response = route.fetch(max_redirects=0)
            if response.status in {403, 429}:
                self.platform_pause = f"HH ограничил браузерный доступ (HTTP {response.status}); сеанс остановлен без обхода."
            location = response.headers.get("location")
            if response.status in {301, 302, 303, 307, 308} and location:
                target = urljoin(request.url, location)
                if self.allowed(target) and request.method == "GET":
                    self.internal_redirect = target
                elif self.allowed(target) and response.status == 303:
                    self.internal_redirect = target
                elif not self.allowed(target):
                    self.external_redirect = safe_url(target)
                else:
                    self.navigation_error = "Редирект после POST требует ручной проверки, запрос не повторялся."
                route.fulfill(status=200, content_type="text/html", body="<main>Navigation paused by WorkFinder.</main>")
            else:
                route.fulfill(response=response)
        except Exception:
            self.navigation_error = "Ошибка навигации; исход действия требует проверки."
            route.abort()

    def open(self, url):
        if not self.allowed(url):
            raise ExternalForm("Внешняя форма оставлена пользователю: " + safe_url(url))
        self.external_redirect = None
        self.navigation_error = None
        visited = set()
        while url not in visited and len(visited) < 10:
            visited.add(url)
            self.internal_redirect = None
            try:
                self.page.goto(url, wait_until="domcontentloaded")
            except Exception as error:
                if self.external_redirect:
                    raise ExternalForm("HH перенаправил на внешнюю форму: " + self.external_redirect) from None
                if not self.internal_redirect:
                    raise NeedsUser("Не удалось открыть страницу; нужна проверка соединения.") from error
            if not self.internal_redirect:
                break
            url = self.internal_redirect
        else:
            raise NeedsUser("Циклический/слишком длинный редирект HH.")
        self.check_human_step()

    def check_human_step(self):
        if self.platform_pause:
            raise PlatformPause(self.platform_pause)
        if self.navigation_error:
            raise NeedsUser(self.navigation_error)
        if self.external_redirect:
            raise ExternalForm("Внешняя форма: " + self.external_redirect)
        if not self.allowed(self.page.url):
            raise ExternalForm("Текущая страница находится вне HH.")
        text = self.page.locator("body").inner_text()
        if re.search(r"captcha|капч[ау]|подтвердите,? что вы (?:не робот|человек)|verify you are human", text, re.I):
            raise PlatformPause("HH запросил CAPTCHA. Пройдите её сами; автопилот остановлен.")
        if re.search(r"слишком много (?:запросов|откликов)|достигнут.{0,30}лимит|too many requests", text, re.I):
            raise PlatformPause("HH сообщил об ограничении; автопилот остановлен.")
        if re.search(r"/(?:account/login|login|account/signup)", self.page.url) or re.search(r"введите код (?:из|подтверждения)|enter.{0,15}verification code", text, re.I):
            raise PlatformPause("Нужен ручной вход/код. Выполните команду login.")

    def snapshot(self):
        self.check_human_step()
        value = self.page.evaluate(SNAPSHOT_JS)
        value["text"] = redact_text(value["text"])[0]
        for button in value["buttons"]:
            button["href"] = safe_url(button["href"]) if button["href"] else ""
        for message in value["messages"]:
            message["text"] = redact_text(message["text"])[0]
        for field in value["fields"]:
            field["value"] = redact_text(field["value"])[0]
        value["links"] = [{**item, "url": safe_url(item["url"])} for item in value["links"] if safe_url(item["url"])]
        stable = {key: value[key] for key in ("url", "text", "fields", "buttons", "messages")}
        value["fingerprint"] = digest(json.dumps(stable, sort_keys=True, ensure_ascii=False))
        return value

    def assert_snapshot(self, expected):
        if self.snapshot()["fingerprint"] != expected["fingerprint"]:
            raise NeedsUser("Страница изменилась во время анализа. План не выполнен; нужно повторно проверить форму/чат.")

    def job_identity(self, vacancy):
        self.check_human_step()
        identifier = vacancy["id"].removeprefix("hh_")
        if not re.fullmatch(r"/vacancy/" + re.escape(identifier) + r"/?", urlsplit(self.page.url).path):
            raise NeedsUser("Текущая страница не соответствует выбранной вакансии.")

    def read_job(self, url, markers):
        self.open(url)
        # Prefer the description actually exposed by this page. Never copy the account
        # chrome around it just because the site wraps everything in a single main.
        observed = self.page.evaluate(r"""() => {
          const nodes=[...document.querySelectorAll('[data-qa],[itemprop]')].filter(e=>e.getClientRects().length);
          const matches=nodes.filter(e=>e.getAttribute('itemprop')==='description' || /vacancy.*description|description.*vacancy/i.test(e.getAttribute('data-qa')||''));
          if(matches.length!==1) return null;
          const salary=nodes.filter(e=>/vacancy.*salary|salary.*vacancy/i.test(e.getAttribute('data-qa')||''));
          const formats=nodes.filter(e=>/work[_-]?format|vacancy.*(?:schedule|work.*mode)/i.test(e.getAttribute('data-qa')||''));
          const locations=nodes.filter(e=>/vacancy.*(?:location|address)/i.test(e.getAttribute('data-qa')||''));
          return {html:matches[0].innerHTML,title:document.querySelector('h1')?.innerText||'',
            salary:salary.length===1?salary[0].innerText:'',
            format:formats.map(e=>e.innerText).join(', '),location:locations.map(e=>e.innerText).join(', ')};
        }""")
        content = self.page.content()
        if observed:
            content = ("<main><h1>" + escape(observed["title"]) + "</h1>"
                       + ("<p>Salary: " + escape(observed["salary"]) + "</p>" if observed["salary"] else "")
                       + ("<p>Work format: " + escape(observed["format"]) + "</p>" if observed["format"] else "")
                       + ("<p>Location: " + escape(observed["location"]) + "</p>" if observed["location"] else "")
                       + observed["html"] + "</main>")
        try:
            value = legacy.parse_source(Path("inbox/browser.html"), markers, content=content)
        except ValueError:
            raise NeedsUser("Описание HH нельзя надёжно выделить. Нужна проверка реального DOM или сохранённый TXT/MD.") from None
        identifier = re.search(r"/vacancy/(\d+)", self.page.url)
        if not identifier:
            raise NeedsUser("HH открыл не карточку вакансии.")
        value.update(id="hh_" + identifier.group(1), url=legacy.canonical_url(self.page.url))
        value["_archived"] = bool(re.search(r"вакансия (?:находится )?в архиве|vacancy is archived", self.page.locator("body").inner_text(), re.I))
        value["archived"] = value["_archived"]
        if not legacy.known(value["company"]):
            links = self.snapshot()["links"]
            companies = {item["text"] for item in links if re.fullmatch(r"/employer/\d+/?", urlsplit(item["url"]).path) and item["text"]}
            if len(companies) == 1:
                value["company"] = companies.pop()
        return value

    def collect(self, queries, limit, markers, identifiers=()):
        if identifiers:
            for identifier in identifiers:
                numeric = identifier.removeprefix("hh_")
                if not numeric.isdigit():
                    raise WorkFinderError("Нужен числовой ID HH.")
                yield self.read_job("https://hh.ru/vacancy/" + numeric, markers)
            return
        seen = set()
        yielded = 0
        for query in queries:
            search = "https://hh.ru/search/vacancy?" + urlencode({"text": query})
            visited = set()
            while search and search not in visited:
                visited.add(search)
                self.open(search)
                snapshot = self.snapshot()
                links = []
                for item in snapshot["links"]:
                    match = re.fullmatch(r"/vacancy/(\d+)/?", urlsplit(item["url"]).path)
                    if match and self.allowed(item["url"]) and match.group(1) not in seen:
                        seen.add(match.group(1))
                        links.append(item["url"])
                next_links = [item["url"] for item in snapshot["links"] if "next" in item.get("rel", "").split() or re.fullmatch(r"дальше|следующая|next", item["text"], re.I)]
                search = next_links[0] if len(set(next_links)) == 1 else None
                for url in links:
                    yield self.read_job(url, markers)
                    yielded += 1
                    if yielded >= limit:
                        return

    def ensure_resume(self, vacancy, resume_url):
        """Do not let a one-click application silently select a different CV."""
        if self.verified_resume == resume_url:
            return
        self.open(vacancy["url"])
        snapshot = self.snapshot()
        links = {item["url"] for item in snapshot["links"] if re.fullmatch(r"мои резюме|my resumes|my cvs", item["text"], re.I) and self.allowed(item["url"])}
        if len(links) != 1:
            raise NeedsUser("Не удалось проверить список собственных резюме HH; отклик не отправлен.")
        self.open(links.pop())
        resumes = {urlsplit(item["url"]).path for item in self.snapshot()["links"]
                   if re.fullmatch(r"/resume/[a-f0-9]+/?", urlsplit(item["url"]).path) and not item["in_header"]}
        if resumes != {urlsplit(resume_url).path}:
            raise NeedsUser("В HH нет единственного подтверждённого резюме. Выбор среди нескольких резюме оставлен пользователю.")
        self.verified_resume = resume_url

    def application_result(self):
        # Wait for a real UI transition, never repeat an external action on timeout.
        try:
            self.page.wait_for_function(r"""() => {
              const visible=e=>e.getClientRects().length;
              return [...document.querySelectorAll('[role=alert],[role=status],button,[role=dialog],textarea,select')]
                .some(e=>visible(e) && (e.matches('[role=dialog],textarea,select') || /отклик.*(?:отправлен|просмотрен)|вы откликнулись|application sent|you (?:have )?applied/i.test(e.innerText||'')));
            }""", timeout=min(8000, self.settings.browser_timeout))
        except Exception:
            pass
        self.check_human_step()
        status = self.status()
        if status != "unknown":
            return status
        snapshot = self.snapshot()
        return "form" if snapshot["dialog"] or snapshot["fields"] else "uncertain"

    def status(self):
        alerts = self.page.get_by_role("alert").all_inner_texts() + self.page.get_by_role("status").all_inner_texts()
        labels = [item["label"] for item in self.page.evaluate(SNAPSHOT_JS)["buttons"]]
        text = "\n".join(alerts + labels)
        if re.search(r"отклик.{0,25}(?:уже )?просмотрен|response.{0,20}viewed", text, re.I):
            return "reviewed"
        if re.search(r"вы откликнулись|отклик отправлен|отклик уже отправлен|application sent|you (?:have )?applied", text, re.I):
            return "confirmed"
        return "unknown"

    def locator(self, ref):
        if not re.fullmatch(r"[fb]\d+", ref):
            raise NeedsUser("Недопустимая ссылка на элемент интерфейса.")
        locator = self.page.locator('[data-workfinder-ref="' + ref + '"]')
        if locator.count() != 1 or not locator.is_visible():
            raise NeedsUser("Элемент формы исчез или неоднозначен.")
        return locator

    def click(self, button, purpose):
        labels = {"apply": r"откликнуться|apply|respond", "next": r"далее|продолжить|next|continue",
                  "submit": r"откликнуться|отправить|отправить (?:отклик|ответы)|submit|send|apply|respond",
                  "add_letter": r"добавить сопроводительное(?: письмо)?|написать сопроводительное(?: письмо)?|add cover letter"}
        if purpose not in labels or not re.fullmatch(labels[purpose], button["label"].strip(), re.I):
            raise NeedsUser("Кнопка не соответствует разрешённому действию.")
        try:
            self.locator(button["ref"]).click()
        except Exception as error:
            if not (self.internal_redirect or self.external_redirect or self.navigation_error):
                raise NeedsUser("Ошибка действия в HH; перед повтором нужна проверка результата.") from error
        if self.internal_redirect:
            self.open(self.internal_redirect)
        self.check_human_step()

    def start_application(self, vacancy):
        self.open(vacancy["url"])
        self.job_identity(vacancy)
        if self.status() == "confirmed":
            return "existing"
        snapshot = self.snapshot()
        choices = [item for item in snapshot["buttons"] if re.fullmatch(r"откликнуться|apply|respond", item["label"], re.I)]
        if not choices:
            raise NeedsUser("Не найдена однозначная кнопка отклика.")
        # Identical top/bottom Apply buttons have the same purpose; use the first observed one.
        self.click(choices[0], "apply")
        return self.application_result()

    def fill(self, snapshot, answers, letter):
        self.assert_snapshot(snapshot)
        fields = {item["ref"]: item for item in snapshot["fields"]}
        for answer in answers:
            field = fields[answer["ref"]]
            if re.search(r"соглас|подпис|consent|subscribe|password|пароль|код (?:из|подтверждения)", field["label"], re.I):
                raise NeedsUser("Согласие/подписка или секретное поле требует пользователя.")
            target = self.locator(answer["ref"])
            if field["type"] == "select-one":
                target.select_option(answer["value"])
            elif field["type"] in {"checkbox", "radio"}:
                if answer["value"] not in {"true", "false"}:
                    raise NeedsUser("Неверное значение логического поля.")
                target.set_checked(answer["value"] == "true")
            else:
                target.fill(answer["value"])
        # The verified cover letter is supplied by the controller, never invented by the form planner.
        for field in snapshot["fields"]:
            if re.search(r"сопровод|cover letter", field["label"], re.I):
                self.locator(field["ref"]).fill(letter)

    def submit_form(self, snapshot, plan):
        self.check_human_step()
        choices = [item for item in snapshot["buttons"] if item["ref"] == plan["target_ref"]]
        if len(choices) != 1:
            raise NeedsUser("Не найдена кнопка, указанная планом.")
        self.click(choices[0], "next" if plan["action"] == "next" else "submit")
        return self.application_result()

    def open_chat(self, vacancy, known_url=None):
        if known_url:
            if self.authorized_chats.get(vacancy["id"]) != known_url:
                raise NeedsUser("Связь сохранённого чата с вакансией ещё не проверена.")
            self.open(known_url)
        else:
            self.open(vacancy["url"])
            self.job_identity(vacancy)
            links = self.snapshot()["links"]
            candidates = {item["url"] for item in links if self.allowed(item["url"]) and
                          (re.search(r"чат|переписка|написать|chat|message", item["text"], re.I) or "/negotiations/" in urlsplit(item["url"]).path)}
            if len(candidates) != 1:
                raise NeedsUser("Чат именно этой вакансии нельзя однозначно определить.")
            target = candidates.pop()
            self.open(target)
            if safe_url(self.page.url) != safe_url(target):
                raise NeedsUser("HH перенаправил в другой раздел: связь чата с вакансией не подтверждена.")
            self.authorized_chats[vacancy["id"]] = self.page.url
        self.chat_identity(vacancy)
        return self.snapshot()

    def chat_identity(self, vacancy):
        self.check_human_step()
        if self.authorized_chats.get(vacancy["id"]) != self.page.url:
            raise NeedsUser("Чат не разрешён для этой вакансии.")
        snapshot = self.snapshot()
        job_links = [item for item in snapshot["links"] if re.fullmatch(r"/vacancy/" + re.escape(vacancy["id"].removeprefix("hh_")) + r"/?", urlsplit(item["url"]).path)]
        if not job_links or not legacy.known(vacancy["company"]) or legacy.norm(vacancy["company"]) not in legacy.norm(snapshot["text"]):
            raise NeedsUser("В чате не подтверждены ссылка на вакансию и работодатель.")

    def message_exists(self, text):
        snapshot = self.snapshot()
        return any(legacy.norm(item["text"]) == legacy.norm(text) for item in snapshot["messages"] if item["direction"] == "outgoing")

    def send_message(self, vacancy, text):
        self.chat_identity(vacancy)
        if self.message_exists(text):
            return True
        snapshot = self.snapshot()
        fields = [item for item in snapshot["fields"] if item["type"] in {"textarea", "contenteditable", "text"} and re.search(r"сообщ|message|ответ", item["label"], re.I)]
        buttons = [item for item in snapshot["buttons"] if re.fullmatch(r"отправить|send", item["label"], re.I)]
        if len(fields) != 1 or len(buttons) != 1:
            raise NeedsUser("Поле отправки сообщения неоднозначно; сообщение не отправлено.")
        self.locator(fields[0]["ref"]).fill(text)
        self.click(buttons[0], "submit")
        try:
            self.page.wait_for_function("text => [...document.querySelectorAll('[role=log],[data-sender],[data-direction],[data-qa]')].some(e => e.innerText && e.innerText.includes(text))", arg=text, timeout=8000)
        except Exception:
            pass
        return self.message_exists(text)

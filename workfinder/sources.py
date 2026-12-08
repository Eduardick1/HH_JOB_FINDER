from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import match as legacy
from .config import WorkFinderError


class SourceUnavailable(WorkFinderError):
    pass


class PlatformPause(WorkFinderError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None  # Never forward an OAuth header through a redirect.


class HHAPI:
    def __init__(self, settings, opener=None):
        self.settings = settings
        self.opener = opener or urllib.request.build_opener(NoRedirect()).open

    def available(self):
        return bool(os.environ.get("HH_ACCESS_TOKEN"))

    def get(self, path, params=None):
        if not re.fullmatch(r"/vacancies(?:/\d+)?", path):
            raise WorkFinderError("API-адаптер разрешает только чтение вакансий.")
        credential = os.environ.get("HH_ACCESS_TOKEN")
        if not credential:
            raise SourceUnavailable("HH_ACCESS_TOKEN не настроен; используется браузерный резерв.")
        url = self.settings.api_base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + credential,
                                                      "HH-User-Agent": self.settings.user_agent,
                                                      "User-Agent": self.settings.user_agent})
        try:
            with self.opener(request, timeout=self.settings.api_timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            try:
                content = error.read().decode("utf-8", errors="replace").lower()
            except OSError:
                content = ""
            finally:
                error.close()
            if "captcha" in content:
                raise PlatformPause("HH API запросил CAPTCHA; сеанс приостановлен без обхода.") from None
            if error.code == 429:
                wait = error.headers.get("Retry-After", "не указан")
                raise PlatformPause("Лимит HH API; Retry-After: " + str(wait)) from None
            if error.code in (401, 403):
                raise SourceUnavailable(f"Доступ к HH API ограничен (HTTP {error.code}); используется браузер.") from None
            raise SourceUnavailable(f"HH API недоступен (HTTP {error.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            raise SourceUnavailable("Не удалось получить корректный ответ HH API.") from error

    def collect(self, queries, limit, vacancy_ids=()):
        seen = set()
        if vacancy_ids:
            for identifier in vacancy_ids:
                numeric = identifier.removeprefix("hh_")
                if not numeric.isdigit():
                    raise WorkFinderError("Нужен числовой ID вакансии HH.")
                if numeric not in seen:
                    seen.add(numeric)
                    yield normalize_api(self.get("/vacancies/" + numeric))
            return
        for query in queries:
            page = 0
            while len(seen) < limit:
                data = self.get("/vacancies", {"text": query, "page": page, "per_page": min(20, limit - len(seen))})
                items = data.get("items", [])
                if not isinstance(items, list):
                    raise SourceUnavailable("Некорректный список вакансий в HH API.")
                for item in items:
                    identifier = str(item.get("id", ""))
                    if identifier.isdigit() and identifier not in seen:
                        seen.add(identifier)
                        yield normalize_api(self.get("/vacancies/" + identifier))
                        if len(seen) >= limit:
                            return
                page += 1
                if not items or page >= data.get("pages", 1) or page * 20 >= 2000:
                    break


def normalize_api(job):
    identifier = str(job.get("id", ""))
    if not identifier.isdigit() or not isinstance(job.get("description"), str):
        raise SourceUnavailable("У вакансии API нет корректного ID или полного описания.")
    fields = {key: legacy.UNKNOWN for key in legacy.FIELDS}
    fields.update(title=legacy.clean(job.get("name")), company=legacy.named(job.get("employer")),
                  url=legacy.canonical_url(job.get("alternate_url") or f"https://hh.ru/vacancy/{identifier}"),
                  location=legacy.named(job.get("area")))
    salary = job.get("salary") or job.get("salary_range")
    if isinstance(salary, dict):
        parts = []
        if salary.get("from") is not None:
            parts += ["от", str(salary["from"])]
        if salary.get("to") is not None:
            parts += ["до", str(salary["to"])]
        if parts:
            parts.append(str(salary.get("currency") or ""))
            if type(salary.get("gross")) is bool:
                parts.append("до налогов" if salary["gross"] else "на руки")
            fields["salary"] = " ".join(parts)
    formats = job.get("work_format") or job.get("work_formats") or []
    if isinstance(formats, dict):
        formats = [formats]
    names = [legacy.named(value) for value in formats] if isinstance(formats, list) else []
    if isinstance(job.get("schedule"), dict) and job["schedule"].get("id") == "remote":
        names.append("удалённо")
    fields["work_format"] = ", ".join(value for value in names if legacy.known(value)) or legacy.UNKNOWN
    description = legacy.html_text(job["description"])
    text = "\n".join(f"{label}: {fields[key]}" for key, label in (("title", "Должность"), ("company", "Компания"), ("salary", "Зарплата"), ("work_format", "Формат работы"), ("location", "Локация")) if legacy.known(fields[key]))
    text += "\n\n" + description
    item = {**fields, "id": "hh_" + identifier, "text": text, "warnings": [], "links": [],
            "applicant_locations": [], "source_count": 1, "text_extraction": {"version": 1, "method": "hh_api"},
            "archived": bool(job.get("archived")), "has_test": bool(job.get("has_test")),
            "_archived": bool(job.get("archived")), "_has_test": bool(job.get("has_test"))}
    return legacy.sanitize_vacancy(item)


def cached(root, identifiers=()):
    for path in sorted((root / "output").glob("hh_*.json")):
        if identifiers and path.stem not in identifiers:
            continue
        value = legacy.read_cached(path)
        metadata = json.loads(path.read_text(encoding="utf-8"))
        value.update(archived=metadata.get("archived") is True, has_test=metadata.get("has_test") is True,
                     _archived=metadata.get("archived") is True, _has_test=metadata.get("has_test") is True)
        value["id"] = path.stem
        yield value

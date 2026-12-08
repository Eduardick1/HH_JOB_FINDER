"""Офлайн-разбор сохранённых вакансий. Никаких сетевых операций."""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import math
import os
import re
import sys
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from privacy import redact_text, safe_url, secret_findings

UNKNOWN = "неизвестно"
FIELDS = ("title", "company", "url", "salary", "work_format", "location", "country")
CSV_FIELDS = ("id", "дата", "компания", "должность", "ссылка", "оценка", "статус", "заметка")
EREVAN = timezone(timedelta(hours=4), name="Asia/Yerevan")
SUPPORTED = {".txt", ".md", ".html", ".htm"}
REMOTE = r"\b(?:удален\w*|дистанцион\w*|remote|telecommute)\b"
OFFICE = r"\b(?:офис\w*|гибрид\w*|hybrid|on site|onsite)\b"
HYBRID = r"\b(?:гибрид\w*|hybrid)\b"
RU = r"\b(?:росси\w*|рф|russia|russian federation|ru|москв\w*|moscow|санкт петербург\w*|петербург\w*|спб|saint petersburg|новосибирск\w*|екатеринбург\w*|казан\w*|нижн\w* новгород\w*|краснодар\w*|ростов\w*|самар\w*|уф[аеуы]|перм[ьи]|воронеж\w*|саратов\w*|томск\w*|омск\w*|тюмен\w*|челябинск\w*|красноярск\w*|волгоград\w*|владивосток\w*|калининград\w*|сочи|ижевск\w*|тул[аеуы]|ярославл\w*|иркутск\w*|хабаровск\w*|барнаул\w*|тольятти|ряза[нн]\w*|пенза|пенз[еу]|липецк\w*)\b"
FOREIGN = r"\b(?:армени\w*|armenia|am|ереван\w*|yerevan|грузи\w*|georgia|ge|тбилиси|tbilisi|казахстан\w*|kazakhstan|kz|алмат\w*|астан\w*|беларус\w*|belarus|минск\w*|узбекистан\w*|uzbekistan|ташкент\w*|кыргызстан\w*|киргизи\w*|kyrgyzstan|турци\w*|turkey|turkiye|стамбул\w*|серби\w*|serbia|белград\w*|черногори\w*|montenegro|германи\w*|germany|de|берлин\w*|польш\w*|poland|pl|варшав\w*|испан\w*|spain|португал\w*|portugal|франци\w*|france|итал\w*|italy|кипр\w*|cyprus|нидерланд\w*|netherlands|эстони\w*|estonia|литв\w*|lithuania|латви\w*|latvia|чехи\w*|czechia|венгри\w*|hungary|оаэ|uae|united arab emirates|ae|дуба\w*|dubai|израил\w*|israel|великобритани\w*|united kingdom|uk|сша|united states|us|канад\w*|canada|ca)\b"


def norm(value):
    value = unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е")
    return re.sub(r"\s+", " ", re.sub(r"[-‐‑–—]+", " ", value)).strip()


def phrase_in(phrase, text):
    phrase = norm(phrase)
    return bool(phrase and re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", norm(text)))


def known(value):
    return isinstance(value, str) and norm(value) not in {
        "", UNKNOWN, "не указано", "не указана", "не указан", "unknown", "n/a", "todo", "—", "-"
    }


def clean(value):
    if not isinstance(value, (str, int, float)):
        return UNKNOWN
    value = re.sub(r"\s+", " ", str(value)).strip()
    return value if known(value) else UNKNOWN


@dataclass
class HTMLNode:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)


class SavedHTML(HTMLParser):
    """Общие семантические границы. HH-классов и селекторов нет."""

    BLOCKS = {"p", "div", "section", "article", "li", "h1", "h2", "h3", "h4", "tr", "ul", "ol", "br", "hr", "blockquote"}
    SKIP = {"head", "script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside", "form", "menu", "button", "input", "select", "textarea", "dialog", "iframe", "object", "embed"}
    SKIP_ROLES = {"banner", "navigation", "complementary", "contentinfo", "dialog", "search", "menu", "menubar"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = HTMLNode("document")
        self.stack = [self.root]
        self.meta, self.canonical = {}, UNKNOWN

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        node = HTMLNode(tag, attrs)
        self.stack[-1].children.append(node)
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            self.meta[key] = attrs.get("content") or ""
        if tag == "link" and "canonical" in (attrs.get("rel") or "").lower().split():
            self.canonical = attrs.get("href") or UNKNOWN
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    @classmethod
    def hidden(cls, node):
        attrs = node.attrs
        style = re.sub(r"\s+", "", attrs.get("style") or "").lower()
        return (node.tag in cls.SKIP or "hidden" in attrs or "inert" in attrs
                or (attrs.get("aria-hidden") or "").lower() == "true"
                or bool(set((attrs.get("role") or "").lower().split()) & cls.SKIP_ROLES)
                or "display:none" in style or "visibility:hidden" in style)

    def walk(self, node=None, visible=True):
        node = node or self.root
        if visible and self.hidden(node):
            return
        yield node
        for child in node.children:
            if isinstance(child, HTMLNode):
                yield from self.walk(child, visible=visible)

    def node_text(self, node):
        if self.hidden(node):
            return ""
        parts = []
        for child in node.children:
            parts.append(self.node_text(child) if isinstance(child, HTMLNode) else child)
        value = "".join(parts)
        return "\n" + value + "\n" if node.tag in self.BLOCKS else value

    def content(self, node):
        return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", self.node_text(node)).strip()

    def links(self, node):
        links = []
        for item in self.walk(node):
            if item.tag == "a":
                url = safe_url(item.attrs.get("href") or "")
                if url:
                    link = {"text": clean(self.content(item)), "url": url}
                    if link not in links:
                        links.append(link)
        return links

    @property
    def json_blocks(self):
        return ["".join(child for child in node.children if isinstance(child, str))
                for node in self.walk(visible=False)
                if node.tag == "script" and "ld+json" in (node.attrs.get("type") or "").lower()]

    @property
    def text(self):
        return self.content(self.root)

    def vacancy_scope(self):
        nodes = list(self.walk())
        jobs = [node for node in nodes if "JobPosting" in (node.attrs.get("itemtype") or "")]
        if len(jobs) == 1:
            return jobs[0], "jobposting_microdata"
        for tag, method in (("article", "article"), ("main", "main")):
            candidates = [node for node in nodes if node.tag == tag or (tag == "main" and node.attrs.get("role") == "main")]
            if len(candidates) == 1:
                return candidates[0], method
        return None, "unknown"


def html_text(value):
    parser = SavedHTML()
    parser.feed(str(value))
    parser.close()
    return parser.text


def read_source(path):
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), []
    declared = re.search(rb"charset\s*=\s*[\"']?([\w-]+)", raw[:4096], re.I)
    encodings = ["utf-8-sig", "cp1251"]
    if declared:
        encoding = declared.group(1).decode("ascii", "ignore").lower()
        if encoding in {"windows-1251", "cp1251", "utf-8", "utf8"}:
            encodings.insert(0, encoding)
    for encoding in dict.fromkeys(encodings):
        try:
            text = raw.decode(encoding)
            warning = ["Использована кодировка Windows-1251."] if encoding in {"cp1251", "windows-1251"} else []
            return text, warning
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace"), ["Неизвестная кодировка: повреждённые символы заменены."]


def labelled(text):
    result = {}
    mapping = {
        "title": ["название", "название вакансии", "вакансия", "должность", "position", "job title", "title"],
        "company": ["компания", "работодатель", "company", "employer"],
        "url": ["ссылка", "url", "link", "ссылка на вакансию"],
        "salary": ["зарплата", "заработная плата", "оклад", "salary", "оплата"],
        "work_format": ["формат", "формат работы", "режим работы", "work format", "work arrangement", "workplace"],
        "location": ["город", "локация", "место работы", "местоположение", "location", "адрес офиса"],
        "country": ["страна", "country"],
    }
    lookup = {norm(alias): field for field, aliases in mapping.items() for alias in aliases}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        field = lookup.get(norm(key.strip(" \t#*_>-")))
        if field and field not in result:
            result[field] = clean(value.strip(" \t*"))
    return result


def job_objects(value):
    if isinstance(value, dict):
        types = value.get("@type", [])
        if isinstance(types, str):
            types = [types]
        if "JobPosting" in types:
            yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from job_objects(child)
    elif isinstance(value, list):
        for item in value:
            yield from job_objects(item)


def named(value):
    return clean(value.get("name", value.get("@id", UNKNOWN))) if isinstance(value, dict) else clean(value)


def job_fields(job):
    fields = {key: UNKNOWN for key in FIELDS}
    fields.update(title=clean(job.get("title")), company=named(job.get("hiringOrganization")), url=clean(job.get("url")))
    locations = job.get("jobLocation", [])
    if isinstance(locations, dict):
        locations = [locations]
    countries, addresses = [], []
    if not isinstance(locations, list):
        locations = []
    for location in locations:
        if not isinstance(location, dict):
            continue
        address = location.get("address", {})
        if isinstance(address, dict):
            country = named(address.get("addressCountry"))
            if known(country):
                countries.append(country)
            parts = [clean(address.get(key)) for key in ("addressLocality", "addressRegion", "streetAddress")]
            parts = [part for part in parts if known(part)]
            if known(country):
                parts.append(country)
            if parts:
                addresses.append(", ".join(parts))
        elif known(address):
            addresses.append(address)
    fields["country"] = "; ".join(dict.fromkeys(countries)) or UNKNOWN
    fields["location"] = "; ".join(dict.fromkeys(addresses)) or UNKNOWN
    if "telecommute" in norm(job.get("jobLocationType", "")):
        fields["work_format"] = "удалённо"
    salary = job.get("baseSalary")
    if isinstance(salary, (int, float, str)):
        fields["salary"] = clean(salary)
    elif isinstance(salary, dict):
        amount = salary.get("value", {})
        if isinstance(amount, dict):
            numbers = [str(amount[key]) for key in ("minValue", "maxValue") if key in amount and isinstance(amount[key], (int, float, str))]
            numeric = " – ".join(numbers) or clean(amount.get("value"))
            unit = clean(amount.get("unitText"))
        else:
            numeric, unit = clean(amount), UNKNOWN
        if known(numeric):
            fields["salary"] = " ".join(str(value) for value in (numeric, clean(salary.get("currency")), unit) if known(value))
    requirements = job.get("applicantLocationRequirements", [])
    if not isinstance(requirements, list):
        requirements = [requirements]
    return fields, [named(item) for item in requirements if known(named(item))]


def canonical_url(value):
    if not isinstance(value, str):
        return UNKNOWN
    match = re.search(r"https?://[^\s<>\[\]\"']+", value)
    if not match:
        return UNKNOWN
    candidate = safe_url(match.group(0).rstrip(".,;!?)"))
    if not candidate:
        return UNKNOWN
    try:
        parsed = urlsplit(candidate)
        if not parsed.hostname:
            return UNKNOWN
        is_hh = bool(re.fullmatch(r"(?:[a-z0-9-]+\.)?hh\.[a-z]{2,}", parsed.hostname.lower()))
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), "" if is_hh else parsed.query, ""))
    except ValueError:
        return UNKNOWN


def parse_source(path, markers, *, content=None):
    raw, warnings = read_source(path) if content is None else (content, [])
    fields = {key: UNKNOWN for key in FIELDS}
    restrictions = []
    text, parser = raw.strip(), None
    method, links = "plain_text", []
    if path.suffix.lower() in {".html", ".htm"}:
        parser = SavedHTML()
        parser.feed(raw)
        parser.close()
        scope, method = parser.vacancy_scope()
        text = parser.content(scope) if scope is not None else ""
        links = parser.links(scope) if scope is not None else []
        jobs = []
        for block in parser.json_blocks:
            try:
                jobs.extend(job_objects(json.loads(block)))
            except (ValueError, TypeError):
                warnings.append("Не удалось разобрать блок JSON-LD; использован доступный текст.")
        if jobs:
            if len(jobs) > 1:
                warnings.append("Найдено несколько JobPosting; использована первая запись. Проверьте файл.")
            fields, restrictions = job_fields(jobs[0])
            description = jobs[0].get("description")
            if isinstance(description, str) and description.strip():
                description_parser = SavedHTML()
                description_parser.feed(description)
                description_parser.close()
                description_text = description_parser.text
                if len(description_text) > len(text):
                    text, method, links = description_text, "json_ld", description_parser.links(description_parser.root)
                else:
                    # A short JSON-LD may contain an extra instruction missing from the visible block.
                    for instruction in must_include(description_text, markers):
                        if instruction not in text:
                            text += "\n\n" + instruction
        if not text.strip():
            raise ValueError("Не найден изолированный текст вакансии (JobPosting, article или main). Сохраните описание в TXT/MD; весь HTML в output не копируется.")
        if not known(fields["title"]) and scope is not None:
            headings = [node for node in parser.walk(scope) if node.tag == "h1"]
            if len(headings) == 1:
                fields["title"] = clean(parser.content(headings[0]))
        if not known(fields["url"]):
            fields["url"] = canonical_url(parser.canonical)
        if not known(fields["url"]):
            fields["url"] = canonical_url(parser.meta.get("og:url"))
    labels = labelled(text)
    for key, value in labels.items():
        if not known(fields[key]):
            fields[key] = value
    if not known(fields["title"]):
        heading = re.search(r"(?m)^#\s+(.+)$", text)
        if heading:
            fields["title"] = clean(heading.group(1))
    fields["url"] = canonical_url(fields["url"])
    if not known(fields["url"]):
        vacancy_url = re.search(r"https?://(?:[\w-]+\.)?hh\.[a-z]{2,}/vacancy/\d+[^\s<>]*", text, re.I)
        if vacancy_url:
            fields["url"] = canonical_url(vacancy_url.group(0))
    if not known(fields["salary"]):
        money = re.search(r"(?im)^\s*((?:(?:от|до|from|up to)\s+)?\d[\d \u00a0]*(?:[–—-]\s*\d[\d \u00a0]*)?\s*(?:₽|руб\.?|RUB|USD|EUR|AMD|\$|€)(?:\s+(?:на руки|до вычета налогов|gross|net))?)\s*$", text)
        if money:
            fields["salary"] = clean(money.group(1))
    item = {**fields, "text": text or UNKNOWN, "warnings": warnings, "links": links,
            "text_extraction": {"version": 1, "method": method},
            "applicant_locations": restrictions, "source_files": [f"inbox/{path.name}"]}
    return sanitize_vacancy(item)


def sanitize_vacancy(item):
    removed = set()
    for key in (*FIELDS, "text"):
        item[key], kinds = redact_text(item[key])
        removed.update(kinds)
    item["url"] = canonical_url(item["url"])
    for link in item["links"]:
        link["text"], kinds = redact_text(link["text"])
        removed.update(kinds)
        link["url"] = safe_url(link["url"])
    item["applicant_locations"] = [redact_text(value)[0] for value in item["applicant_locations"]]
    if removed:
        item["warnings"].append("Удалены секреты или служебные параметры: " + ", ".join(sorted(removed)))
    return item


def read_cached(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 2 or value.get("id") != path.stem:
        raise ValueError("Старый или некорректный JSON: пересоздайте из локального inbox/.")
    extraction = value.get("text_extraction", {})
    if not isinstance(extraction, dict) or extraction.get("version") != 1 or extraction.get("method") not in {"plain_text", "json_ld", "jobposting_microdata", "article", "main", "hh_api"}:
        raise ValueError("JSON не имеет отметки очистки; пересоздайте его локально.")
    if not isinstance(value.get("text"), str) or not known(value["text"]):
        raise ValueError("В JSON отсутствует полный текст вакансии.")
    if secret_findings(json.dumps(value, ensure_ascii=False), path.name):
        raise ValueError("В JSON обнаружены возможные секреты; требуется повторная очистка.")
    if not re.fullmatch(r"(?:hh_\d+|(?:url|local)_[a-f0-9]{20})", path.stem):
        raise ValueError("Некорректный id JSON.")
    result = {key: clean(value.get(key)) for key in FIELDS}
    result.update(text=value["text"], text_extraction=extraction, source_files=[],
                  source_count=value.get("source_count", 1),
                  warnings=[item for item in value.get("warnings", []) if isinstance(item, str)],
                  applicant_locations=[item for item in value.get("applicant_locations", []) if isinstance(item, str)],
                  links=[item for item in value.get("links", []) if isinstance(item, dict) and isinstance(item.get("text"), str) and isinstance(item.get("url"), str)])
    return sanitize_vacancy(result)


def country_kind(value, explicit=False):
    text = norm(value)
    if not known(value):
        return "unknown"
    if re.search(r"(?:вне|за пределами|outside|except)\s+(?:росси\w*|рф|russia)", text):
        return "foreign"
    russian = bool(re.search(RU, text))
    foreign = bool(re.search(FOREIGN, text))
    if russian and foreign:
        return "mixed"
    if russian:
        return "russia"
    if foreign:
        return "foreign"
    if explicit and not re.search(r"(?:мир|world|люб|any|несколько|multiple|европа|europe|снг|cis)", text):
        return "foreign"
    return "unknown"


def has_remote(text):
    text = norm(text)
    text = re.sub(r"(?:не\s+удален\w*|без\s+удален\w*|no\s+remote|not\s+remote)", "", text)
    text = re.sub(r"удален\w*(?:\s+(?:работ\w*|формат\w*|режим\w*|занятост\w*)){0,2}\s+(?:не\s+(?:предусмотр\w*|рассматр\w*|доступ\w*|возмож\w*)|невозмож\w*|нет|нельзя|исключен\w*)", "", text)
    return bool(re.search(REMOTE, text))


def work_policy(vacancy):
    text = vacancy["text"] if known(vacancy["text"]) else ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    work_field = vacancy["work_format"] if known(vacancy["work_format"]) else ""
    lines = list(dict.fromkeys(([work_field] if work_field else []) + lines))
    normalized = norm("\n".join(lines))
    remote = any(has_remote(line) for line in lines)
    office_lines = [line for line in lines if re.search(OFFICE, norm(line))]
    hybrid = any(re.search(HYBRID, norm(line)) for line in office_lines)
    if not known(vacancy["work_format"]):
        modes = (["удалённо"] if remote else []) + (["гибрид"] if hybrid else ["офис"] if office_lines else [])
        vacancy["work_format"] = " / ".join(modes) or UNKNOWN
    country = country_kind(vacancy["country"], explicit=True)
    if country == "unknown":
        country = country_kind(vacancy["location"])
    evidence = []
    for line in lines:
        n = norm(line)
        restriction = re.search(r"(?:только|исключительно)\s+(?:(?:на территории|из|в)\s+)?(?:росси\w*|рф)\b|(?:only\s+(?:in|from)\s+russia|russia\s+only)|(?:долж\w*|обязатель\w*|необходимо)\s+(?:находиться|проживать|работать|быть)\s+(?:в|из|на территории)\s+(?:росси\w*|рф)", n)
        if remote and restriction:
            return {"compatible": False, "reason": "Удалённая работа требует нахождения в России.", "evidence": [line]}
    restrictions = vacancy.get("applicant_locations", [])
    if remote and restrictions and all(country_kind(item, explicit=True) == "russia" for item in restrictions):
        return {"compatible": False, "reason": "Доступна удалённая работа только из России (applicantLocationRequirements).", "evidence": restrictions}
    explicit_choice = bool(re.search(r"(?:или|либо|or)\s+(?:полностью\s+)?" + REMOTE + r"|" + REMOTE + r".{0,45}\b(?:или|либо|or)\b.{0,35}" + OFFICE + r"|(?:полностью\s+удален\w*|fully\s+remote|full\s+remote|можно\s+работать\s+удален\w*)", normalized))
    delayed_remote = any(has_remote(line) and re.search(r"(?:после|по окончании|after).{0,45}(?:испытательн\w*|probation|\d+\s*(?:мес\w*|недел\w*|дн\w*|months?|weeks?|days?))", norm(line)) for line in lines)
    russian_office, unknown_office = False, False
    for line in office_lines:
        local_country = country_kind(line)
        if local_country == "unknown":
            local_country = country
        if local_country == "mixed":
            local_country = "foreign" if re.search(r"\b(?:или|либо|or)\b", norm(line)) else "unknown"
        required = delayed_remote or bool(re.search(r"обязатель\w*|необходимо|посещ\w*|испытательн\w*|первые\s+\d+|mandatory|must|probation|onboarding", norm(line)))
        if local_country == "russia":
            russian_office = True
            evidence.append(line)
            if not remote or required or (hybrid and not explicit_choice):
                return {"compatible": False, "reason": "Обязательный офис или гибрид в России.", "evidence": evidence}
        elif local_country == "unknown":
            unknown_office = True
    if remote and (not hybrid or explicit_choice) and not (delayed_remote and unknown_office):
        return {"compatible": True, "reason": "Удалённый формат доступен.", "evidence": [line for line in lines if has_remote(line)]}
    if office_lines and not russian_office and not unknown_office:
        return {"compatible": True, "reason": "Офис/гибрид находится вне России.", "evidence": office_lines}
    return {"compatible": None, "reason": "Неизвестно, совместим ли формат работы; проверьте страну и обязательность присутствия.", "evidence": office_lines}


def load_markers(root):
    """Буквальные фразы; комментарий начинается с # после пробела либо в начале строки."""
    path = root / "rules/markers.txt"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError as error:
        raise ValueError("Не найден rules/markers.txt. Восстановите файл маркеров из репозитория.") from error
    phrases = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        phrase = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        if phrase:
            key = re.sub(r"\s+", " ", phrase.lower().replace("ё", "е"))
            phrases.setdefault(key, phrase)
    if not phrases:
        raise ValueError("rules/markers.txt не содержит ни одной фразы.")
    expressions = []
    for phrase in phrases.values():
        pieces = re.split(r"(\s+)", phrase)
        expression = "".join(r"\s+" if piece.isspace() else "".join(
            "[её]" if character.casefold() in {"е", "ё"} else re.escape(character)
            for character in piece) for piece in pieces)
        if phrase[0].isalnum() or phrase[0] == "_":
            expression = r"(?<!\w)" + expression
        if phrase[-1].isalnum() or phrase[-1] == "_":
            expression += r"(?!\w)"
        expressions.append(expression)
    return re.compile("|".join(expressions), re.I)


def must_include(text, markers):
    # Возвращаем исходные абзацы, включая переносы строк. Нормализация — только для поиска.
    fragments = []
    for paragraph in re.split(r"\r?\n[ \t]*\r?\n", text):
        match = markers.search(paragraph)
        if match:
            start = paragraph.rfind("\n", 0, match.start()) + 1
            fragments.append(paragraph[start:])
    return list(dict.fromkeys(fragments))


def vacancy_id(vacancy):
    url = vacancy["url"]
    if known(url):
        parsed = urlsplit(url)
        match = re.fullmatch(r"/vacancy/(\d+)", parsed.path)
        if match and re.fullmatch(r"(?:[a-z0-9-]+\.)?hh\.[a-z]{2,}", parsed.hostname or ""):
            return "hh_" + match.group(1)
        return "url_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    content = norm(vacancy["text"])
    if content == norm(UNKNOWN):
        content = norm(vacancy["title"] + " " + vacancy["company"])
    return "local_" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:20]


def read_terms(path):
    return list(dict.fromkeys(line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
                              if line.strip() and not line.lstrip().startswith("#")))


def load_rules(root):
    try:
        import yaml
    except ImportError as error:
        raise ValueError("Не установлен PyYAML. Выполните: .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt") from error
    try:
        rules = yaml.safe_load((root / "rules/search.yaml").read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as error:
        raise ValueError(f"Некорректный rules/search.yaml: {error}") from error
    if not isinstance(rules, dict) or rules.get("version") != 1:
        raise ValueError("search.yaml: ожидается version: 1 и объект настроек.")
    score, skills, roles = rules.get("score"), rules.get("skills"), rules.get("roles")
    expected = {"role_primary", "role_related", "skills", "work_format", "whitelist"}
    if not isinstance(score, dict) or set(score) != expected:
        raise ValueError("search.yaml: неверные компоненты score.")
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in score.values()):
        raise ValueError("search.yaml: веса score должны быть конечными неотрицательными числами.")
    if max(score["role_primary"], score["role_related"]) + score["skills"] + score["work_format"] + score["whitelist"] != 100:
        raise ValueError("search.yaml: максимальная сумма компонентов должна равняться 100.")
    threshold = rules.get("threshold")
    if type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 <= threshold <= 100:
        raise ValueError("search.yaml: threshold должен быть от 0 до 100.")
    if not isinstance(skills, dict) or not skills or not isinstance(roles, list) or not roles:
        raise ValueError("search.yaml: нужны непустые skills и roles.")
    for name, skill in skills.items():
        if not isinstance(skill, dict) or type(skill.get("weight")) not in (int, float) or not math.isfinite(skill["weight"]) or skill["weight"] <= 0:
            raise ValueError(f"search.yaml: неверный вес навыка {name}.")
        if not isinstance(skill.get("aliases"), list) or not skill["aliases"] or not all(isinstance(alias, str) and alias.strip() for alias in skill["aliases"]):
            raise ValueError(f"search.yaml: неверные aliases навыка {name}.")
        if "profile_confirmed" in skill and type(skill["profile_confirmed"]) is not bool:
            raise ValueError(f"search.yaml: profile_confirmed навыка {name} должен быть true или false.")
    seen = set()
    for role in roles:
        if not isinstance(role, dict) or not isinstance(role.get("id"), str) or role["id"] in seen:
            raise ValueError("search.yaml: у ролей должны быть уникальные строковые id.")
        seen.add(role["id"])
        if role.get("tier") not in {"primary", "related"} or not isinstance(role.get("name"), str):
            raise ValueError(f"search.yaml: неверная роль {role['id']}.")
        if not isinstance(role.get("skills"), list) or not role["skills"] or any(skill not in skills for skill in role["skills"]):
            raise ValueError(f"search.yaml: неизвестные или отсутствующие навыки роли {role['id']}.")
        if not isinstance(role.get("aliases"), list) or not role["aliases"] or not all(isinstance(alias, str) and alias.strip() for alias in role["aliases"]):
            raise ValueError(f"search.yaml: неверные aliases роли {role['id']}.")
        if not isinstance(role.get("queries"), list) or not 2 <= len(role["queries"]) <= 3 or not all(isinstance(query, str) and query.strip() for query in role["queries"]):
            raise ValueError(f"search.yaml: у роли {role['id']} должно быть 2–3 поисковых запроса.")
    return rules


def evaluate(vacancy, rules, whitelist, blacklist):
    search_text = "\n".join(vacancy[key] for key in ("title", "company", "text"))
    role, alias, role_source = None, None, UNKNOWN
    for source, haystack in (("title", vacancy["title"]), ("text", vacancy["text"])):
        if source == "text" and known(vacancy["title"]):
            break
        candidates = [(len(norm(alias)), candidate["tier"] == "primary", -index, candidate, alias)
                      for index, candidate in enumerate(rules["roles"])
                      for alias in candidate["aliases"] if phrase_in(alias, haystack)]
        if candidates:
            _, _, _, role, alias = max(candidates, key=lambda item: item[:3])
            role_source = source
            break
    matched_skills, unconfirmed_skills, matched_weight, total_weight = [], [], 0, 0
    if role:
        for name in dict.fromkeys(role["skills"]):
            skill = rules["skills"][name]
            total_weight += skill["weight"]
            aliases = [alias for alias in skill["aliases"] if phrase_in(alias, search_text)]
            if aliases:
                match = {"id": name, "weight": skill["weight"], "aliases": aliases}
                if skill.get("profile_confirmed", True):
                    matched_weight += skill["weight"]
                    matched_skills.append(match)
                else:
                    unconfirmed_skills.append(match)
    white = [term for term in whitelist if phrase_in(term, search_text)]
    black = [term for term in blacklist if phrase_in(term, search_text)]
    policy = work_policy(vacancy)
    weights = rules["score"]
    breakdown = {
        "role": weights["role_" + role["tier"]] if role else 0,
        "skills": round(weights["skills"] * matched_weight / total_weight, 2) if total_weight else 0,
        "work_format": weights["work_format"] if policy["compatible"] is True else 0,
        "whitelist": weights["whitelist"] if white else 0,
    }
    score = round(min(100, sum(breakdown.values())), 2)
    reasons = []
    if black:
        reasons.append("Blacklist: " + ", ".join(black))
    if policy["compatible"] is False:
        reasons.append(policy["reason"])
    if reasons:
        decision = "отклонена"
    elif policy["compatible"] is None or role_source == "text" or not role:
        decision = "проверить"
        reasons.append(policy["reason"] if policy["compatible"] is None else "Не удалось надёжно определить роль по названию.")
    elif score < rules["threshold"]:
        decision = "ниже порога"
        reasons.append(f"Оценка {score:g} ниже порога {rules['threshold']:g}.")
    else:
        decision = "подходит"
        reasons.append(f"Оценка {score:g} достигает порога {rules['threshold']:g}; формат совместим.")
    if any("несколько JobPosting" in warning for warning in vacancy["warnings"]) and decision != "отклонена":
        decision = "проверить"
        reasons.append("В HTML несколько вакансий.")
    return {
        "score": score, "score_breakdown": breakdown, "threshold": rules["threshold"],
        "role": {"id": role["id"], "name": role["name"], "tier": role["tier"], "alias": alias, "source": role_source} if role else UNKNOWN,
        "matched_skills": matched_skills, "unconfirmed_skills": unconfirmed_skills,
        "skill_weights": {"matched": matched_weight, "total": total_weight},
        "whitelist_matches": white, "blacklist_matches": black, "work_policy": policy,
        "decision": decision, "reasons": reasons,
        "profile_todos": ([role["profile_note"]] if role and role.get("profile_note") else []) + [
            "TODO: уточнить опыт с " + item["id"] + "; интерес к поиску не подтверждает владение навыком."
            for item in unconfirmed_skills],
    }


def merge_sources(vacancies, markers):
    # Предпочитаем наиболее полную запись, затем наиболее полный текст.
    ranked = sorted(vacancies, key=lambda item: (sum(known(item[key]) for key in FIELDS), len(item["text"])), reverse=True)
    merged = dict(ranked[0])
    for key in FIELDS:
        merged[key] = next((item[key] for item in ranked if known(item[key])), UNKNOWN)
    for key in ("source_files", "warnings", "applicant_locations"):
        merged[key] = list(dict.fromkeys(value for item in vacancies for value in item[key]))
    merged["source_files"].sort()
    merged["source_count"] = len(merged["source_files"]) or ranked[0].get("source_count", 1)
    merged["links"] = []
    for item in vacancies:
        for link in item.get("links", []):
            if link not in merged["links"]:
                merged["links"].append(link)
    merged["must_include"] = list(dict.fromkeys(instruction for item in vacancies for instruction in must_include(item["text"], markers)))
    return merged


def atomic_write(path, content, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding=encoding) == content:
        return
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding=encoding, newline="", dir=path.parent,
                                         prefix="." + path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def read_tracker(path):
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(CSV_FIELDS):
            raise ValueError("tracker.csv: неверные колонки; существующий файл не изменён.")
        rows = {}
        for row in reader:
            if not row.get("id") or None in row or any(value is None for value in row.values()):
                raise ValueError("tracker.csv: повреждённая строка; файл не изменён.")
            if row["id"] in rows:
                raise ValueError("tracker.csv: обнаружены повторяющиеся id; устраните их вручную.")
            rows[row["id"]] = row
        return rows


def write_tracker(path, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows.values())
    atomic_write(path, stream.getvalue(), encoding="utf-8-sig")


def run(root):
    rules = load_rules(root)
    markers = load_markers(root)
    whitelist = read_terms(root / "rules/whitelist.txt")
    blacklist = read_terms(root / "rules/blacklist.txt")
    tracker_path = root / "tracker.csv"
    rows = read_tracker(tracker_path)
    inbox = root / "inbox"
    grouped, errors = {}, 0
    for path in sorted(inbox.iterdir() if inbox.is_dir() else [], key=lambda item: item.name.casefold()):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            continue
        try:
            vacancy = parse_source(path, markers)
            if not known(vacancy["text"]) and not any(known(vacancy[key]) for key in FIELDS):
                raise ValueError("Файл пуст или не содержит доступного текста/метаданных.")
            grouped.setdefault(vacancy_id(vacancy), []).append(vacancy)
        except (OSError, ValueError, TypeError, RecursionError) as error:
            errors += 1
            print(f"ОШИБКА {path.name}: {error}", file=sys.stderr)
    for path in sorted((root / "output").glob("*.json")):
        if path.stem in grouped:
            continue
        try:
            grouped[path.stem] = [read_cached(path)]
        except (OSError, ValueError, TypeError) as error:
            errors += 1
            print(f"ОШИБКА output/{path.name}: {error}", file=sys.stderr)
    if not grouped:
        if not tracker_path.exists():
            write_tracker(tracker_path, rows)
        print("Нет доступных вакансий в inbox/ или очищенных JSON в output/.")
        return 1 if errors else 0
    today = datetime.now(EREVAN).date().isoformat()
    counts = {}
    for identifier, sources in grouped.items():
        vacancy = merge_sources(sources, markers)
        assessment = evaluate(vacancy, rules, whitelist, blacklist)
        previous = rows.get(identifier, {})
        public = {key: value for key, value in vacancy.items() if key != "source_files"}
        result = {"schema_version": 2, "id": identifier, "first_seen": previous.get("дата") or today,
                  **public, **assessment}
        if secret_findings(json.dumps(result, ensure_ascii=False), f"output/{identifier}.json"):
            raise ValueError(f"output/{identifier}.json содержит возможные секреты; запись остановлена.")
        output_path = root / "output" / f"{identifier}.json"
        atomic_write(output_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        rows[identifier] = {
            "id": identifier, "дата": previous.get("дата") or today,
            "компания": vacancy["company"], "должность": vacancy["title"], "ссылка": vacancy["url"],
            "оценка": f"{assessment['score']:g}",
            "статус": previous["статус"] if "статус" in previous else assessment["decision"],
            "заметка": previous.get("заметка", ""),
        }
        counts[assessment["decision"]] = counts.get(assessment["decision"], 0) + 1
        parts = assessment["score_breakdown"]
        print(f"{identifier}: {assessment['decision']}; {assessment['score']:g}/100 "
              f"(роль {parts['role']:g}, навыки {parts['skills']:g}, формат {parts['work_format']:g}, whitelist {parts['whitelist']:g})")
        for reason in assessment["reasons"]:
            print("  " + reason)
        if vacancy["must_include"]:
            print(f"  Требований к отклику: {len(vacancy['must_include'])}; см. must_include в JSON.")
        for warning in vacancy["warnings"]:
            print("  Внимание: " + warning)
    write_tracker(tracker_path, rows)
    print(f"Готово: {len(grouped)} вакансий; ошибок файлов: {errors}. Результаты: output/ и tracker.csv.")
    return 1 if errors else 0


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        return run(Path(__file__).resolve().parent)
    except (OSError, ValueError, TypeError) as error:
        print(f"ОШИБКА: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

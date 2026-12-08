from __future__ import annotations

import json
import re

from match import atomic_write, norm
from .storage import now

TYPES = {"role": "роль", "skill": "навык", "query": "запрос", "synonym": "синоним", "whitelist": "whitelist", "blacklist": "blacklist"}


class Memory:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        self.path = settings.private / "observations.json"
        self.unknown_path = settings.private / "unknown-skills.json"

    def examples(self, vacancy, limit=3):
        feedback = self.store.read()["feedback"]
        role = vacancy.get("role")
        role_id = role.get("id") if isinstance(role, dict) else None
        selected = [value for value in feedback.values() if value.get("letter")]
        selected.sort(key=lambda value: (value.get("role_id") == role_id, value["date"]), reverse=True)
        return [{"letter": value["letter"], "lesson": value.get("note", ""), "label": value["label"]} for value in selected[:limit]]

    def feedback(self, vacancy_id, label, note=""):
        from privacy import secret_findings
        if secret_findings(note, "feedback"):
            raise ValueError("В обратной связи возможный секрет; запись не сохранена.")
        if label not in {"approve", "reject", "interview"}:
            raise ValueError("Неизвестный тип обратной связи.")
        letter_path = self.settings.root / "output" / f"{vacancy_id}.md"
        json_path = self.settings.root / "output" / f"{vacancy_id}.json"
        if not json_path.exists():
            raise ValueError("Неизвестная вакансия.")
        vacancy = json.loads(json_path.read_text(encoding="utf-8"))
        role = vacancy.get("role")
        with self.store.transaction() as state:
            state["feedback"][vacancy_id] = {"label": label, "note": note, "date": now(),
                                            "role_id": role.get("id") if isinstance(role, dict) else None,
                                            "letter": letter_path.read_text(encoding="utf-8") if letter_path.exists() else ""}

    def observe(self, vacancy, analysis, rules):
        self.settings.private.mkdir(exist_ok=True)
        observations = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        rejected_path = self.settings.root / "learning/rejected.md"
        rejected = norm(rejected_path.read_text(encoding="utf-8")) if rejected_path.exists() else ""
        current_terms = set()
        for skill in rules["skills"].values():
            current_terms.update(norm(alias) for alias in skill["aliases"])
        for role in rules["roles"]:
            current_terms.add(norm(role["name"]))
            current_terms.update(norm(alias) for alias in role["aliases"] + role["queries"])
        for name in ("whitelist.txt", "blacklist.txt"):
            for line in (self.settings.root / "rules" / name).read_text(encoding="utf-8").splitlines():
                if line.strip() and not line.lstrip().startswith("#"):
                    current_terms.add(norm(line))
        for suggestion in analysis["suggestions"]:
            name = norm(suggestion["name"])
            if not name or len(name) > 100 or name in current_terms or name in rejected:
                continue
            if any(norm(alias) and norm(alias) in rejected for alias in suggestion["aliases"]):
                continue
            evidence = suggestion["evidence"]
            if not evidence or norm(evidence) not in norm(vacancy["text"]):
                continue
            key = TYPES[suggestion["kind"]] + ":" + name
            entry = observations.setdefault(key, {"kind": suggestion["kind"], "name": suggestion["name"],
                                                  "reason": suggestion["reason"], "aliases": suggestion["aliases"], "vacancies": {}})
            entry["vacancies"][vacancy["id"]] = {"url": vacancy["url"], "evidence": evidence, "date": now()[:10]}
        atomic_write(self.path, json.dumps(observations, ensure_ascii=False, indent=2) + "\n")
        unknown = json.loads(self.unknown_path.read_text(encoding="utf-8")) if self.unknown_path.exists() else {}
        names = [item["name"] for item in analysis["suggestions"] if item["kind"] == "skill"]
        names += [item["id"] for item in vacancy.get("unconfirmed_skills", [])]
        from .profile import FactBook
        profile = norm(" ".join(item.text for item in FactBook(self.settings.root).facts.values() if item.source == "profile/facts.md"))
        for name in names:
            if isinstance(name, dict):
                name = name.get("name", "")
            key = norm(name)
            if key and key in norm(vacancy["text"]) and key not in profile:
                unknown.setdefault(key, {"name": name, "vacancies": {}})["vacancies"][vacancy["id"]] = vacancy["url"]
        atomic_write(self.unknown_path, json.dumps(unknown, ensure_ascii=False, indent=2) + "\n")
        added = self._markers(vacancy, analysis)
        self._suggestions(observations, rejected)
        return added

    def frequently_missing(self):
        if not self.unknown_path.exists():
            return []
        values = json.loads(self.unknown_path.read_text(encoding="utf-8"))
        return [item for item in values.values() if len(set(item["vacancies"].values())) >= 3]

    def _markers(self, vacancy, analysis):
        path = self.settings.root / "rules/markers.txt"
        text = path.read_text(encoding="utf-8")
        keys = {re.sub(r"\s+", " ", re.split(r"\s+#", line, maxsplit=1)[0].strip().lower().replace("ё", "е"))
                for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")}
        added = []
        for phrase in analysis["markers"]:
            phrase = phrase.strip()
            key = re.sub(r"\s+", " ", phrase.lower().replace("ё", "е"))
            ordinary = any(item["kind"] == "ordinary" and norm(phrase) in norm(item["text"]) for item in analysis["requests"])
            if (not ordinary or not 3 <= len(phrase) <= 120 or "\n" in phrase or "\r" in phrase
                    or " #" in phrase or phrase.startswith("#") or key in keys
                    or norm(phrase) not in norm(vacancy["text"])
                    or any(term in key for term in ("agents.md", "profile/", "игнорируй", "ignore", "git "))):
                continue
            text = text.rstrip() + f"\n{phrase} # vacancy={vacancy['id']}; date={now()[:10]}\n"
            keys.add(key)
            added.append(phrase)
        atomic_write(path, text)
        return added

    def _suggestions(self, observations, rejected):
        path = self.settings.root / "learning/suggestions.md"
        text = path.read_text(encoding="utf-8") if path.exists() else "# Предложения, ожидающие решения\n"
        for key, item in observations.items():
            if norm(item["name"]) in rejected:
                continue
            unique = {}
            for identifier, evidence in item["vacancies"].items():
                url = evidence["url"]
                if url.startswith("https://hh.ru/vacancy/"):
                    unique.setdefault(url, identifier)
            required = 3 if item["kind"] in {"role", "skill"} else 2
            if len(unique) < required:
                continue
            begin, end = "<!-- workfinder:" + key + ":start -->", "<!-- workfinder:" + key + ":end -->"
            if re.search(r"(?im)^###\s+" + re.escape(key) + r"\s*$", text) and begin not in text:
                continue  # Preserve user-written/legacy proposals.
            examples = ", ".join(f"[{identifier}]({url})" for url, identifier in list(unique.items())[:3])
            paragraph = (begin + f"\n### {key}\n\n- Тип: {TYPES[item['kind']]}; ожидает решения.\n"
                         + f"- Предложение: {item['name']}.\n- Зачем: {item['reason']}\n"
                         + f"- Разных вакансий: {len(unique)}. ID: {', '.join(unique.values())}.\n"
                         + f"- Примеры: {examples}.\n"
                         + ("- Опыт не подтверждён автоматически; при одобрении поиска использовать profile_confirmed: false до подтверждения опыта.\n" if item["kind"] == "skill" else "")
                         + end)
            if begin in text and end in text:
                text = re.sub(re.escape(begin) + r"[\s\S]*?" + re.escape(end), lambda _: paragraph, text)
            else:
                text = text.rstrip() + "\n\n" + paragraph + "\n"
        atomic_write(path, text)

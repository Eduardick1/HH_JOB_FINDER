"""Совместимость с проверенным offline-ядром; импорт не выполняет сетевых запросов."""

import json
from pathlib import Path

import match as legacy
from privacy import secret_findings


class Matcher:
    def __init__(self, root: Path):
        self.root = root
        self.rules = legacy.load_rules(root)
        self.markers = legacy.load_markers(root)
        self.whitelist = legacy.read_terms(root / "rules/whitelist.txt")
        self.blacklist = legacy.read_terms(root / "rules/blacklist.txt")

    def evaluate(self, vacancy):
        item = dict(vacancy)
        item.setdefault("warnings", [])
        item.setdefault("applicant_locations", [])
        result = legacy.evaluate(item, self.rules, self.whitelist, self.blacklist)
        return {**item, **result, "must_include": legacy.must_include(item["text"], self.markers)}

    def save(self, vacancy):
        value = {key: item for key, item in vacancy.items() if not key.startswith("_") and key != "source_files"}
        value.update(schema_version=2, source_count=value.get("source_count", 1))
        name = f"output/{value['id']}.json"
        existing = self.root / name
        if existing.exists():
            previous = json.loads(existing.read_text(encoding="utf-8"))
            if previous.get("first_seen"):
                value["first_seen"] = previous["first_seen"]
        payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        if secret_findings(payload, name):
            raise ValueError("Очищенный JSON содержит возможные секреты; запись остановлена.")
        legacy.atomic_write(self.root / name, payload)

    def track(self, vacancy, status=None, note=None):
        path = self.root / "tracker.csv"
        rows = legacy.read_tracker(path)
        previous = rows.get(vacancy["id"], {})
        rows[vacancy["id"]] = {
            "id": vacancy["id"], "дата": previous.get("дата") or legacy.datetime.now(legacy.EREVAN).date().isoformat(),
            "компания": vacancy["company"], "должность": vacancy["title"], "ссылка": vacancy["url"],
            "оценка": str(vacancy["score"]),
            "статус": status if status is not None else previous.get("статус", vacancy["decision"]),
            "заметка": (previous.get("заметка", "") + ("; " if previous.get("заметка") else "") + note
                        if note and note not in previous.get("заметка", "") else previous.get("заметка", "")),
        }
        legacy.write_tracker(path, rows)

from dataclasses import dataclass
import re

from .storage import digest


@dataclass(frozen=True)
class Fact:
    id: str
    text: str
    source: str


class FactBook:
    def __init__(self, root, store=None, vacancy_id=None):
        self.root = root
        self.facts = {}
        for name in ("facts.md", "resume.md"):
            path = root / "profile" / name
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            skip = False
            collected = []
            for line in text.splitlines():
                if line.startswith("#"):
                    skip = "TODO" in line.upper()
                    continue
                if skip or "TODO" in line or line.lstrip().startswith("- ["):
                    continue
                if line.startswith("- "):
                    collected.append(line[2:].strip())
                elif line.strip() and collected and line.startswith(" "):
                    collected[-1] += " " + line.strip()
                elif name == "resume.md" and line.strip() and not line.startswith("<!--"):
                    collected.append(line.strip())
            for value in collected:
                identifier = ("f_" if name == "facts.md" else "r_") + digest(value)[:12]
                self.facts[identifier] = Fact(identifier, value, "profile/" + name)
        if store and vacancy_id:
            for item in store.read()["questions"].values():
                if item["vacancy_id"] == vacancy_id and item.get("answer"):
                    identifier = "answer_" + item["id"]
                    self.facts[identifier] = Fact(identifier, item["text"] + ": " + item["answer"], "explicit user answer for this vacancy")

    def records(self):
        return [{"id": item.id, "text": item.text, "source": item.source} for item in self.facts.values()]

    def supports(self, identifiers):
        return bool(identifiers) and all(identifier in self.facts for identifier in identifiers)

    def contacts(self):
        primary = "\n".join(item.text for item in self.facts.values() if item.source == "profile/facts.md")
        email = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", primary)
        telegram = re.search(r"https://t\.me/[A-Za-z0-9_]+", primary)
        return {"email": email.group(0) if email else "", "telegram": telegram.group(0) if telegram else ""}

    def resume_url(self):
        text = "\n".join(item.text for item in self.facts.values())
        match = re.search(r"https://hh\.ru/resume/[a-f0-9]+", text)
        return match.group(0) if match else ""

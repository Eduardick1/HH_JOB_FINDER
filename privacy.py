"""Локальная очистка и проверка секретов. Значения секретов не попадают в отчёт."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "[REDACTED]"
SECRET_NAME = r"(?:api[_-]?key|api[_-]?token|secret[_-]?key|aws[_-]?secret[_-]?access[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret|token|secret|password|passwd|pwd|пароль|токен|cookie|session[_-]?id|csrftoken|xsrf[_-]?token|hhuid|hhtoken|_xsrf)"
PATTERNS = (
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|$)")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("service token", re.compile(r"\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{20,}|AIza[A-Za-z0-9_-]{30,})\b")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("Telegram bot token", re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("credential assignment", re.compile(r"(?i)(?<![\w-])[\"']?" + SECRET_NAME + r"[\"']?\s*[:=]\s*[\"']?([^\s\"'`,;<>\{\}\[\]]{6,})")),
    ("authorization header", re.compile(r"(?i)\b(?:authorization\s*[:=]\s*[\"']?\s*(?:bearer|basic)\s+|bearer\s+)[A-Za-z0-9_./+=-]{12,}")),
    ("cookie header", re.compile(r"(?im)^\s*(?:cookie|set-cookie)\s*:\s*[^\r\n]+")),
    ("browser session store", re.compile(r"(?i)[\"'](?:cookies|localStorage)[\"']\s*:\s*\[")),
    ("URL credentials", re.compile(r"(?i)\b(?:https?|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^\s/@:]+:[^\s/@]+@[^\s<>]+")),
)
URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.I)
SENSITIVE_QUERY = re.compile(r"token|secret|password|passwd|authorization|session|cookie|csrf|xsrf|api[_-]?key|^code$|^auth$|^hhuid$", re.I)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str


def safe_url(value):
    """Оставляет адрес назначения, удаляя логин, пароль, секретные параметры и fragment."""
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return ""
        host = parsed.hostname
        if ":" in host:
            host = "[" + host + "]"
        if parsed.port:
            host += ":" + str(parsed.port)
        query = [(key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
                 if not SENSITIVE_QUERY.search(key)]
        return urlunsplit((parsed.scheme.lower(), host, parsed.path, urlencode(query), ""))
    except ValueError:
        return ""


def redact_text(text):
    redactions = set()
    for kind, pattern in PATTERNS:
        def replace(match):
            redactions.add(kind)
            return REDACTED
        text = pattern.sub(replace, text)

    def replace_url(match):
        original = match.group(0)
        # Keep sentence punctuation outside the parsed URL.
        url = original.rstrip(".,;!?)")
        suffix = original[len(url):]
        cleaned = safe_url(url)
        if cleaned != url:
            redactions.add("URL parameters")
        return (cleaned or REDACTED) + suffix
    return URL_PATTERN.sub(replace_url, text), sorted(redactions)


def secret_findings(text, path):
    findings = set()
    for kind, pattern in PATTERNS:
        for match in pattern.finditer(text):
            findings.add(Finding(path, text.count("\n", 0, match.start()) + 1, kind))
    for match in URL_PATTERN.finditer(text):
        try:
            parsed = urlsplit(match.group(0).rstrip(".,;!?)"))
            if any(SENSITIVE_QUERY.search(key) and value and value != REDACTED
                   for key, value in parse_qsl(parsed.query)):
                findings.add(Finding(path, text.count("\n", 0, match.start()) + 1, "secret URL parameter"))
        except ValueError:
            findings.add(Finding(path, text.count("\n", 0, match.start()) + 1, "invalid URL"))
    return sorted(findings, key=lambda item: (item.path, item.line, item.kind))


def scan_bytes(data, path):
    """Проверяет текст, PDF-текст, метаданные и ссылки; не распечатывает содержимое."""
    findings = secret_findings(data.decode("latin-1"), path)
    if path.lower().endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted:
                return findings + [Finding(path, 0, "encrypted PDF cannot be checked")]
            if reader.attachments:
                findings.append(Finding(path, 0, "PDF contains embedded files"))
            strings = [str(reader.metadata or {})]
            for page in reader.pages:
                content = page.extract_text() or ""
                if not content.strip():
                    findings.append(Finding(path, 0, "PDF page has no readable text"))
                strings.append(content)
                for annotation in page.get("/Annots", []):
                    strings.append(str(annotation.get_object()))
            findings += secret_findings("\n".join(strings), path)
        except ImportError:
            findings.append(Finding(path, 0, "pypdf is required to check PDFs"))
        except Exception:
            findings.append(Finding(path, 0, "PDF could not be checked"))
    else:
        try:
            text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
            if "\x00" in text:
                raise UnicodeError("binary")
            findings += secret_findings(text, path)
        except UnicodeError:
            findings.append(Finding(path, 0, "binary or unsupported encoding cannot be checked"))
    return sorted(set(findings), key=lambda item: (item.path, item.line, item.kind))

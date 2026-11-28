"""Поиск и маскирование секретов в строках кода (без LLM)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from pr_reviewer.review.paths import matches_any

# Имя переменной/ключа, по которому понятно, что значение — секрет. Префикс допускается:
# DB_PASSWORD, client_secret, TELEGRAM_BOT_TOKEN, SECRET_KEY, aws_access_key ...
_KEY = (
    r"[\w.-]*(?:password|passwd|pwd|secret|secret_?key|private_?key|api_?key|access_?key"
    r"|access_?token|auth_?token|token)"
)

# (название, регулярное выражение, номер группы со значением; 0 — всё совпадение)
_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b"), 0),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), 0),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), 0),
    ("OpenAI/Anthropic API key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}"), 0),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"), 0),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"), 0),
    # Значение в кавычках: SECRET_KEY = '...', "client_secret": "...", password: "..."
    (
        "password/secret",
        re.compile(rf"""(?i)\b{_KEY}["']?\s*[:=]\s*["']([^"'\s]{{8,}})["']"""),
        1,
    ),
]

# Только для конфигов (.env, docker-compose, yaml, ini): значение без кавычек — POSTGRES_PASSWORD=...
# В коде такое правило давало бы ложные срабатывания (password = request.POST[...]).
_UNQUOTED = ("password/secret", re.compile(rf"""(?i)\b{_KEY}\s*[:=]\s*([^\s"'#,;()\[\]]{{8,}})\s*$"""), 1)

CONFIG_FILES = [
    ".env",
    ".env.*",
    "*.env",
    "*.yml",
    "*.yaml",
    "*.ini",
    "*.cfg",
    "*.conf",
    "*.properties",
    "*.toml",
]

# Значения-заглушки и подстановки, которые не являются настоящими секретами.
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:your|change|replace|example|dummy|fake|placeholder|xxx|\*{3}|todo|none|null|redacted)"
    r"|\$\{|\{\{|%\(|^\$[A-Z_][A-Z0-9_]*$|^<.*>$"
)

REDACTED = "[REDACTED]"


@dataclass(frozen=True)
class SecretMatch:
    kind: str
    start: int
    end: int


def is_config_file(path: str) -> bool:
    return matches_any(path, CONFIG_FILES)


def find_secrets(text: str, *, config_file: bool = False) -> list[SecretMatch]:
    patterns = _PATTERNS + [_UNQUOTED] if config_file else _PATTERNS
    found: list[SecretMatch] = []
    for kind, rx, group in patterns:
        for m in rx.finditer(text):
            if group and _PLACEHOLDER_RE.search(m.group(group)):
                continue
            span = (m.start(group), m.end(group))
            if any(s.start <= span[0] < s.end for s in found):
                continue  # уже найдено более точным шаблоном
            found.append(SecretMatch(kind, *span))
    return found


def redact(text: str, *, config_file: bool = False) -> str:
    """Заменяет найденные секреты на [REDACTED] — чтобы они не уходили во внешнюю модель."""
    # Построчно: шаблон для конфигов привязан к концу строки.
    return "\n".join(_redact_line(line, config_file) for line in text.split("\n"))


def _redact_line(line: str, config_file: bool) -> str:
    for m in sorted(find_secrets(line, config_file=config_file), key=lambda m: m.start, reverse=True):
        line = line[: m.start] + REDACTED + line[m.end:]
    return line

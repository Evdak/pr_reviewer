"""Модели данных ревью: находки модели и итоговый результат."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator


class Severity(StrEnum):
    info = "info"
    minor = "minor"
    major = "major"
    critical = "critical"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Severity.info: 0, Severity.minor: 1, Severity.major: 2, Severity.critical: 3}
_SEVERITY_ALIASES = {
    "low": Severity.minor,
    "medium": Severity.major,
    "high": Severity.critical,
    "warning": Severity.minor,
    "error": Severity.major,
    "suggestion": Severity.info,
    "nit": Severity.info,
}


class Finding(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    line: int
    end_line: int | None = None  # последняя строка, если проблема занимает несколько строк
    severity: Severity = Severity.minor
    rule_id: str | None = None
    message: str
    suggestion: str | None = None
    # Заполняются движком, а не моделью:
    also_lines: list[int] = []  # другие строки этого же файла с нарушением того же правила
    apply_suggestion: bool = False  # suggestion можно применить кнопкой в GitHub

    @property
    def occurrences(self) -> int:
        return 1 + len(self.also_lines)

    @field_validator("end_line", mode="before")
    @classmethod
    def _coerce_end_line(cls, value: object) -> object:
        return value if isinstance(value, int) and value > 0 else None

    @field_validator("severity", mode="before")
    @classmethod
    def _coerce_severity(cls, value: object) -> object:
        # Модели иногда отвечают "High"/"warning" и т.п. — приводим к нашей шкале, а не падаем.
        if isinstance(value, str):
            v = value.strip().lower()
            if v in Severity.__members__:
                return v
            return _SEVERITY_ALIASES.get(v, Severity.minor)
        return value

    @field_validator("path", mode="before")
    @classmethod
    def _normalize_path(cls, value: object) -> object:
        if isinstance(value, str):
            v = value.strip()
            for prefix in ("a/", "b/", "./"):
                if v.startswith(prefix):
                    v = v[len(prefix):]
            return v
        return value

    @field_validator("rule_id", "suggestion", mode="before")
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        if isinstance(value, str) and value.strip().lower() in {"", "null", "none"}:
            return None
        return value


class LLMReview(BaseModel):
    model_config = ConfigDict(extra="ignore")

    summary: str = ""
    findings: list[Finding] = []


@dataclass(frozen=True)
class FileIssue:
    """Проблема уровня файла (сам файл не должен быть в репозитории)."""

    path: str
    severity: Severity
    rule_id: str
    message: str


@dataclass
class ReviewResult:
    file_issues: list[FileIssue] = field(default_factory=list)
    ignored_count: int = 0  # файлов исключено правилами ignore
    inline: list[Finding] = field(default_factory=list)  # привязаны к строкам diff
    general: list[Finding] = field(default_factory=list)  # строка вне diff — уходят в summary
    hidden_count: int = 0  # отсечены лимитом max_comments
    already_open: int = 0  # совпали с открытыми обсуждениями прошлых ревью и не повторялись
    summaries: list[str] = field(default_factory=list)
    skipped_files: list[tuple[str, str]] = field(default_factory=list)  # (path, причина)
    failed_files: list[str] = field(default_factory=list)  # модель не дала валидный ответ

    @property
    def all_findings(self) -> list[Finding]:
        return self.inline + self.general

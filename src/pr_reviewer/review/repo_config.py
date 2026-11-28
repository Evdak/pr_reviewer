"""Конфигурация ревью, которую команда хранит в репозитории (.pr-reviewer.yml)."""

from __future__ import annotations

import logging
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pr_reviewer.review.schema import Severity

log = logging.getLogger(__name__)

CONFIG_FILENAMES = (".pr-reviewer.yml", ".pr-reviewer.yaml")

# Файлы, которые почти никогда не имеет смысла ревьюить моделью.
DEFAULT_IGNORE = [
    # lock-файлы (*.lock покрывает Pipfile.lock, poetry.lock, uv.lock, Cargo.lock, yarn.lock, ...)
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.sum",
    # сборка и сгенерированное
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.snap",
    "*.pyc",
    "*.pyo",
    "**/__pycache__/**",
    "**/node_modules/**",
    "**/vendor/**",
    "**/dist/**",
    "**/build/**",
    "**/*.egg-info/**",
    # локальные файлы ОС и IDE
    ".DS_Store",
    "Thumbs.db",
    "**/.idea/**",
]


class Rule(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    description: str
    paths: list[str] = []  # пусто — правило применяется ко всем файлам
    severity: Severity | None = None  # рекомендуемая важность нарушения


class ModelOverride(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str | None = None
    name: str | None = None


class RepoConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    language: str | None = None
    model: ModelOverride | None = None
    ignore: list[str] = []
    use_default_ignore: bool = True
    max_comments: int = Field(default=20, ge=0)
    min_severity: Severity = Severity.minor
    # С какой важности открытые замечания роняют проверку (и блокируют merge при Branch protection).
    # none — никогда не блокировать. Не задано — значение сервиса (DEFAULT_FAIL_ON).
    fail_on: Literal["none", "info", "minor", "major", "critical"] | None = None
    # При блокирующих замечаниях ставить ревью со статусом «Changes requested», а не просто комментарий.
    request_changes: bool = False
    # Закрывать (Resolve) свои обсуждения, ставшие Outdated: код в этом месте уже изменён.
    resolve_outdated: bool = True
    instructions: str | None = None  # свободный текст: контекст проекта, соглашения
    rules: list[Rule] = []

    def ignore_patterns(self) -> list[str]:
        return (DEFAULT_IGNORE if self.use_default_ignore else []) + self.ignore


def parse_repo_config(text: str | None) -> tuple[RepoConfig, str | None]:
    """Разбирает YAML. При ошибке возвращает конфиг по умолчанию и текст ошибки для summary."""
    if not text or not text.strip():
        return RepoConfig(), None
    try:
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise ValueError("корень файла должен быть словарём")
        return RepoConfig.model_validate(data), None
    except (yaml.YAMLError, ValueError, ValidationError) as exc:
        log.warning("невалидный .pr-reviewer.yml: %s", exc)
        return RepoConfig(), f"Файл .pr-reviewer.yml не разобран, применены настройки по умолчанию: {exc}"

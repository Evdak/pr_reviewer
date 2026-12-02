"""Настройки сервиса. Все значения читаются из переменных окружения или файла .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- GitHub App ---
    github_app_id: str = ""
    # PEM-ключ приложения: либо содержимое (переводы строк можно передать как \n), либо путь к файлу.
    github_private_key: SecretStr | None = None
    github_private_key_path: Path | None = None
    github_webhook_secret: SecretStr = SecretStr("")
    github_api_url: str = "https://api.github.com"
    # Логин бота вида "my-reviewer[bot]". Если не задан, определяется через GET /app.
    github_bot_login: str | None = None
    # Не ревьюить PR, открытые ботами (dependabot, renovate и т.п.).
    skip_bot_authors: bool = True
    # Ревьюить только репозитории, где в base-ветке есть .pr-reviewer.yml (явное включение).
    require_repo_config: bool = False
    # Имя проверки (Check Run) в PR. Его же выбирают в Branch protection → Require status checks.
    check_name: str = "AI Review"
    # С какой важности замечания проверка падает (если в .pr-reviewer.yml не задано иное):
    # none | info | minor | major | critical
    default_fail_on: str = "critical"
    # Команда в комментарии для ручного запуска полного ревью.
    review_command: str = "/review"

    # --- Очередь ---
    redis_url: str = "redis://localhost:6379/0"
    worker_max_jobs: int = 4
    job_timeout_seconds: int = 900
    job_max_tries: int = 3

    # --- LLM: общее ---
    llm_provider: str = "gigachat"
    review_mode: Literal["auto", "agent", "diff-only"] = "auto"
    github_mcp_command: str = "github-mcp-server"
    llm_timeout_seconds: float = 180.0
    llm_max_output_tokens: int = 8000
    llm_concurrency: int = 2

    # --- GigaChat ---
    gigachat_credentials: SecretStr | None = None  # ключ авторизации (Authorization key) из личного кабинета
    gigachat_scope: str = "GIGACHAT_API_PERS"  # GIGACHAT_API_PERS | GIGACHAT_API_B2B | GIGACHAT_API_CORP
    gigachat_model: str = "GigaChat-2-Max"
    gigachat_base_url: str | None = None
    gigachat_verify_ssl: bool = True
    gigachat_ca_bundle_file: str | None = None  # сертификат НУЦ Минцифры
    gigachat_temperature: float | None = 0.1

    # --- OpenAI (ChatGPT) ---
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-4.1"
    openai_base_url: str | None = None
    openai_temperature: float | None = None  # у reasoning-моделей кастомная температура запрещена

    # --- Anthropic (Claude) ---
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = "medium"  # low | medium | high | xhigh | max
    anthropic_fallbacks: bool = True  # серверный fallback на другую модель, если модель отказалась отвечать

    # --- DeepSeek ---
    deepseek_api_key: SecretStr | None = None
    deepseek_model: str = "deepseek-chat"
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_temperature: float | None = 0.1

    # --- Qwen (Alibaba DashScope, OpenAI-совместимый режим) ---
    qwen_api_key: SecretStr | None = None
    qwen_model: str = "qwen-plus"
    qwen_base_url: str = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    qwen_temperature: float | None = 0.1

    # --- Yandex AI Studio ---
    yandex_api_key: SecretStr | None = None
    yandex_folder_id: str | None = None
    yandex_model: str = "yandexgpt-5.1"

    # --- Ревью ---
    review_language: str = "ru"
    max_files: int = 60
    max_patch_chars: int = 25_000  # больше — файл пропускается как слишком большой
    chunk_chars: int = 40_000  # объём diff в одном запросе к модели
    max_chunks: int = 8
    max_comments_cap: int = 50  # жёсткий предел, который не может превысить .pr-reviewer.yml

    def private_key_pem(self) -> str:
        if self.github_private_key is not None:
            return self.github_private_key.get_secret_value().replace("\\n", "\n")
        if self.github_private_key_path is not None:
            return self.github_private_key_path.read_text(encoding="utf-8")
        raise RuntimeError("Не задан ключ GitHub App: GITHUB_PRIVATE_KEY или GITHUB_PRIVATE_KEY_PATH")


@lru_cache
def get_settings() -> Settings:
    return Settings()

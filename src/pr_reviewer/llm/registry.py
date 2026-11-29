"""Выбор и создание LLM-провайдера по имени."""

from __future__ import annotations

from pr_reviewer.config import Settings
from pr_reviewer.llm.base import LLMError, LLMProvider

PROVIDERS = ("gigachat", "openai", "anthropic", "deepseek", "qwen", "yandex")
_ALIASES = {"chatgpt": "openai", "gpt": "openai", "claude": "anthropic", "giga": "gigachat"}


def normalize_provider(name: str) -> str:
    n = name.strip().lower()
    n = _ALIASES.get(n, n)
    if n not in PROVIDERS:
        raise LLMError(f"неизвестный провайдер '{name}', доступны: {', '.join(PROVIDERS)}")
    return n


def _require(value, env: str) -> str:
    if value is None or not value.get_secret_value():
        raise LLMError(f"провайдер не настроен: задайте {env}")
    return value.get_secret_value()


def create_provider(settings: Settings, provider: str | None = None, model: str | None = None) -> LLMProvider:
    """provider/model из .pr-reviewer.yml переопределяют значения по умолчанию сервиса.

    Ключи доступа берутся только из окружения сервиса, поэтому репозиторий может выбрать
    лишь провайдера, который администратор сервиса уже настроил.
    """
    name = normalize_provider(provider or settings.llm_provider)
    common = {"max_output_tokens": settings.llm_max_output_tokens, "timeout": settings.llm_timeout_seconds}

    if name == "gigachat":
        from pr_reviewer.llm.gigachat_provider import GigaChatProvider

        return GigaChatProvider(
            credentials=_require(settings.gigachat_credentials, "GIGACHAT_CREDENTIALS"),
            scope=settings.gigachat_scope,
            model=model or settings.gigachat_model,
            base_url=settings.gigachat_base_url,
            verify_ssl=settings.gigachat_verify_ssl,
            ca_bundle_file=settings.gigachat_ca_bundle_file,
            temperature=settings.gigachat_temperature,
            **common,
        )

    if name == "anthropic":
        from pr_reviewer.llm.anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            api_key=_require(settings.anthropic_api_key, "ANTHROPIC_API_KEY"),
            model=model or settings.anthropic_model,
            effort=settings.anthropic_effort,
            fallbacks=settings.anthropic_fallbacks,
            **common,
        )

    from pr_reviewer.llm.openai_compat import OpenAICompatProvider

    if name == "openai":
        return OpenAICompatProvider(
            name="openai",
            api_key=_require(settings.openai_api_key, "OPENAI_API_KEY"),
            model=model or settings.openai_model,
            base_url=settings.openai_base_url,
            temperature=settings.openai_temperature,
            **common,
        )
    if name == "yandex":
        key = _require(settings.yandex_api_key, "YANDEX_API_KEY")
        uri = model or settings.yandex_model
        if not uri.startswith("gpt://"):
            if not settings.yandex_folder_id:
                raise LLMError("для короткого имени модели задайте YANDEX_FOLDER_ID")
            uri = f"gpt://{settings.yandex_folder_id}/{uri}"
        return OpenAICompatProvider(
            name=name,
            api_key=key,
            model=uri,
            base_url="https://ai.api.cloud.yandex.net/v1",
            **common,
        )
    if name == "deepseek":
        return OpenAICompatProvider(
            name="deepseek",
            api_key=_require(settings.deepseek_api_key, "DEEPSEEK_API_KEY"),
            model=model or settings.deepseek_model,
            base_url=settings.deepseek_base_url,
            temperature=settings.deepseek_temperature,
            **common,
        )
    return OpenAICompatProvider(
        name="qwen",
        api_key=_require(settings.qwen_api_key, "QWEN_API_KEY"),
        model=model or settings.qwen_model,
        base_url=settings.qwen_base_url,
        temperature=settings.qwen_temperature,
        **common,
    )

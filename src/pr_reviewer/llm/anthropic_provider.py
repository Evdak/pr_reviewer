"""Провайдер Claude через официальный Anthropic SDK."""

from __future__ import annotations

import anthropic

from pr_reviewer.llm.base import ChatMessage, LLMError

_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str = "medium",
        fallbacks: bool = True,
        max_output_tokens: int = 16000,
        timeout: float = 180.0,
    ):
        self.model = model
        self._effort = effort
        self._fallbacks = fallbacks
        self._max_tokens = max_output_tokens
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=2)

    async def complete(self, messages: list[ChatMessage]) -> str:
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        convo = [{"role": m.role, "content": m.content} for m in messages if m.role != "system"]
        # temperature не передаём: у актуальных моделей Claude параметры сэмплинга не поддерживаются.
        kwargs: dict = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": system,
            "messages": convo,
            "output_config": {"effort": self._effort},
        }
        if self._fallbacks:
            # Если модель откажется отвечать (stop_reason=refusal), API сам повторит запрос на другой модели.
            kwargs["betas"] = [_FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        try:
            resp = await self._client.beta.messages.create(**kwargs)
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError) as exc:
            raise LLMError(f"anthropic: {exc}", transient=True) from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"anthropic: HTTP {exc.status_code}: {exc.message}") from exc

        if resp.stop_reason == "refusal":
            category = getattr(resp.stop_details, "category", None) if resp.stop_details else None
            raise LLMError(f"anthropic: модель отказалась отвечать (category={category})")
        return "".join(block.text for block in resp.content if block.type == "text")

    async def aclose(self) -> None:
        await self._client.close()

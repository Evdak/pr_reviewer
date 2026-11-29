"""Провайдер для OpenAI-совместимых API: ChatGPT (OpenAI), DeepSeek, Qwen (DashScope), Yandex AI Studio."""

from __future__ import annotations

import openai

from pr_reviewer.llm.base import ChatMessage, LLMError


class OpenAICompatProvider:
    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        model: str,
        base_url: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int = 8000,
        timeout: float = 180.0,
        json_mode: bool = True,
    ):
        self.name = name
        self.model = model
        self._temperature = temperature
        self._max_tokens = max_output_tokens
        self._json_mode = json_mode
        self._client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=2)

    async def complete(self, messages: list[ChatMessage]) -> str:
        kwargs: dict = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
        }
        # У OpenAI параметр max_tokens устарел; DeepSeek и Qwen принимают классический max_tokens.
        if self.name == "openai":
            kwargs["max_completion_tokens"] = self._max_tokens
        else:
            kwargs["max_tokens"] = self._max_tokens
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        if self._json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = await self._client.chat.completions.create(**kwargs)
        except (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError) as exc:
            raise LLMError(f"{self.name}: {exc}", transient=True) from exc
        except openai.APIStatusError as exc:
            raise LLMError(f"{self.name}: HTTP {exc.status_code}: {exc.message}") from exc
        if not resp.choices:
            raise LLMError(f"{self.name}: пустой ответ")
        return resp.choices[0].message.content or ""

    async def aclose(self) -> None:
        await self._client.close()

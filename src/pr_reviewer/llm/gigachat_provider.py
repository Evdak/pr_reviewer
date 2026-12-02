"""Провайдер GigaChat (Сбер) через официальный SDK `gigachat`.

Авторизация: ключ авторизации (Authorization key) из личного кабинета developers.sber.ru,
SDK сам получает и обновляет access token по OAuth. Сертификаты API GigaChat выпущены
НУЦ Минцифры — укажите GIGACHAT_CA_BUNDLE_FILE или (не рекомендуется) отключите проверку SSL.
"""

from __future__ import annotations

from gigachat import GigaChat
from gigachat import exceptions as gexc
from gigachat.models import Chat, Messages, MessagesRole

from pr_reviewer.llm.base import ChatMessage, LLMError

_ROLES = {"system": MessagesRole.SYSTEM, "user": MessagesRole.USER, "assistant": MessagesRole.ASSISTANT}


class GigaChatProvider:
    name = "gigachat"

    def __init__(
        self,
        *,
        credentials: str,
        scope: str,
        model: str,
        base_url: str | None = None,
        verify_ssl: bool = True,
        ca_bundle_file: str | None = None,
        temperature: float | None = 0.1,
        max_output_tokens: int = 8000,
        timeout: float = 180.0,
    ):
        self.model = model
        self._temperature = temperature
        self._max_tokens = max_output_tokens
        self._client = GigaChat(
            credentials=credentials,
            scope=scope,
            model=model,
            base_url=base_url,
            verify_ssl_certs=verify_ssl,
            ca_bundle_file=ca_bundle_file,
            timeout=timeout,
            max_retries=2,
        )

    async def complete(self, messages: list[ChatMessage]) -> str:
        reply = await self._request([Messages(role=_ROLES[m.role], content=m.content) for m in messages])
        return reply.content or ""

    async def agent_turn(self, messages: list[dict], functions: list[dict], enabled: bool) -> dict:
        reply = await self._request(messages, functions=functions, function_call="auto" if enabled else "none")
        return reply.model_dump(exclude_none=True, by_alias=True,
                                include={"role", "content", "function_call", "functions_state_id"})

    async def _request(self, messages, **options) -> Messages:
        payload = Chat(
            messages=messages,
            **options,
            max_tokens=self._max_tokens,
            **({"temperature": self._temperature} if self._temperature is not None else {}),
        )
        try:
            resp = await self._client.achat(payload)
        except (gexc.RateLimitError, gexc.ServerError) as exc:
            raise LLMError(f"gigachat: {exc}", transient=True) from exc
        except gexc.GigaChatException as exc:
            raise LLMError(f"gigachat: {exc}") from exc
        except OSError as exc:  # сетевые ошибки httpx, в т.ч. SSL
            raise LLMError(f"gigachat: {exc}", transient=True) from exc
        if not resp.choices:
            raise LLMError("gigachat: пустой ответ")
        return resp.choices[0].message

    async def aclose(self) -> None:
        await self._client.aclose()

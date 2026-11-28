"""Общий интерфейс LLM-провайдеров."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str


class LLMError(Exception):
    """Ошибка обращения к модели. transient=True — имеет смысл повторить задачу позже."""

    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


class LLMProvider(Protocol):
    name: str
    model: str

    async def complete(self, messages: list[ChatMessage]) -> str:
        """Возвращает текст ответа модели (ожидается JSON-объект)."""
        ...

    async def aclose(self) -> None: ...


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> dict:
    """Достаёт первый JSON-объект из ответа модели (с учётом ```json ... ``` и текста вокруг)."""
    candidates = [m.group(1) for m in _FENCE_RE.finditer(text)] + [text]
    decoder = json.JSONDecoder()
    for candidate in candidates:
        start = candidate.find("{")
        while start != -1:
            try:
                obj, _ = decoder.raw_decode(candidate, start)
            except json.JSONDecodeError:
                start = candidate.find("{", start + 1)
                continue
            if isinstance(obj, dict):
                return obj
            start = candidate.find("{", start + 1)
    raise ValueError("в ответе модели не найден JSON-объект")

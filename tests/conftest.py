from __future__ import annotations

import json

import pytest

from pr_reviewer.config import Settings
from pr_reviewer.llm.base import ChatMessage

SAMPLE_PATCH = """@@ -1,3 +1,4 @@
 import os
-print("a")
+import logging
+print("debug")
 x = 1"""


class FakeProvider:
    name = "fake"
    model = "fake-1"

    def __init__(self, responses: list[str | dict]):
        self._responses = [r if isinstance(r, str) else json.dumps(r) for r in responses]
        self.calls: list[list[ChatMessage]] = []
        self.closed = False

    async def complete(self, messages: list[ChatMessage]) -> str:
        self.calls.append(messages)
        return self._responses.pop(0)

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        github_app_id="1",
        github_webhook_secret="s3cret",
        github_bot_login="reviewer[bot]",
    )

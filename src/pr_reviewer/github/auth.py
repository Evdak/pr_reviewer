"""Авторизация GitHub App: JWT приложения -> короткоживущий installation token."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

import httpx
import jwt

from pr_reviewer.github.client import GitHubError, raise_for_status

_TOKEN_REFRESH_MARGIN = 120  # секунд до истечения, когда токен уже считаем протухшим


class GitHubAppAuth:
    def __init__(self, app_id: str, private_key_pem: str, api_url: str = "https://api.github.com"):
        if not app_id:
            raise ValueError("GITHUB_APP_ID не задан")
        self._app_id = app_id
        self._key = private_key_pem
        self._api_url = api_url.rstrip("/")
        self._tokens: dict[int, tuple[str, float]] = {}
        self._bot_login: str | None = None
        self._lock = asyncio.Lock()

    def app_jwt(self) -> str:
        now = int(time.time())
        # iat в прошлом — на случай рассинхронизации часов; срок жизни JWT не более 10 минут.
        payload = {"iat": now - 60, "exp": now + 540, "iss": self._app_id}
        return jwt.encode(payload, self._key, algorithm="RS256")

    def _app_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.app_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def installation_token(self, installation_id: int, http: httpx.AsyncClient) -> str:
        async with self._lock:
            cached = self._tokens.get(installation_id)
            if cached and cached[1] - _TOKEN_REFRESH_MARGIN > time.time():
                return cached[0]
            resp = await http.post(
                f"{self._api_url}/app/installations/{installation_id}/access_tokens",
                headers=self._app_headers(),
            )
            raise_for_status(resp)
            data = resp.json()
            expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
            self._tokens[installation_id] = (data["token"], expires_at)
            return data["token"]

    async def bot_login(self, http: httpx.AsyncClient) -> str:
        """Логин, от имени которого приложение пишет комментарии: '<slug>[bot]'."""
        if self._bot_login is None:
            resp = await http.get(f"{self._api_url}/app", headers=self._app_headers())
            raise_for_status(resp)
            slug = resp.json().get("slug")
            if not slug:
                raise GitHubError(resp.status_code, "GET /app не вернул slug приложения")
            self._bot_login = f"{slug}[bot]"
        return self._bot_login

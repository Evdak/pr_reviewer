"""Минимальный асинхронный клиент GitHub REST API — только то, что нужно для ревью."""

from __future__ import annotations

from typing import Any

import httpx

MAX_PR_FILES = 3000  # GitHub отдаёт не более 3000 файлов для PR


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status
        self.message = message

    @property
    def transient(self) -> bool:
        return self.status == 429 or self.status >= 500


def raise_for_status(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    try:
        message = resp.json().get("message", resp.text)
    except ValueError:
        message = resp.text
    status = resp.status_code
    # Вторичный rate limit GitHub приходит как 403 — считаем его временной ошибкой.
    if status == 403 and "rate limit" in str(message).lower():
        status = 429
    raise GitHubError(status, str(message)[:500])


class GitHubClient:
    def __init__(self, http: httpx.AsyncClient, token: str, api_url: str = "https://api.github.com"):
        self._http = http
        self._api = api_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if not url.startswith("http"):
            url = f"{self._api}{url}"
        headers = {**self._headers, **kwargs.pop("headers", {})}
        resp = await self._http.request(method, url, headers=headers, **kwargs)
        raise_for_status(resp)
        return resp

    async def _paginate(self, path: str, limit: int) -> list[dict]:
        items: list[dict] = []
        url: str | None = path
        params: dict | None = {"per_page": 100}
        while url and len(items) < limit:
            resp = await self._request("GET", url, params=params)
            items.extend(resp.json())
            url = resp.links.get("next", {}).get("url")
            params = None  # next-ссылка уже содержит параметры
        return items[:limit]

    async def get_pull(self, owner: str, repo: str, number: int) -> dict:
        return (await self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}")).json()

    async def list_pull_files(self, owner: str, repo: str, number: int) -> list[dict]:
        return await self._paginate(f"/repos/{owner}/{repo}/pulls/{number}/files", MAX_PR_FILES)

    async def compare(self, owner: str, repo: str, base: str, head: str) -> dict:
        return (await self._request("GET", f"/repos/{owner}/{repo}/compare/{base}...{head}")).json()

    async def get_file_content(self, owner: str, repo: str, path: str, ref: str) -> str | None:
        try:
            resp = await self._request(
                "GET",
                f"/repos/{owner}/{repo}/contents/{path}",
                params={"ref": ref},
                headers={"Accept": "application/vnd.github.raw+json"},
            )
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        return resp.text

    async def list_reviews(self, owner: str, repo: str, number: int) -> list[dict]:
        return await self._paginate(f"/repos/{owner}/{repo}/pulls/{number}/reviews", 1000)

    async def create_review(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        commit_id: str,
        body: str,
        comments: list[dict],
        event: str = "COMMENT",
    ) -> dict:
        payload: dict[str, Any] = {"commit_id": commit_id, "body": body, "event": event}
        if comments:
            payload["comments"] = comments
        resp = await self._request("POST", f"/repos/{owner}/{repo}/pulls/{number}/reviews", json=payload)
        return resp.json()

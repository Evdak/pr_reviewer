"""Минимальный асинхронный клиент GitHub REST API — только то, что нужно для ревью."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from pr_reviewer.github.mcp import github_snapshot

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

    def snapshot(self, owner: str, repo: str, sha: str, command: str):
        host = urlsplit(self._api)
        return github_snapshot(
            owner, repo, sha, command=command,
            token=self._headers["Authorization"].removeprefix("Bearer "),
            host=f"{host.scheme}://{host.netloc}" if host.hostname != "api.github.com" else None,
        )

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

    async def dismiss_review(self, owner: str, repo: str, number: int, review_id: int, message: str) -> None:
        await self._request(
            "PUT",
            f"/repos/{owner}/{repo}/pulls/{number}/reviews/{review_id}/dismissals",
            json={"message": message, "event": "DISMISS"},
        )

    async def list_pulls_for_commit(self, owner: str, repo: str, sha: str) -> list[dict]:
        return (await self._request("GET", f"/repos/{owner}/{repo}/commits/{sha}/pulls")).json()

    async def add_comment_reaction(self, owner: str, repo: str, comment_id: int, content: str) -> None:
        await self._request(
            "POST", f"/repos/{owner}/{repo}/issues/comments/{comment_id}/reactions", json={"content": content}
        )

    # --- Checks API ---

    async def create_check_run(self, owner: str, repo: str, payload: dict) -> dict:
        return (await self._request("POST", f"/repos/{owner}/{repo}/check-runs", json=payload)).json()

    async def update_check_run(self, owner: str, repo: str, check_run_id: int, payload: dict) -> dict:
        resp = await self._request("PATCH", f"/repos/{owner}/{repo}/check-runs/{check_run_id}", json=payload)
        return resp.json()

    async def list_check_runs(self, owner: str, repo: str, ref: str, name: str) -> list[dict]:
        resp = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/commits/{ref}/check-runs",
            params={"check_name": name, "filter": "all", "per_page": 20},
        )
        return resp.json().get("check_runs", [])

    # --- GraphQL (статус обсуждений есть только там) ---

    @property
    def graphql_url(self) -> str:
        if self._api.endswith("/api/v3"):  # GitHub Enterprise Server
            return self._api[: -len("/v3")] + "/graphql"
        return f"{self._api}/graphql"

    async def graphql(self, query: str, variables: dict) -> dict:
        resp = await self._request("POST", self.graphql_url, json={"query": query, "variables": variables})
        data = resp.json()
        if data.get("errors"):
            raise GitHubError(400, f"GraphQL: {data['errors'][0].get('message')}")
        return data["data"]

"""Сквозные сценарии: вебхук -> очередь и задача ревью -> GitHub API (через respx-моки)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from pr_reviewer.api.app import create_app
from pr_reviewer.api.security import compute_signature
from pr_reviewer.github.client import GitHubClient
from pr_reviewer.jobs import ReviewJob
from pr_reviewer.service import run_review

from .conftest import SAMPLE_PATCH, FakeProvider

API = "https://api.github.com"
HEAD, BASE, PREV = "a" * 40, "b" * 40, "c" * 40


# ---------- вебхук ----------

class FakeQueue:
    def __init__(self):
        self.jobs: dict[str, dict] = {}

    async def enqueue_job(self, function, *args, _job_id=None, **kwargs):
        if _job_id in self.jobs:
            return None
        self.jobs[_job_id] = kwargs
        return object()


def _payload(action="opened", draft=False, author_type="User"):
    return {
        "action": action,
        "installation": {"id": 42},
        "repository": {"name": "r", "owner": {"login": "o"}},
        "pull_request": {
            "number": 1, "state": "open", "draft": draft,
            "user": {"login": "dev", "type": author_type}, "head": {"sha": HEAD},
        },
    }


def _post(client, payload, secret="s3cret", event="pull_request"):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhook",
        content=body,
        headers={"X-GitHub-Event": event, "X-Hub-Signature-256": compute_signature(secret, body)},
    )


def test_webhook(settings):
    queue = FakeQueue()
    with TestClient(create_app(settings, queue=queue)) as client:
        assert _post(client, _payload(), secret="wrong").status_code == 401
        assert _post(client, {"zen": "hi"}, event="ping").json() == {"status": "pong"}

        resp = _post(client, _payload())
        assert resp.status_code == 202 and resp.json()["status"] == "queued"
        assert _post(client, _payload()).json()["status"] == "duplicate"  # повторная доставка

        assert _post(client, _payload(draft=True)).json()["status"] == "ignored"
        assert _post(client, _payload(author_type="Bot")).json()["status"] == "ignored"
        assert _post(client, _payload(action="closed")).json()["status"] == "ignored"

    (job,) = queue.jobs.values()
    assert job == {"installation_id": 42, "owner": "o", "repo": "r", "number": 1, "head_sha": HEAD,
                   "action": "opened", "mode": "auto", "comment_id": None, "nonce": ""}


# ---------- задача ревью ----------

PR = {"number": 1, "state": "open", "draft": False, "title": "Add logging", "body": "desc",
      "head": {"sha": HEAD}, "base": {"sha": BASE}}
PR_FILES = [{"filename": "app.py", "status": "modified", "patch": SAMPLE_PATCH}]
RULES = "rules:\n  - id: no-print\n    description: use logger\n"
LLM_ANSWER = {
    "summary": "Найден отладочный print.",
    "findings": [{"path": "app.py", "line": 3, "severity": "major", "rule_id": "no-print",
                  "message": "Используйте logger", "suggestion": "logger.debug(\"debug\")"}],
}


def graphql_threads(threads: list[dict] | None = None) -> dict:
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": threads or [],
    }}}}}


def mock_checks(router: respx.MockRouter, *, threads: list[dict] | None = None, runs: list[dict] | None = None):
    """Checks API + GraphQL. Возвращает (create, update) маршруты проверки."""
    router.post(f"{API}/graphql", name="graphql").respond(json=graphql_threads(threads))
    router.get(f"{API}/repos/o/r/commits/{HEAD}/check-runs").respond(json={"check_runs": runs or []})
    create = router.post(f"{API}/repos/o/r/check-runs")
    create.respond(201, json={"id": 77})
    update = router.patch(f"{API}/repos/o/r/check-runs/77")
    update.respond(json={"id": 77})
    return create, update


def _mock_github(router: respx.MockRouter, *, reviews=None, compare=None, review_status=200):
    router.get(f"{API}/repos/o/r/pulls/1").respond(json=PR)
    router.get(f"{API}/repos/o/r/contents/.pr-reviewer.yml", params={"ref": BASE}).respond(text=RULES)
    router.get(f"{API}/repos/o/r/pulls/1/reviews").respond(json=reviews or [])
    router.get(f"{API}/repos/o/r/pulls/1/files").respond(json=PR_FILES)
    if compare is not None:
        router.get(f"{API}/repos/o/r/compare/{PREV}...{HEAD}").respond(json=compare)
    mock_checks(router)
    return router.post(f"{API}/repos/o/r/pulls/1/reviews")


async def _run(settings, provider, action="opened"):
    job = ReviewJob(installation_id=42, owner="o", repo="r", number=1, head_sha=HEAD, action=action)
    async with httpx.AsyncClient() as http:
        return await run_review(
            job,
            gh=GitHubClient(http, "token"),
            settings=settings,
            bot_login="reviewer[bot]",
            provider_factory=lambda p, m: provider,
        )


@respx.mock
async def test_full_review_published(settings):
    post = _mock_github(respx.mock)
    post.respond(json={"id": 1})
    provider = FakeProvider([LLM_ANSWER])

    assert await _run(settings, provider) == "reviewed"
    assert provider.closed
    assert "[no-print] use logger" in provider.calls[0][0].content  # правила взяты из base-ветки

    sent = json.loads(post.calls.last.request.content)
    assert sent["commit_id"] == HEAD and sent["event"] == "COMMENT"
    (comment,) = sent["comments"]
    assert comment["path"] == "app.py" and comment["line"] == 3 and comment["side"] == "RIGHT"
    assert "`no-print`" in comment["body"] and "logger.debug" in comment["body"]
    assert f"<!-- pr-reviewer:sha={HEAD} -->" in sent["body"]


@respx.mock
async def test_incremental_review_after_push(settings):
    prev_review = {"user": {"login": "reviewer[bot]"}, "body": f"<!-- pr-reviewer:sha={PREV} -->"}
    compare = {"status": "ahead", "files": PR_FILES}
    post = _mock_github(respx.mock, reviews=[prev_review], compare=compare)
    post.respond(json={"id": 2})

    assert await _run(settings, FakeProvider([LLM_ANSWER]), action="synchronize") == "reviewed"
    sent = json.loads(post.calls.last.request.content)
    assert "Проверены только изменения после `ccccccc`" in sent["body"]


@respx.mock
async def test_already_reviewed_commit_is_skipped(settings):
    prev_review = {"user": {"login": "reviewer[bot]"}, "body": f"<!-- pr-reviewer:sha={HEAD} -->"}
    post = _mock_github(respx.mock, reviews=[prev_review])
    assert await _run(settings, FakeProvider([]), action="reopened") == "skipped:already-reviewed"
    assert not post.called


@respx.mock
async def test_inline_rejected_falls_back_to_body(settings):
    post = _mock_github(respx.mock)
    post.side_effect = [
        httpx.Response(422, json={"message": "Line could not be resolved"}),
        httpx.Response(200, json={"id": 3}),
    ]
    assert await _run(settings, FakeProvider([LLM_ANSWER])) == "reviewed"
    retry = json.loads(post.calls.last.request.content)
    assert "comments" not in retry and "`app.py:3`" in retry["body"]


@respx.mock
async def test_stale_head_is_not_published(settings):
    post = _mock_github(respx.mock)
    respx.mock.get(f"{API}/repos/o/r/pulls/1").mock(side_effect=[
        httpx.Response(200, json=PR),
        httpx.Response(200, json={**PR, "head": {"sha": "d" * 40}}),
    ])
    assert await _run(settings, FakeProvider([LLM_ANSWER])) == "stale"
    assert not post.called


@pytest.mark.parametrize("status", [500, 429])
async def test_transient_github_errors(status):
    from pr_reviewer.github.client import GitHubError

    assert GitHubError(status, "x").transient
    assert not GitHubError(404, "x").transient

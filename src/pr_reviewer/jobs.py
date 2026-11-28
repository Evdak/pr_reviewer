"""Описание задачи ревью и разбор событий pull_request из вебхука."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from pr_reviewer.config import Settings

FULL_REVIEW_ACTIONS = {"opened", "reopened", "ready_for_review"}
INCREMENTAL_ACTIONS = {"synchronize"}
SUPPORTED_ACTIONS = FULL_REVIEW_ACTIONS | INCREMENTAL_ACTIONS


@dataclass(frozen=True)
class ReviewJob:
    installation_id: int
    owner: str
    repo: str
    number: int
    head_sha: str
    action: str

    @property
    def job_id(self) -> str:
        # Один и тот же коммит не ревьюим дважды, даже если GitHub повторно доставил событие.
        return f"review:{self.owner}/{self.repo}#{self.number}@{self.head_sha}"

    def to_kwargs(self) -> dict:
        return asdict(self)


def parse_pull_request_event(payload: dict, settings: Settings) -> tuple[ReviewJob | None, str]:
    """Возвращает (задача, причина). Если задача None — событие пропускается по указанной причине."""
    action = payload.get("action", "")
    if action not in SUPPORTED_ACTIONS:
        return None, f"action '{action}' не обрабатывается"

    pr = payload.get("pull_request") or {}
    if pr.get("state") != "open":
        return None, "PR закрыт"
    if pr.get("draft"):
        return None, "PR в статусе draft"

    author = pr.get("user") or {}
    if settings.github_bot_login and author.get("login") == settings.github_bot_login:
        return None, "PR открыт самим ревьюером"
    if settings.skip_bot_authors and author.get("type") == "Bot":
        return None, "PR открыт ботом"

    installation = payload.get("installation") or {}
    repo = payload.get("repository") or {}
    try:
        job = ReviewJob(
            installation_id=int(installation["id"]),
            owner=repo["owner"]["login"],
            repo=repo["name"],
            number=int(pr["number"]),
            head_sha=pr["head"]["sha"],
            action=action,
        )
    except (KeyError, TypeError, ValueError):
        return None, "в payload нет обязательных полей"
    return job, "ok"

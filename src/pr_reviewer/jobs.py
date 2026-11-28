"""Описание задачи ревью и разбор вебхуков GitHub в задачи."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from pr_reviewer.config import Settings

FULL_REVIEW_ACTIONS = {"opened", "reopened", "ready_for_review"}
INCREMENTAL_ACTIONS = {"synchronize"}
SUPPORTED_ACTIONS = FULL_REVIEW_ACTIONS | INCREMENTAL_ACTIONS

# Кто может запускать ревью вручную (кроме автора PR).
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}

Mode = Literal["auto", "full", "gate"]


@dataclass(frozen=True)
class ReviewJob:
    installation_id: int
    owner: str
    repo: str
    number: int  # 0 — неизвестен (check_run без привязки к PR), воркер найдёт PR по коммиту
    head_sha: str  # "" — взять текущий head PR
    action: str
    # auto — по событию PR (полное или инкрементальное); full — ручной запуск полного ревью;
    # gate — только пересчитать статус проверки, без модели (обсуждение resolved/unresolved).
    mode: Mode = "auto"
    comment_id: int | None = None  # комментарий /review — поставим на него 👀
    nonce: str = ""  # различает ручные запуски одного и того же коммита

    @property
    def job_id(self) -> str:
        base = f"{self.owner}/{self.repo}#{self.number}@{self.head_sha or 'head'}"
        if self.mode == "auto":
            # Один и тот же коммит не ревьюим дважды, даже если GitHub повторно доставил событие.
            return f"review:{base}"
        return f"{self.mode}:{base}:{self.nonce}"

    def to_kwargs(self) -> dict:
        return asdict(self)


def parse_event(event: str, payload: dict, settings: Settings, delivery: str = "") -> tuple[ReviewJob | None, str]:
    """Возвращает (задача, причина). Если задача None — событие пропускается по указанной причине."""
    if event == "pull_request":
        return parse_pull_request_event(payload, settings)
    if event == "issue_comment":
        return _parse_comment(payload, settings)
    if event == "check_run":
        return _parse_check_run(payload, settings, delivery)
    if event == "pull_request_review_thread":
        return _parse_thread(payload, delivery)
    return None, f"событие '{event}' не обрабатывается"


def _base(payload: dict) -> tuple[int, str, str] | None:
    try:
        return (
            int(payload["installation"]["id"]),
            payload["repository"]["owner"]["login"],
            payload["repository"]["name"],
        )
    except (KeyError, TypeError, ValueError):
        return None


def parse_pull_request_event(payload: dict, settings: Settings) -> tuple[ReviewJob | None, str]:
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

    base = _base(payload)
    try:
        assert base is not None
        job = ReviewJob(*base, number=int(pr["number"]), head_sha=pr["head"]["sha"], action=action)
    except (AssertionError, KeyError, TypeError, ValueError):
        return None, "в payload нет обязательных полей"
    return job, "ok"


def _parse_comment(payload: dict, settings: Settings) -> tuple[ReviewJob | None, str]:
    if payload.get("action") != "created":
        return None, "комментарий не новый"
    issue = payload.get("issue") or {}
    if issue.get("pull_request") is None:
        return None, "комментарий не к PR"
    comment = payload.get("comment") or {}
    words = (comment.get("body") or "").strip().split()
    if not words or words[0].lower() != settings.review_command.lower():
        return None, "не команда ревью"
    user = comment.get("user") or {}
    if user.get("type") == "Bot":
        return None, "команда от бота"
    is_author = user.get("login") and user.get("login") == (issue.get("user") or {}).get("login")
    if not is_author and comment.get("author_association") not in TRUSTED_ASSOCIATIONS:
        return None, "нет прав на запуск ревью"
    if issue.get("state") != "open":
        return None, "PR закрыт"
    base = _base(payload)
    if base is None:
        return None, "в payload нет обязательных полей"
    job = ReviewJob(
        *base,
        number=int(issue["number"]),
        head_sha="",
        action="command",
        mode="full",
        comment_id=comment.get("id"),
        nonce=str(comment.get("id")),
    )
    return job, "ok"


def _parse_check_run(payload: dict, settings: Settings, delivery: str) -> tuple[ReviewJob | None, str]:
    action = payload.get("action")
    run = payload.get("check_run") or {}
    if str((run.get("app") or {}).get("id")) != str(settings.github_app_id):
        return None, "чужая проверка"
    if action == "requested_action":
        from pr_reviewer.review.checks import FULL_REVIEW_ACTION

        if (payload.get("requested_action") or {}).get("identifier") != FULL_REVIEW_ACTION:
            return None, "неизвестная кнопка"
    elif action != "rerequested":
        return None, f"check_run '{action}' не обрабатывается"
    base = _base(payload)
    if base is None:
        return None, "в payload нет обязательных полей"
    prs = run.get("pull_requests") or []
    job = ReviewJob(
        *base,
        number=int(prs[0]["number"]) if prs else 0,
        head_sha=run.get("head_sha", ""),
        action=f"check_run.{action}",
        mode="full",
        nonce=delivery or str(run.get("id")),
    )
    return job, "ok"


def _parse_thread(payload: dict, delivery: str) -> tuple[ReviewJob | None, str]:
    if payload.get("action") not in {"resolved", "unresolved"}:
        return None, "обсуждение не изменило статус"
    pr = payload.get("pull_request") or {}
    base = _base(payload)
    if base is None or "number" not in pr:
        return None, "в payload нет обязательных полей"
    job = ReviewJob(
        *base,
        number=int(pr["number"]),
        head_sha=(pr.get("head") or {}).get("sha", ""),
        action=f"thread.{payload['action']}",
        mode="gate",
        nonce=delivery,
    )
    return job, "ok"

"""Решение «можно ли мержить»: открытые блокирующие замечания бота по всему PR.

Блокирующими считаются замечания с важностью не ниже fail_on, которые ещё актуальны:
- inline-обсуждения бота, которые не Resolved и не Outdated (код в этом месте не менялся);
- проблемы уровня файла (закоммиченный .env и т.п.), пока файл остаётся в PR.

Снять блокировку можно, исправив код (обсуждение станет Outdated) или отметив обсуждение
как Resolved, если замечание неверное. Оба действия пересчитывают проверку без вызова модели.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.review.schema import FileIssue, Finding, Severity

log = logging.getLogger(__name__)

_FINDING_MARKER = "<!-- pr-reviewer:finding severity={severity} rule={rule} -->"
_FINDING_RE = re.compile(r"<!-- pr-reviewer:finding severity=(\w+) rule=(\S*) -->")

_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          viewerCanResolve
          path
          line
          comments(first: 1) { nodes { id author { login } body url isMinimized viewerCanMinimize } }
        }
      }
    }
  }
}
"""

_RESOLVE_MUTATION = """
mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } } }
"""

# Закрыть обсуждение (Resolve) приложение может только с правом Contents: write. Без него
# сворачиваем устаревший комментарий бота — для этого хватает права на свои комментарии.
_MINIMIZE_MUTATION = """
mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { minimizedComment { isMinimized } }
}
"""


def finding_marker(f: Finding) -> str:
    return _FINDING_MARKER.format(severity=f.severity.value, rule=f.rule_id or "-")


def parse_fail_on(value: str | None) -> Severity | None:
    """None означает «никогда не блокировать»."""
    if not value or value.strip().lower() == "none":
        return None
    return Severity(value.strip().lower())


@dataclass(frozen=True)
class OpenThread:
    path: str
    line: int | None
    severity: Severity
    rule_id: str | None
    url: str | None = None


@dataclass
class BlockingItem:
    severity: Severity
    where: str
    rule_id: str | None
    url: str | None = None


@dataclass
class GateResult:
    fail_on: Severity | None
    blocking: list[BlockingItem] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.blocking


@dataclass(frozen=True)
class BotThread:
    """Обсуждение в коде, начатое ботом."""

    id: str | None
    path: str
    line: int | None
    resolved: bool
    outdated: bool
    severity: Severity | None  # None — комментарий старой версии бота, без маркера
    rule_id: str | None
    url: str | None
    comment_id: str | None = None
    can_resolve: bool = False
    can_minimize: bool = False
    minimized: bool = False

    @property
    def is_open(self) -> bool:
        return not self.resolved and not self.outdated


@dataclass
class ThreadState:
    threads: list[BotThread] = field(default_factory=list)

    @property
    def open(self) -> list[OpenThread]:
        """Открытые замечания с известной важностью — только они участвуют в блокировке."""
        return [
            OpenThread(t.path, t.line, t.severity, t.rule_id, t.url)
            for t in self.threads
            if t.is_open and t.severity is not None
        ]

    @property
    def stale(self) -> list[BotThread]:
        """Устаревшие (код в этом месте изменился) обсуждения, которые ещё не закрыты и не свёрнуты."""
        return [
            t for t in self.threads
            if t.outdated and not t.resolved and (t.can_resolve or (t.can_minimize and not t.minimized))
        ]


async def fetch_bot_threads(gh: GitHubClient, owner: str, repo: str, number: int, bot_login: str) -> ThreadState:
    logins = {bot_login, bot_login.removesuffix("[bot]")}  # GraphQL отдаёт логин бота без [bot]
    state = ThreadState()
    cursor: str | None = None
    while True:
        data = await gh.graphql(_THREADS_QUERY, {"owner": owner, "repo": repo, "number": number, "cursor": cursor})
        page = data["repository"]["pullRequest"]["reviewThreads"]
        for node in page["nodes"]:
            if not node["comments"]["nodes"]:
                continue
            first = node["comments"]["nodes"][0]
            if ((first.get("author") or {}).get("login")) not in logins:
                continue
            m = _FINDING_RE.search(first.get("body") or "")
            severity = Severity(m.group(1)) if m and m.group(1) in Severity.__members__ else None
            rule = m.group(2) if m and m.group(2) != "-" else None
            state.threads.append(
                BotThread(
                    id=node.get("id"),
                    path=node["path"],
                    line=node.get("line"),
                    resolved=node["isResolved"],
                    outdated=node["isOutdated"],
                    severity=severity,
                    rule_id=rule,
                    url=first.get("url"),
                    comment_id=first.get("id"),
                    can_resolve=bool(node.get("viewerCanResolve")) and bool(node.get("id")),
                    can_minimize=bool(first.get("viewerCanMinimize")) and bool(first.get("id")),
                    minimized=bool(first.get("isMinimized")),
                )
            )
        if not page["pageInfo"]["hasNextPage"]:
            return state
        cursor = page["pageInfo"]["endCursor"]


async def open_bot_threads(gh: GitHubClient, owner: str, repo: str, number: int, bot_login: str) -> list[OpenThread]:
    """Нерешённые и неустаревшие обсуждения бота с важностью из скрытого маркера."""
    return (await fetch_bot_threads(gh, owner, repo, number, bot_login)).open


async def resolve_threads(gh: GitHubClient, threads: list[BotThread]) -> int:
    """Закрывает обсуждения бота, а если прав на это нет — сворачивает их как устаревшие.

    Возвращает, сколько обсуждений удалось убрать.
    """
    done = 0
    for t in threads:
        try:
            if t.can_resolve:
                await gh.graphql(_RESOLVE_MUTATION, {"id": t.id})
            else:
                await gh.graphql(_MINIMIZE_MUTATION, {"id": t.comment_id})
            done += 1
        except GitHubError as exc:
            if exc.transient:
                raise
            log.warning("не удалось закрыть обсуждение %s: %s", t.url, exc)
    return done


def evaluate_gate(
    fail_on: Severity | None,
    *,
    threads: list[OpenThread],
    file_issues: list[FileIssue],
    new_findings: list[Finding] = (),
) -> GateResult:
    """new_findings — inline-замечания текущего запуска, которые ещё не стали обсуждениями."""
    result = GateResult(fail_on)
    if fail_on is None:
        return result
    threshold = fail_on.rank
    for t in threads:
        if t.severity.rank >= threshold:
            where = f"{t.path}:{t.line}" if t.line else t.path
            result.blocking.append(BlockingItem(t.severity, where, t.rule_id, t.url))
    for f in new_findings:
        if f.severity.rank >= threshold:
            result.blocking.append(BlockingItem(f.severity, f"{f.path}:{f.line}", f.rule_id))
    for i in file_issues:
        if i.severity.rank >= threshold:
            result.blocking.append(BlockingItem(i.severity, i.path, i.rule_id))
    result.blocking.sort(key=lambda b: -b.severity.rank)
    return result

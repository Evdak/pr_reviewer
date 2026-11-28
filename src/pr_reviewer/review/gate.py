"""Решение «можно ли мержить»: открытые блокирующие замечания бота по всему PR.

Блокирующими считаются замечания с важностью не ниже fail_on, которые ещё актуальны:
- inline-обсуждения бота, которые не Resolved и не Outdated (код в этом месте не менялся);
- проблемы уровня файла (закоммиченный .env и т.п.), пока файл остаётся в PR.

Снять блокировку можно, исправив код (обсуждение станет Outdated) или отметив обсуждение
как Resolved, если замечание неверное. Оба действия пересчитывают проверку без вызова модели.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pr_reviewer.github.client import GitHubClient
from pr_reviewer.review.schema import FileIssue, Finding, Severity

_FINDING_MARKER = "<!-- pr-reviewer:finding severity={severity} rule={rule} -->"
_FINDING_RE = re.compile(r"<!-- pr-reviewer:finding severity=(\w+) rule=(\S*) -->")

_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          isOutdated
          path
          line
          comments(first: 1) { nodes { author { login } body url } }
        }
      }
    }
  }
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


async def open_bot_threads(gh: GitHubClient, owner: str, repo: str, number: int, bot_login: str) -> list[OpenThread]:
    """Нерешённые и неустаревшие обсуждения, начатые ботом, с важностью из скрытого маркера."""
    logins = {bot_login, bot_login.removesuffix("[bot]")}  # GraphQL отдаёт логин бота без [bot]
    threads: list[OpenThread] = []
    cursor: str | None = None
    while True:
        data = await gh.graphql(_THREADS_QUERY, {"owner": owner, "repo": repo, "number": number, "cursor": cursor})
        page = data["repository"]["pullRequest"]["reviewThreads"]
        for node in page["nodes"]:
            if node["isResolved"] or node["isOutdated"] or not node["comments"]["nodes"]:
                continue
            first = node["comments"]["nodes"][0]
            if ((first.get("author") or {}).get("login")) not in logins:
                continue
            m = _FINDING_RE.search(first.get("body") or "")
            if not m or m.group(1) not in Severity.__members__:
                continue  # комментарии без маркера (старые версии бота) не блокируют
            rule = None if m.group(2) == "-" else m.group(2)
            threads.append(OpenThread(node["path"], node.get("line"), Severity(m.group(1)), rule, first.get("url")))
        if not page["pageInfo"]["hasNextPage"]:
            return threads
        cursor = page["pageInfo"]["endCursor"]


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

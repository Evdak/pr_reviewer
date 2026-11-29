"""Check Run в PR: видно, что ревью идёт, чем закончилось и можно ли мержить."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.review.gate import GateResult
from pr_reviewer.review.schema import Severity

log = logging.getLogger(__name__)

FULL_REVIEW_ACTION = "full_review"
_ICONS = {Severity.critical: "🔴", Severity.major: "🟠", Severity.minor: "🟡", Severity.info: "🔵"}
_MAX_ITEMS = 30

_TEXT = {
    "ru": {
        "running": "Идёт ревью…",
        "running_summary": "Модель проверяет изменения. Результат появится здесь и в ревью PR.",
        "incomplete": "Ревью неполное: модель не проверила часть файлов",
        "passed": "Блокирующих замечаний нет",
        "failed": "Блокирующих замечаний: {n}",
        "threshold": "Merge блокируется замечаниями с важностью `{sev}` и выше.",
        "no_gate": "Блокировка merge отключена (`fail_on: none`).",
        "how_to_unblock": "Чтобы снять блокировку, исправьте код (обсуждение станет *Outdated*) или, если "
        "замечание неверное, отметьте обсуждение как *Resolved* — проверка пересчитается автоматически.",
        "more": "…и ещё {n}",
        "review_link": "[Открыть ревью]({url})",
        "manual": "Полное ревью заново: кнопка ниже, *Re-run* или комментарий `{cmd}` в PR.",
        "error": "Ревью не выполнено",
        "error_summary": "Ошибка: `{err}`.\n\nПовторить: *Re-run* или комментарий `{cmd}`.",
        "stale": "Устарело: в PR есть более новый коммит",
        "action_label": "Полное ревью",
        "action_desc": "Проверить весь PR заново",
    },
    "en": {
        "running": "Review in progress…",
        "running_summary": "The model is reviewing the changes. Results will appear here and in the PR review.",
        "incomplete": "Review incomplete: the model could not review all files",
        "passed": "No blocking findings",
        "failed": "Blocking findings: {n}",
        "threshold": "Merging is blocked by findings with severity `{sev}` or higher.",
        "no_gate": "Merge blocking is disabled (`fail_on: none`).",
        "how_to_unblock": "To unblock, fix the code (the thread becomes *Outdated*) or, if a finding is wrong, "
        "mark the thread as *Resolved* — the check is re-evaluated automatically.",
        "more": "…and {n} more",
        "review_link": "[Open review]({url})",
        "manual": "Full re-review: the button below, *Re-run*, or a `{cmd}` comment in the PR.",
        "error": "Review failed",
        "error_summary": "Error: `{err}`.\n\nRetry: *Re-run* or a `{cmd}` comment.",
        "stale": "Outdated: the PR has a newer commit",
        "action_label": "Full review",
        "action_desc": "Review the whole PR again",
    },
}


def _t(language: str) -> dict:
    return _TEXT.get(language.lower(), _TEXT["en"])


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class CheckReporter:
    """Обёртка над Checks API. Если у приложения нет права Checks: write — молча отключается,
    чтобы ревью продолжало работать до того, как владелец примет новые права."""

    def __init__(
        self, gh: GitHubClient, *, owner: str, repo: str, head_sha: str, name: str, language: str, command: str
    ):
        self._gh = gh
        self._owner, self._repo, self._sha = owner, repo, head_sha
        self._name = name
        self._t = _t(language)
        self._command = command
        self.check_run_id: int | None = None
        self.enabled = True

    async def _safe(self, coro):
        if not self.enabled:
            coro.close()
            return None
        try:
            return await coro
        except GitHubError as exc:
            if exc.status in (403, 404):
                log.warning("Checks API недоступен (нужно право Checks: Read & write): %s", exc)
                self.enabled = False
                return None
            raise

    async def find_latest(self) -> dict | None:
        """Последняя проверка с нашим именем для этого коммита (GitHub отдаёт новые первыми)."""
        runs = await self._safe(self._gh.list_check_runs(self._owner, self._repo, self._sha, self._name))
        return runs[0] if runs else None

    def attach(self, run: dict) -> None:
        self.check_run_id = run["id"]

    async def start(self, *, reuse: bool = False) -> None:
        if reuse:
            # Повтор задачи после временной ошибки — продолжаем ту же проверку, а не плодим новые.
            run = await self.find_latest()
            if run and run.get("status") != "completed":
                self.attach(run)
                return
        data = await self._safe(
            self._gh.create_check_run(
                self._owner,
                self._repo,
                {
                    "name": self._name,
                    "head_sha": self._sha,
                    "status": "in_progress",
                    "started_at": _now(),
                    "output": {"title": self._t["running"], "summary": self._t["running_summary"]},
                },
            )
        )
        if data:
            self.check_run_id = data["id"]

    async def _complete(self, conclusion: str, title: str, summary: str, text: str | None = None) -> None:
        output = {"title": title[:255], "summary": summary[:60_000]}
        if text:
            output["text"] = text[:60_000]
        payload = {
            "status": "completed",
            "conclusion": conclusion,
            "completed_at": _now(),
            "output": output,
            "actions": [
                {
                    "label": self._t["action_label"],
                    "description": self._t["action_desc"],
                    "identifier": FULL_REVIEW_ACTION,
                }
            ],
        }
        if self.check_run_id is not None:
            await self._safe(self._gh.update_check_run(self._owner, self._repo, self.check_run_id, payload))
        else:
            data = await self._safe(
                self._gh.create_check_run(
                    self._owner, self._repo, {"name": self._name, "head_sha": self._sha, **payload}
                )
            )
            if data:
                self.check_run_id = data["id"]

    async def finish_gate(self, gate: GateResult, *, review_url: str | None = None, details: str | None = None):
        t = self._t
        parts: list[str] = []
        if gate.fail_on is None:
            parts.append(t["no_gate"])
        else:
            parts.append(t["threshold"].format(sev=gate.fail_on.value))
        if gate.blocking:
            items = []
            for b in gate.blocking[:_MAX_ITEMS]:
                rule = f" `{b.rule_id}`" if b.rule_id else ""
                where = f"[`{b.where}`]({b.url})" if b.url else f"`{b.where}`"
                items.append(f"- {_ICONS[b.severity]} {where}{rule}")
            if len(gate.blocking) > _MAX_ITEMS:
                items.append(t["more"].format(n=len(gate.blocking) - _MAX_ITEMS))
            parts.append("\n".join(items))
            parts.append(t["how_to_unblock"])
        if review_url:
            parts.append(t["review_link"].format(url=review_url))
        parts.append(t["manual"].format(cmd=self._command))
        title = t["failed"].format(n=len(gate.blocking)) if gate.blocking else t["passed"]
        await self._complete("failure" if gate.blocking else "success", title, "\n\n".join(parts), details)

    async def finish_incomplete(self, review_url: str | None) -> None:
        parts = [self._t["manual"].format(cmd=self._command)]
        if review_url:
            parts.append(self._t["review_link"].format(url=review_url))
        await self._complete("action_required", self._t["incomplete"], "\n\n".join(parts))

    async def finish_error(self, error: str) -> None:
        summary = self._t["error_summary"].format(err=error[:500], cmd=self._command)
        await self._complete("neutral", self._t["error"], summary)

    async def finish_stale(self) -> None:
        await self._complete("skipped", self._t["stale"], self._t["stale"])

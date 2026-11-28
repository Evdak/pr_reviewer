"""Оформление и публикация ревью в GitHub."""

from __future__ import annotations

import logging
import re
from collections import Counter

from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.review.schema import Finding, ReviewResult, Severity

log = logging.getLogger(__name__)

_MARKER = "<!-- pr-reviewer:sha={sha} -->"
_MARKER_RE = re.compile(r"<!-- pr-reviewer:sha=([0-9a-f]{7,40}) -->")
_ICONS = {Severity.critical: "🔴", Severity.major: "🟠", Severity.minor: "🟡", Severity.info: "🔵"}

_TEXT = {
    "ru": {
        "title": "## 🤖 AI-ревью",
        "incremental": "Проверены только изменения после `{base}`.",
        "no_findings": "Замечаний не найдено.",
        "counts": "**Замечания:**",
        "inline": "в коде",
        "outside": "### Замечания вне строк diff",
        "hidden": "Ещё {n} замечаний скрыто лимитом `max_comments`.",
        "skipped": "### Не проверено",
        "failed": "модель не вернула корректный ответ",
        "suggestion": "Предлагаемый вариант:",
        "config_error": "⚠️ {msg}",
        "footer": "Модель: `{model}` · коммит `{sha}`",
        "sev": {"critical": "критично", "major": "важно", "minor": "замечание", "info": "совет"},
    },
    "en": {
        "title": "## 🤖 AI review",
        "incremental": "Only changes after `{base}` were reviewed.",
        "no_findings": "No issues found.",
        "counts": "**Findings:**",
        "inline": "inline",
        "outside": "### Findings outside the diff",
        "hidden": "{n} more findings hidden by the `max_comments` limit.",
        "skipped": "### Not reviewed",
        "failed": "the model did not return a valid answer",
        "suggestion": "Suggested change:",
        "config_error": "⚠️ {msg}",
        "footer": "Model: `{model}` · commit `{sha}`",
        "sev": {"critical": "critical", "major": "major", "minor": "minor", "info": "info"},
    },
}


def _t(language: str) -> dict:
    return _TEXT.get(language.lower(), _TEXT["en"])


def _fence(code: str) -> str:
    # Длина ограды больше самой длинной серии обратных кавычек внутри кода.
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{code.rstrip()}\n{fence}"


def render_comment(f: Finding, language: str) -> str:
    t = _t(language)
    head = f"{_ICONS[f.severity]} **{t['sev'][f.severity.value]}**"
    if f.rule_id:
        head += f" · `{f.rule_id}`"
    body = f"{head}\n\n{f.message.strip()}"
    if f.suggestion and f.suggestion.strip():
        body += f"\n\n{t['suggestion']}\n{_fence(f.suggestion)}"
    return body


def render_summary(
    result: ReviewResult,
    *,
    language: str,
    head_sha: str,
    model_label: str,
    incremental_base: str | None = None,
    config_error: str | None = None,
) -> str:
    t = _t(language)
    parts = [t["title"]]
    if config_error:
        parts.append(t["config_error"].format(msg=config_error))
    if incremental_base:
        parts.append(t["incremental"].format(base=incremental_base[:7]))
    if result.summaries:
        parts.append("\n\n".join(result.summaries))

    findings = result.all_findings
    if findings:
        counts = Counter(f.severity for f in findings)
        line = " · ".join(f"{_ICONS[s]} {counts.get(s, 0)}" for s in _ICONS)
        parts.append(f"{t['counts']} {line} ({t['inline']}: {len(result.inline)})")
    elif not result.failed_files:
        parts.append(t["no_findings"])

    if result.general:
        items = []
        for f in result.general:
            rule = f" `{f.rule_id}`" if f.rule_id else ""
            items.append(f"- {_ICONS[f.severity]} `{f.path}:{f.line}`{rule} — {f.message.strip()}")
        parts.append(t["outside"] + "\n" + "\n".join(items))
    if result.hidden_count:
        parts.append(t["hidden"].format(n=result.hidden_count))

    skipped = [f"- `{p}` — {reason}" for p, reason in result.skipped_files]
    skipped += [f"- `{p}` — {t['failed']}" for p in result.failed_files]
    if skipped:
        parts.append(f"<details><summary>{t['skipped'].lstrip('# ')} ({len(skipped)})</summary>\n\n"
                     + "\n".join(skipped) + "\n</details>")

    parts.append(f"<sub>{t['footer'].format(model=model_label, sha=head_sha[:7])}</sub>")
    parts.append(_MARKER.format(sha=head_sha))
    return "\n\n".join(parts)


def find_last_reviewed_sha(reviews: list[dict], bot_login: str) -> str | None:
    """SHA коммита, на котором бот оставил последнее ревью (из скрытого маркера)."""
    for review in reversed(reviews):
        if (review.get("user") or {}).get("login") != bot_login:
            continue
        m = _MARKER_RE.search(review.get("body") or "")
        if m:
            return m.group(1)
    return None


async def publish_review(
    gh: GitHubClient,
    *,
    owner: str,
    repo: str,
    number: int,
    head_sha: str,
    result: ReviewResult,
    summary: str,
    language: str,
) -> dict:
    comments = [
        {"path": f.path, "line": f.line, "side": "RIGHT", "body": render_comment(f, language)}
        for f in result.inline
    ]
    try:
        return await gh.create_review(
            owner, repo, number, commit_id=head_sha, body=summary, comments=comments
        )
    except GitHubError as exc:
        if exc.status != 422 or not comments:
            raise
        # GitHub отклонил какой-то inline-комментарий (строка вне diff и т.п.) —
        # не теряем замечания, а публикуем их списком в теле ревью.
        log.warning("inline-комментарии отклонены (%s), публикую одним сообщением", exc.message)
        fallback = summary + "\n\n" + "\n\n---\n\n".join(
            f"`{f.path}:{f.line}`\n\n{render_comment(f, language)}" for f in result.inline
        )
        return await gh.create_review(owner, repo, number, commit_id=head_sha, body=fallback, comments=[])

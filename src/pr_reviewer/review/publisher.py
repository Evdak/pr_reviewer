"""Оформление и публикация ревью в GitHub."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict

from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.review.gate import finding_marker
from pr_reviewer.review.schema import FileIssue, Finding, ReviewResult, Severity

log = logging.getLogger(__name__)

_MARKER = "<!-- pr-reviewer:sha={sha}{status} -->"
_MARKER_RE = re.compile(r"<!-- pr-reviewer:sha=([0-9a-f]{7,40})( incomplete)? -->")
_ICONS = {Severity.critical: "🔴", Severity.major: "🟠", Severity.minor: "🟡", Severity.info: "🔵"}
_MAX_FILES_PER_ISSUE = 10

_TEXT = {
    "ru": {
        "title": "## 🤖 AI-ревью",
        "incremental": "Проверены только изменения после `{base}`.",
        "no_findings": "Замечаний не найдено.",
        "only_open": "Новых замечаний нет. Ещё открыты замечания из прошлых ревью: {n} — см. обсуждения в коде.",
        "counts": "**Замечания:**",
        "comments": "комментариев в коде",
        "rules": "**Сработавшие правила:**",
        "other": "без правила",
        "file_issues": "### ⚠️ Проблемы с файлами",
        "and_more": "и ещё {n}",
        "outside": "### Замечания вне строк diff",
        "hidden": "Ещё {n} замечаний скрыто лимитом `max_comments`.",
        "skipped": "Не проверено",
        "failed": "модель не вернула корректный ответ",
        "also": "Также в строках: {lines}.",
        "blocking": "⛔ **блокирует merge**",
        "blocking_hint": "Блокировка снимется, когда код здесь изменится или обсуждение отметят Resolved "
        "(если замечание неверное).",
        "suggestion": "Предлагаемый вариант:",
        "config_error": "⚠️ {msg}",
        "footer": "Модель: `{model}` · коммит `{sha}`",
        "ignored": " · исключено правилами ignore: {n}",
        "sev": {"critical": "критично", "major": "важно", "minor": "замечание", "info": "совет"},
    },
    "en": {
        "title": "## 🤖 AI review",
        "incremental": "Only changes after `{base}` were reviewed.",
        "no_findings": "No issues found.",
        "only_open": "No new findings. {n} findings from previous reviews are still open — see the code threads.",
        "counts": "**Findings:**",
        "comments": "inline comments",
        "rules": "**Rules triggered:**",
        "other": "no rule",
        "file_issues": "### ⚠️ File issues",
        "and_more": "and {n} more",
        "outside": "### Findings outside the diff",
        "hidden": "{n} more findings hidden by the `max_comments` limit.",
        "skipped": "Not reviewed",
        "failed": "the model did not return a valid answer",
        "also": "Also on lines: {lines}.",
        "blocking": "⛔ **blocks merge**",
        "blocking_hint": "Unblocks once the code here changes or the thread is marked Resolved "
        "(if the finding is wrong).",
        "suggestion": "Suggested change:",
        "config_error": "⚠️ {msg}",
        "footer": "Model: `{model}` · commit `{sha}`",
        "ignored": " · ignored by rules: {n}",
        "sev": {"critical": "critical", "major": "major", "minor": "minor", "info": "info"},
    },
}


def _t(language: str) -> dict:
    return _TEXT.get(language.lower(), _TEXT["en"])


def _fence(code: str, info: str = "") -> str:
    # Длина ограды больше самой длинной серии обратных кавычек внутри кода.
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{info}\n{code.rstrip()}\n{fence}"


def is_blocking(f: Finding, fail_on: Severity | None) -> bool:
    return fail_on is not None and f.severity.rank >= fail_on.rank


def render_comment(f: Finding, language: str, *, blocking: bool = False) -> str:
    t = _t(language)
    head = f"{_ICONS[f.severity]} **{t['sev'][f.severity.value]}**"
    if f.rule_id:
        head += f" · `{f.rule_id}`"
    if blocking:
        head += f" · {t['blocking']}"
    body = f"{head}\n\n{f.message.strip()}"
    if f.also_lines:
        body += "\n\n" + t["also"].format(lines=", ".join(map(str, f.also_lines)))
    if f.suggestion:
        if f.apply_suggestion:
            # Блок suggestion GitHub показывает с кнопкой «Commit suggestion».
            body += "\n\n" + _fence(f.suggestion, "suggestion")
        else:
            body += f"\n\n{t['suggestion']}\n{_fence(f.suggestion)}"
    if blocking:
        body += f"\n\n<sub>{t['blocking_hint']}</sub>"
    return body


def review_comment_payload(f: Finding, language: str, fail_on: Severity | None = None) -> dict:
    # Скрытая метка нужна, чтобы потом по открытым обсуждениям понять, блокируют ли они merge.
    body = f"{render_comment(f, language, blocking=is_blocking(f, fail_on))}\n\n{finding_marker(f)}"
    payload = {"path": f.path, "side": "RIGHT", "body": body}
    if f.end_line and f.end_line > f.line:
        payload.update(start_line=f.line, start_side="RIGHT", line=f.end_line)
    else:
        payload["line"] = f.line
    return payload


def _render_file_issues(issues: list[FileIssue], t: dict) -> str:
    by_rule: dict[str, list[FileIssue]] = defaultdict(list)
    for issue in issues:
        by_rule[issue.rule_id].append(issue)
    lines = [t["file_issues"]]
    for rule_id, group in sorted(by_rule.items(), key=lambda kv: -kv[1][0].severity.rank):
        first = group[0]
        paths = ", ".join(f"`{i.path}`" for i in group[:_MAX_FILES_PER_ISSUE])
        if len(group) > _MAX_FILES_PER_ISSUE:
            paths += ", " + t["and_more"].format(n=len(group) - _MAX_FILES_PER_ISSUE)
        lines.append(f"- {_ICONS[first.severity]} `{rule_id}` — {paths}\n  {first.message}")
    return "\n".join(lines)


def render_summary(
    result: ReviewResult,
    *,
    language: str,
    head_sha: str,
    model_label: str,
    incremental_base: str | None = None,
    config_error: str | None = None,
    notice: str | None = None,
) -> str:
    t = _t(language)
    parts = [t["title"]]
    if notice:
        parts.append(notice)
    if config_error:
        parts.append(t["config_error"].format(msg=config_error))
    if incremental_base:
        parts.append(t["incremental"].format(base=incremental_base[:7]))
    if result.file_issues:
        parts.append(_render_file_issues(result.file_issues, t))

    findings = result.all_findings
    if findings:
        # Оценку модели показываем, только если есть замечания: иначе текст вроде «найдены проблемы»
        # противоречил бы пустому списку (замечания могли отсечься порогом min_severity).
        if result.summaries:
            parts.append("\n\n".join(result.summaries))
        counts: Counter[Severity] = Counter()
        rules: Counter[str] = Counter()
        for f in findings:
            counts[f.severity] += f.occurrences
            rules[f.rule_id or ""] += f.occurrences
        sev_line = " · ".join(f"{_ICONS[s]} {counts.get(s, 0)}" for s in _ICONS)
        parts.append(f"{t['counts']} {sev_line} ({t['comments']}: {len(result.inline)})")
        rule_items = [f"`{r}` ×{n}" for r, n in rules.most_common() if r]
        if rule_items:
            other = rules.get("", 0)
            tail = f" · {t['other']} ×{other}" if other else ""
            parts.append(f"{t['rules']} " + " · ".join(rule_items) + tail)
    elif result.already_open:
        parts.append(t["only_open"].format(n=result.already_open))
    elif not result.failed_files and not result.file_issues:
        parts.append(t["no_findings"])

    if result.general:
        items = []
        for f in result.general:
            rule = f" `{f.rule_id}`" if f.rule_id else ""
            where = ", ".join(map(str, [f.line, *f.also_lines]))
            items.append(f"- {_ICONS[f.severity]} `{f.path}:{where}`{rule} — {f.message.strip()}")
        parts.append(t["outside"] + "\n" + "\n".join(items))
    if result.hidden_count:
        parts.append(t["hidden"].format(n=result.hidden_count))

    skipped = [f"- `{p}` — {reason}" for p, reason in result.skipped_files]
    skipped += [f"- `{p}` — {t['failed']}" for p in result.failed_files]
    if skipped:
        parts.append(f"<details><summary>{t['skipped']} ({len(skipped)})</summary>\n\n"
                     + "\n".join(skipped) + "\n</details>")

    footer = t["footer"].format(model=model_label, sha=head_sha[:7])
    if result.ignored_count:
        footer += t["ignored"].format(n=result.ignored_count)
    parts.append(f"<sub>{footer}</sub>")
    parts.append(_MARKER.format(sha=head_sha, status=" incomplete" if result.failed_files else ""))
    return "\n\n".join(parts)


def last_review_status(reviews: list[dict], bot_login: str) -> tuple[str | None, bool]:
    """Коммит последнего ревью бота и признак неполного ответа модели."""
    for review in reversed(reviews):
        if (review.get("user") or {}).get("login") != bot_login:
            continue
        m = _MARKER_RE.search(review.get("body") or "")
        if m:
            return m.group(1), bool(m.group(2))
    return None, False


def find_last_reviewed_sha(reviews: list[dict], bot_login: str) -> str | None:
    sha, incomplete = last_review_status(reviews, bot_login)
    return None if incomplete else sha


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
    event: str = "COMMENT",
    fail_on: Severity | None = None,
) -> dict:
    comments = [review_comment_payload(f, language, fail_on) for f in result.inline]
    try:
        return await gh.create_review(
            owner, repo, number, commit_id=head_sha, body=summary, comments=comments, event=event
        )
    except GitHubError as exc:
        if exc.status != 422 or not comments:
            raise
        # GitHub отклонил какой-то inline-комментарий (строка вне diff и т.п.) —
        # не теряем замечания, а публикуем их списком в теле ревью.
        log.warning("inline-комментарии отклонены (%s), публикую одним сообщением", exc.message)
        # Кнопка «Commit suggestion» работает только в inline-комментарии, здесь — обычный блок кода.
        plain = [f.model_copy(update={"apply_suggestion": False}) for f in result.inline]
        fallback = summary + "\n\n" + "\n\n---\n\n".join(
            f"`{f.path}:{f.line}`\n\n{render_comment(f, language, blocking=is_blocking(f, fail_on))}"
            for f in plain
        )
        return await gh.create_review(
            owner, repo, number, commit_id=head_sha, body=fallback, comments=[], event=event
        )

"""Оркестрация ревью: части diff -> модель -> валидация -> привязка к строкам -> отбор."""

from __future__ import annotations

import asyncio
import logging
import re

from pydantic import ValidationError

from pr_reviewer.llm.base import ChatMessage, LLMProvider, extract_json
from pr_reviewer.review.diff import FileDiff, PreparedDiff, chunk_files
from pr_reviewer.review.prompts import build_messages
from pr_reviewer.review.repo_config import RepoConfig
from pr_reviewer.review.schema import FileIssue, Finding, LLMReview, ReviewResult

log = logging.getLogger(__name__)

_MAX_GENERAL = 15  # сколько замечаний вне diff показывать в summary


class ReviewEngine:
    def __init__(
        self,
        provider: LLMProvider,
        *,
        context=None,
        chunk_chars: int = 40_000,
        max_chunks: int = 8,
        concurrency: int = 2,
    ):
        self.agent = None
        if context is not None:
            from pr_reviewer.review.agent import ReviewAgent

            self.agent = ReviewAgent(provider, context)
        self._provider = provider
        self._chunk_chars = chunk_chars
        self._max_chunks = max_chunks
        self._sem = asyncio.Semaphore(max(1, concurrency))

    async def review(
        self,
        *,
        title: str,
        description: str | None,
        prepared: PreparedDiff,
        config: RepoConfig,
        language: str,
        incremental: bool,
        max_comments: int,
        static_findings: list[Finding] | None = None,
        file_issues: list[FileIssue] | None = None,
    ) -> ReviewResult:
        """static_findings — замечания детерминированных проверок, уже привязанные к строкам diff."""
        result = ReviewResult(
            skipped_files=list(prepared.skipped),
            ignored_count=prepared.ignored_count,
            file_issues=list(file_issues or []),
        )
        chunks = chunk_files(prepared.files, self._chunk_chars)
        for extra in chunks[self._max_chunks:]:
            result.skipped_files.extend((f.path, "превышен общий лимит объёма ревью") for f in extra)
        chunks = chunks[: self._max_chunks]

        async def run(chunk: list[FileDiff]) -> tuple[list[FileDiff], LLMReview | None]:
            messages = build_messages(
                title=title,
                description=description,
                files=chunk,
                config=config,
                language=language,
                incremental=incremental,
            )
            async with self._sem:
                return chunk, await (self.agent.review(messages, chunk) if self.agent else self._ask(messages))

        inline: list[Finding] = []
        general: list[Finding] = []
        tasks = [asyncio.create_task(run(chunk)) for chunk in chunks]
        try:
            reviews = await asyncio.gather(*tasks)
        finally:
            # Close all chunk runs before the caller releases the shared MCP session and provider.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        for chunk, review in reviews:
            if review is None:
                result.failed_files.extend(f.path for f in chunk)
                continue
            if review.summary.strip():
                result.summaries.append(review.summary.strip())
            by_path = {f.path: f for f in chunk}
            for finding in review.findings:
                file = _resolve_file(finding.path, by_path)
                if file is None:
                    log.info("модель сослалась на файл вне diff: %s", finding.path)
                    continue
                finding = _prepare_suggestion(finding.model_copy(update={"path": file.path}), file)
                (inline if finding.line in file.commentable_lines else general).append(finding)

        min_rank = config.min_severity.rank
        # Статические проверки (секреты) не фильтруются порогом: они всегда critical.
        inline = [f for f in inline if f.severity.rank >= min_rank] + list(static_findings or [])
        general = [f for f in general if f.severity.rank >= min_rank]
        inline = _group_by_rule(_dedupe_sorted(inline))
        general = _group_by_rule(_dedupe_sorted(general))

        result.inline = inline[:max_comments]
        result.general = general[:_MAX_GENERAL]
        result.hidden_count = sum(f.occurrences for f in inline[max_comments:]) + sum(
            f.occurrences for f in general[_MAX_GENERAL:]
        )
        return result

    async def _ask(self, messages: list[ChatMessage]) -> LLMReview | None:
        """Запрос к модели с одной попыткой исправить невалидный JSON.

        Ошибки транспорта (LLMError) не перехватываются: их обрабатывает воркер (повтор задачи).
        """
        convo = list(messages)
        for attempt in range(2):
            raw = await self._provider.complete(convo)
            try:
                return LLMReview.model_validate(extract_json(raw))
            except (ValueError, ValidationError) as exc:
                log.warning("невалидный ответ модели (попытка %d): %s", attempt + 1, exc)
                convo = [
                    *messages,
                    ChatMessage("assistant", raw[:4000]),
                    ChatMessage(
                        "user",
                        f"Your previous answer could not be parsed: {str(exc)[:500]}. "
                        "Reply again with only one valid JSON object in the required format.",
                    ),
                ]
        return None


def _resolve_file(path: str, by_path: dict[str, FileDiff]) -> FileDiff | None:
    if path in by_path:
        return by_path[path]
    # Модель иногда сокращает путь до имени файла — принимаем, если совпадение однозначное.
    matches = [f for p, f in by_path.items() if p.endswith("/" + path)]
    return matches[0] if len(matches) == 1 else None


def _dedupe_sorted(findings: list[Finding]) -> list[Finding]:
    seen: set[tuple] = set()
    out: list[Finding] = []
    for f in sorted(findings, key=lambda f: (-f.severity.rank, f.path, f.line)):
        key = (f.path, f.line, f.rule_id or f.message.strip().lower()[:80])
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def _group_by_rule(findings: list[Finding]) -> list[Finding]:
    """Нарушения одного правила в одном файле сводятся в один комментарий «также в строках …».

    Основным становится самое серьёзное (а при равенстве — самое раннее) вхождение:
    список уже отсортирован по важности и номеру строки.
    """
    groups: dict[tuple[str, str], Finding] = {}
    out: list[Finding] = []
    for f in findings:
        if not f.rule_id:
            out.append(f)
            continue
        key = (f.path, f.rule_id)
        if key in groups:
            groups[key].also_lines.append(f.line)
            continue
        primary = f.model_copy(update={"also_lines": []})
        groups[key] = primary
        out.append(primary)
    for f in out:
        f.also_lines.sort()
    return out


# ---------- suggestion ----------

_FENCE_RE = re.compile(r"^\s*```[\w+-]*\s*\n(.*?)\n?\s*```\s*$", re.DOTALL)
_CODE_CHARS = set("()[]{}=<>;\"'`_")
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_ELLIPSIS_RE = re.compile(r"^\s*(?:#|//)?\s*(?:\.\.\.|…)\s*$", re.MULTILINE)


def looks_like_code(text: str) -> bool:
    """Отличает код от текстового совета вроде «Удалить старую версию функции»."""
    s = text.strip()
    if any(c in _CODE_CHARS for c in s):
        return True
    return not (_CYRILLIC_RE.search(s) or s.endswith("."))


def _reindent(code: str, original_line: str) -> str:
    """Если модель потеряла отступ, берём его из исходной строки — иначе suggestion сломает код."""
    indent = original_line[: len(original_line) - len(original_line.lstrip())]
    lines = code.split("\n")
    non_empty = [ln for ln in lines if ln.strip()]
    if not indent or not non_empty:
        return code
    if min(len(ln) - len(ln.lstrip()) for ln in non_empty) > 0:
        return code
    return "\n".join(indent + ln if ln.strip() else ln for ln in lines)


def _prepare_suggestion(f: Finding, file: FileDiff) -> Finding:
    end = f.end_line if f.end_line and f.end_line > f.line else None
    range_ok = end is None or all(n in file.commentable_lines for n in range(f.line, end + 1))
    if not range_ok:
        end = None

    raw = (f.suggestion or "").strip("\n")
    if not raw.strip():
        return f.model_copy(update={"end_line": end, "suggestion": None})
    m = _FENCE_RE.match(raw)
    code = m.group(1) if m else raw

    if not looks_like_code(code):
        # Это совет, а не код: переносим его в текст замечания.
        message = f"{f.message.rstrip()}\n\n{code.strip()}"
        return f.model_copy(update={"end_line": end, "suggestion": None, "message": message})

    # Модели нередко предлагают несколько строк вместо одной, не указав end_line, — например,
    # заменяют "except Exception:" на "except ... as e: / log / raise", а старое тело блока
    # остаётся ниже. Кнопку «Commit suggestion» даём, только если число строк совпадает с диапазоном.
    target_len = (end or f.line) - f.line + 1
    same_size = len(code.split("\n")) == target_len
    applicable = (
        range_ok and same_size and f.line in file.commentable_lines and not _ELLIPSIS_RE.search(code)
    )
    if applicable:
        code = _reindent(code, file.line_text.get(f.line, ""))
    return f.model_copy(
        update={"end_line": end if applicable else None, "suggestion": code, "apply_suggestion": applicable}
    )

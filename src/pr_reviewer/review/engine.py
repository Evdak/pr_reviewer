"""Оркестрация ревью: части diff -> модель -> валидация -> привязка к строкам -> отбор."""

from __future__ import annotations

import asyncio
import logging

from pydantic import ValidationError

from pr_reviewer.llm.base import ChatMessage, LLMProvider, extract_json
from pr_reviewer.review.diff import FileDiff, PreparedDiff, chunk_files
from pr_reviewer.review.prompts import build_messages
from pr_reviewer.review.repo_config import RepoConfig
from pr_reviewer.review.schema import Finding, LLMReview, ReviewResult

log = logging.getLogger(__name__)

_MAX_GENERAL = 15  # сколько замечаний вне diff показывать в summary


class ReviewEngine:
    def __init__(
        self,
        provider: LLMProvider,
        *,
        chunk_chars: int = 40_000,
        max_chunks: int = 8,
        concurrency: int = 2,
    ):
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
    ) -> ReviewResult:
        result = ReviewResult(skipped_files=list(prepared.skipped))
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
                return chunk, await self._ask(messages)

        inline: list[Finding] = []
        general: list[Finding] = []
        for chunk, review in await asyncio.gather(*(run(c) for c in chunks)):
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
                finding = finding.model_copy(update={"path": file.path})
                (inline if finding.line in file.commentable_lines else general).append(finding)

        min_rank = config.min_severity.rank
        inline = _dedupe_sorted([f for f in inline if f.severity.rank >= min_rank])
        general = _dedupe_sorted([f for f in general if f.severity.rank >= min_rank])

        result.inline = inline[:max_comments]
        result.general = general[:_MAX_GENERAL]
        result.hidden_count = max(0, len(inline) - max_comments) + max(0, len(general) - _MAX_GENERAL)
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

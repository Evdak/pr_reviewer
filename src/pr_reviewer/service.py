"""Полный сценарий ревью одного PR. Не зависит от arq — его удобно тестировать отдельно."""

from __future__ import annotations

import logging
from collections.abc import Callable

from pr_reviewer.config import Settings
from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.jobs import INCREMENTAL_ACTIONS, ReviewJob
from pr_reviewer.llm.base import LLMProvider
from pr_reviewer.review.diff import annotate_patch, prepare_files, restrict_to
from pr_reviewer.review.engine import ReviewEngine
from pr_reviewer.review.publisher import find_last_reviewed_sha, publish_review, render_summary
from pr_reviewer.review.repo_config import CONFIG_FILENAMES, RepoConfig, parse_repo_config
from pr_reviewer.review.static_checks import SECRET_FILE_RULE, run_static_checks

log = logging.getLogger(__name__)

ProviderFactory = Callable[[str | None, str | None], LLMProvider]


async def load_repo_config(
    gh: GitHubClient, job: ReviewJob, base_sha: str
) -> tuple[RepoConfig, str | None, bool]:
    """Возвращает (конфиг, ошибка разбора, найден ли файл)."""
    # Конфиг берём из base-ветки: автор PR не должен иметь возможность менять правила своего же ревью.
    for name in CONFIG_FILENAMES:
        text = await gh.get_file_content(job.owner, job.repo, name, ref=base_sha)
        if text is not None:
            return (*parse_repo_config(text), True)
    return RepoConfig(), None, False


async def run_review(
    job: ReviewJob,
    *,
    gh: GitHubClient,
    settings: Settings,
    bot_login: str,
    provider_factory: ProviderFactory,
) -> str:
    """Возвращает короткий статус для логов: reviewed / skipped:<причина> / stale."""
    pr = await gh.get_pull(job.owner, job.repo, job.number)
    if pr.get("state") != "open" or pr.get("draft"):
        return "skipped:not-open"
    head_sha = pr["head"]["sha"]
    if head_sha != job.head_sha:
        return "stale"  # уже есть более свежий push, для него поставлена своя задача

    config, config_error, config_found = await load_repo_config(gh, job, pr["base"]["sha"])
    if settings.require_repo_config and not config_found:
        return "skipped:no-config"
    if not config.enabled:
        return "skipped:disabled"
    language = config.language or settings.review_language

    reviews = await gh.list_reviews(job.owner, job.repo, job.number)
    last_sha = find_last_reviewed_sha(reviews, bot_login)
    if last_sha == head_sha:
        return "skipped:already-reviewed"

    pr_files = await gh.list_pull_files(job.owner, job.repo, job.number)
    files = pr_files
    incremental_base: str | None = None
    if job.action in INCREMENTAL_ACTIONS and last_sha:
        try:
            cmp = await gh.compare(job.owner, job.repo, last_sha, head_sha)
        except GitHubError as exc:
            if exc.transient:
                raise
            cmp = None  # коммит пропал после force-push — делаем полное ревью
        if cmp and cmp.get("status") == "ahead":
            files = cmp.get("files") or []
            incremental_base = last_sha

    # Статические проверки идут по всем файлам, включая исключённые из LLM-ревью.
    file_issues, static_findings = run_static_checks(files, language)
    # Файлы с секретами (.env, credentials.json, ключи) в модель не отправляем вовсе:
    # маскирование ловит только известные форматы, а там может быть любой пароль.
    secret_paths = {i.path for i in file_issues if i.rule_id == SECRET_FILE_RULE}
    prepared = prepare_files(
        [f for f in files if f.get("filename") not in secret_paths],
        ignore=config.ignore_patterns(),
        max_files=settings.max_files,
        max_patch_chars=settings.max_patch_chars,
    )
    if incremental_base:
        pr_paths = {f["filename"] for f in pr_files}
        allowed = {f["filename"]: annotate_patch(f["patch"])[1] for f in pr_files if f.get("patch")}
        prepared = restrict_to(prepared, allowed)
        # Файл мог появиться и исчезнуть между ревью — сообщаем только о том, что есть в PR.
        file_issues = [i for i in file_issues if i.path in pr_paths]
        static_findings = [f for f in static_findings if f.line in allowed.get(f.path, set())]
    if not prepared.files and not file_issues and not static_findings:
        log.info("%s: нечего ревьюить", job.job_id)
        return "skipped:nothing-to-review"

    provider = provider_factory(
        config.model.provider if config.model else None,
        config.model.name if config.model else None,
    )
    try:
        engine = ReviewEngine(
            provider,
            chunk_chars=settings.chunk_chars,
            max_chunks=settings.max_chunks,
            concurrency=settings.llm_concurrency,
        )
        result = await engine.review(
            title=pr.get("title") or "",
            description=pr.get("body"),
            prepared=prepared,
            config=config,
            language=language,
            incremental=incremental_base is not None,
            max_comments=min(config.max_comments, settings.max_comments_cap),
            static_findings=static_findings,
            file_issues=file_issues,
        )
    finally:
        await provider.aclose()

    # Пока модель думала, мог прийти новый push — тогда это ревью уже неактуально.
    fresh = await gh.get_pull(job.owner, job.repo, job.number)
    if fresh["head"]["sha"] != head_sha:
        return "stale"

    summary = render_summary(
        result,
        language=language,
        head_sha=head_sha,
        model_label=f"{provider.name}/{provider.model}",
        incremental_base=incremental_base,
        config_error=config_error,
    )
    await publish_review(
        gh,
        owner=job.owner,
        repo=job.repo,
        number=job.number,
        head_sha=head_sha,
        result=result,
        summary=summary,
        language=language,
    )
    log.info(
        "%s: опубликовано ревью (inline=%d, вне diff=%d)", job.job_id, len(result.inline), len(result.general)
    )
    return "reviewed"

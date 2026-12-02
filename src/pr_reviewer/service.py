"""Полный сценарий ревью одного PR. Не зависит от arq — его удобно тестировать отдельно."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass

import httpx

from pr_reviewer.config import Settings
from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.github.mcp import ContextUnavailable
from pr_reviewer.jobs import INCREMENTAL_ACTIONS, ReviewJob
from pr_reviewer.llm.base import LLMProvider
from pr_reviewer.review.checks import CheckReporter
from pr_reviewer.review.context import RepositoryContext
from pr_reviewer.review.diff import annotate_patch, prepare_files, restrict_to
from pr_reviewer.review.engine import ReviewEngine
from pr_reviewer.review.gate import ThreadState, evaluate_gate, fetch_bot_threads, parse_fail_on, resolve_threads
from pr_reviewer.review.publisher import last_review_status, publish_review, render_summary
from pr_reviewer.review.repo_config import CONFIG_FILENAMES, RepoConfig, parse_repo_config
from pr_reviewer.review.schema import Severity
from pr_reviewer.review.static_checks import SECRET_FILE_RULE, run_static_checks

log = logging.getLogger(__name__)

ProviderFactory = Callable[[str | None, str | None], LLMProvider]

_DISMISS_MESSAGE = {
    "ru": "Блокирующие замечания устранены.",
    "en": "Blocking findings have been resolved.",
}
_BLOCKED_NOTICE = {
    "ru": "⛔ **Merge заблокирован:** открытых замечаний с важностью `{sev}` и выше — {n}.",
    "en": "⛔ **Merge is blocked:** {n} open findings with severity `{sev}` or higher.",
}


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


@dataclass
class _Ctx:
    job: ReviewJob
    gh: GitHubClient
    settings: Settings
    bot_login: str
    number: int
    pr: dict
    head_sha: str
    config: RepoConfig
    config_error: str | None
    language: str
    fail_on: Severity | None
    checks: CheckReporter
    reviews: list[dict]


async def run_review(
    job: ReviewJob,
    *,
    gh: GitHubClient,
    settings: Settings,
    bot_login: str,
    provider_factory: ProviderFactory,
    attempt: int = 1,
    final_attempt: bool = True,
) -> str:
    """Возвращает короткий статус для логов: reviewed / skipped:<причина> / stale / gate:<...>."""
    number = job.number or await _find_pr_number(gh, job)
    if not number:
        return "skipped:no-pr"
    pr = await gh.get_pull(job.owner, job.repo, number)
    if pr.get("state") != "open":
        return "skipped:not-open"
    if pr.get("draft") and job.mode == "auto":
        return "skipped:draft"  # вручную (/review) черновик проверить можно
    head_sha = pr["head"]["sha"]
    if job.mode == "auto" and head_sha != job.head_sha:
        return "stale"  # уже есть более свежий push, для него поставлена своя задача

    config, config_error, config_found = await load_repo_config(gh, job, pr["base"]["sha"])
    if settings.require_repo_config and not config_found:
        return "skipped:no-config"
    if not config.enabled:
        return "skipped:disabled"

    if job.comment_id:
        try:
            await gh.add_comment_reaction(job.owner, job.repo, job.comment_id, "eyes")
        except GitHubError as exc:
            log.info("не удалось поставить реакцию: %s", exc)

    language = config.language or settings.review_language
    ctx = _Ctx(
        job=job,
        gh=gh,
        settings=settings,
        bot_login=bot_login,
        number=number,
        pr=pr,
        head_sha=head_sha,
        config=config,
        config_error=config_error,
        language=language,
        fail_on=parse_fail_on(config.fail_on or settings.default_fail_on),
        checks=CheckReporter(
            gh,
            owner=job.owner,
            repo=job.repo,
            head_sha=head_sha,
            name=settings.check_name,
            language=language,
            command=settings.review_command,
        ),
        reviews=await gh.list_reviews(job.owner, job.repo, number),
    )

    last_sha, incomplete = last_review_status(ctx.reviews, bot_login)
    if job.mode == "gate":
        return await _reevaluate_gate(ctx, last_sha, incomplete)

    if incomplete:
        last_sha = None  # Следующий запуск проверяет весь PR, включая пропущенные файлы.
    if job.mode == "auto" and last_sha == head_sha:
        return "skipped:already-reviewed"

    await ctx.checks.start(reuse=attempt > 1)
    try:
        return await _review(ctx, last_sha, provider_factory)
    except Exception as exc:
        transient = getattr(exc, "transient", False) or isinstance(exc, httpx.TransportError)
        if final_attempt or not transient:
            try:
                await ctx.checks.finish_error(str(exc))
            except Exception:
                log.exception("не удалось обновить проверку после ошибки")
        raise


async def _find_pr_number(gh: GitHubClient, job: ReviewJob) -> int:
    """check_run может прийти без привязки к PR (например, из форка) — ищем открытый PR по коммиту."""
    if not job.head_sha:
        return 0
    for pr in await gh.list_pulls_for_commit(job.owner, job.repo, job.head_sha):
        if pr.get("state") == "open":
            return int(pr["number"])
    return 0


async def _threads(ctx: _Ctx) -> ThreadState:
    try:
        return await fetch_bot_threads(ctx.gh, ctx.job.owner, ctx.job.repo, ctx.number, ctx.bot_login)
    except GitHubError as exc:
        if exc.transient:
            raise
        log.warning("не удалось получить обсуждения PR: %s", exc)
        return ThreadState()


async def _resolve_stale(ctx: _Ctx, state: ThreadState) -> None:
    """Закрывает обсуждения бота, ставшие Outdated, чтобы в PR не копились неактуальные замечания."""
    if not ctx.config.resolve_outdated or not state.stale:
        return
    done = await resolve_threads(ctx.gh, state.stale)
    log.info("%s: закрыто устаревших обсуждений: %d", ctx.job.job_id, done)


async def _missing_head_repository(path: str):
    raise ContextUnavailable("PR head repository is unavailable")


async def _review(ctx: _Ctx, last_sha: str | None, provider_factory: ProviderFactory) -> str:
    job, gh, settings, config = ctx.job, ctx.gh, ctx.settings, ctx.config
    pr_files = await gh.list_pull_files(job.owner, job.repo, ctx.number)
    files = pr_files
    incremental_base: str | None = None
    if job.mode == "auto" and job.action in INCREMENTAL_ACTIONS and last_sha:
        try:
            cmp = await gh.compare(job.owner, job.repo, last_sha, ctx.head_sha)
        except GitHubError as exc:
            if exc.transient:
                raise
            cmp = None  # коммит пропал после force-push — делаем полное ревью
        if cmp and cmp.get("status") == "ahead":
            files = cmp.get("files") or []
            incremental_base = last_sha

    # Статические проверки идут по всем файлам, включая исключённые из LLM-ревью.
    file_issues, static_findings = run_static_checks(files, ctx.language)
    # Для решения о merge нужны проблемы всего PR, а не только последнего push.
    pr_file_issues = run_static_checks(pr_files, ctx.language)[0] if incremental_base else file_issues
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

    thread_state = await _threads(ctx)
    threads = thread_state.open
    if not prepared.files and not file_issues and not static_findings:
        log.info("%s: нечего ревьюить", job.job_id)
        gate = evaluate_gate(ctx.fail_on, threads=threads, file_issues=pr_file_issues)
        await ctx.checks.finish_gate(gate)
        if gate.passed:
            await _dismiss_changes_requested(ctx)
        await _resolve_stale(ctx, thread_state)
        return "skipped:nothing-to-review"

    provider = provider_factory(
        config.model.provider if config.model else None,
        config.model.name if config.model else None,
    )
    try:
        async with AsyncExitStack() as stack:
            context = None
            mode = "diff-only"
            if settings.review_mode != "diff-only" and hasattr(provider, "agent_turn"):
                head_repo = ctx.pr["head"].get("repo")
                if head_repo:
                    fetch = await stack.enter_async_context(gh.snapshot(
                        head_repo["owner"]["login"], head_repo["name"], ctx.head_sha, settings.github_mcp_command
                    ))
                else:
                    # GitHub can omit a deleted fork. The diff itself is still available.
                    fetch = _missing_head_repository
                context = RepositoryContext(fetch, config.ignore_patterns(), [f.path for f in prepared.files])
                mode = "agent"
            elif settings.review_mode == "agent":
                raise ValueError(f"{provider.name} does not support agent reviews")
            engine = ReviewEngine(
                provider,
                context=context,
                chunk_chars=settings.chunk_chars,
                max_chunks=settings.max_chunks,
                concurrency=settings.llm_concurrency,
            )
            result = await engine.review(
                title=ctx.pr.get("title") or "",
                description=ctx.pr.get("body"),
                prepared=prepared,
                config=config,
                language=ctx.language,
                incremental=incremental_base is not None,
                max_comments=min(config.max_comments, settings.max_comments_cap),
                static_findings=static_findings,
                file_issues=file_issues,
            )
    finally:
        await provider.aclose()

    # Пока модель думала, мог прийти новый push — тогда это ревью уже неактуально.
    fresh = await gh.get_pull(job.owner, job.repo, ctx.number)
    if fresh["head"]["sha"] != ctx.head_sha:
        await ctx.checks.finish_stale()
        return "stale"

    # При полном ревью вручную модель повторит то, что уже висит открытым обсуждением, — не дублируем.
    open_keys = {(t.path, t.line, t.rule_id) for t in threads}
    fresh_inline = [f for f in result.inline if (f.path, f.line, f.rule_id) not in open_keys]
    result.already_open = len(result.inline) - len(fresh_inline)
    result.inline = fresh_inline

    gate = evaluate_gate(ctx.fail_on, threads=threads, file_issues=pr_file_issues, new_findings=result.inline)
    notice = None
    if not gate.passed and ctx.fail_on is not None:
        notice = _BLOCKED_NOTICE.get(ctx.language, _BLOCKED_NOTICE["en"]).format(
            sev=ctx.fail_on.value, n=len(gate.blocking)
        )
    summary = render_summary(
        result,
        language=ctx.language,
        head_sha=ctx.head_sha,
        model_label=f"{provider.name}/{provider.model} ({mode})",
        incremental_base=incremental_base,
        config_error=ctx.config_error,
        notice=notice,
    )
    event = "REQUEST_CHANGES" if config.request_changes and not gate.passed else "COMMENT"
    review = await publish_review(
        gh,
        owner=job.owner,
        repo=job.repo,
        number=ctx.number,
        head_sha=ctx.head_sha,
        result=result,
        summary=summary,
        language=ctx.language,
        event=event,
        fail_on=ctx.fail_on,
    )
    if result.failed_files:
        await ctx.checks.finish_incomplete(review.get("html_url"))
        await _resolve_stale(ctx, thread_state)
        return "incomplete"
    await ctx.checks.finish_gate(gate, review_url=review.get("html_url"))
    if gate.passed:
        await _dismiss_changes_requested(ctx)
    await _resolve_stale(ctx, thread_state)
    log.info(
        "%s: опубликовано ревью (inline=%d, вне diff=%d, блокирующих=%d)",
        job.job_id, len(result.inline), len(result.general), len(gate.blocking),
    )
    return "reviewed"


async def _reevaluate_gate(ctx: _Ctx, last_sha: str | None, incomplete: bool) -> str:
    """Обсуждение resolved/unresolved: пересчитать статус проверки без обращения к модели."""
    latest = await ctx.checks.find_latest()
    if latest and latest.get("status") != "completed":
        return "gate:review-running"  # идущее ревью само выставит итог
    if incomplete or (latest and latest.get("conclusion") == "action_required"):
        return "gate:incomplete"
    if latest is None and not last_sha:
        return "gate:never-reviewed"
    if latest:
        ctx.checks.attach(latest)
    pr_files = await ctx.gh.list_pull_files(ctx.job.owner, ctx.job.repo, ctx.number)
    file_issues, _ = run_static_checks(pr_files, ctx.language)
    gate = evaluate_gate(ctx.fail_on, threads=(await _threads(ctx)).open, file_issues=file_issues)
    await ctx.checks.finish_gate(gate)
    if gate.passed:
        await _dismiss_changes_requested(ctx)
    return "gate:passed" if gate.passed else "gate:failed"


async def _dismiss_changes_requested(ctx: _Ctx) -> None:
    """Снимает прежние «Changes requested» бота, когда блокирующих замечаний не осталось."""
    message = _DISMISS_MESSAGE.get(ctx.language, _DISMISS_MESSAGE["en"])
    for review in ctx.reviews:
        if (review.get("user") or {}).get("login") != ctx.bot_login or review.get("state") != "CHANGES_REQUESTED":
            continue
        try:
            await ctx.gh.dismiss_review(ctx.job.owner, ctx.job.repo, ctx.number, review["id"], message)
        except GitHubError as exc:
            log.warning("не удалось снять Changes requested с ревью %s: %s", review.get("id"), exc)

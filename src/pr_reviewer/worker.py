"""arq-воркер, выполняющий задачи ревью из Redis.

Запуск: arq pr_reviewer.worker.WorkerSettings
"""

from __future__ import annotations

import logging

import httpx
from arq import Retry
from arq.connections import RedisSettings

from pr_reviewer.config import get_settings
from pr_reviewer.github.auth import GitHubAppAuth
from pr_reviewer.github.client import GitHubClient, GitHubError
from pr_reviewer.jobs import ReviewJob
from pr_reviewer.llm.base import LLMError
from pr_reviewer.llm.registry import create_provider
from pr_reviewer.logging_setup import setup_logging
from pr_reviewer.service import run_review

log = logging.getLogger(__name__)


async def startup(ctx: dict) -> None:
    setup_logging()
    settings = get_settings()
    ctx["settings"] = settings
    ctx["http"] = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
    ctx["auth"] = GitHubAppAuth(settings.github_app_id, settings.private_key_pem(), settings.github_api_url)


async def shutdown(ctx: dict) -> None:
    await ctx["http"].aclose()


async def review_pr(ctx: dict, **job_kwargs) -> str:
    settings = ctx["settings"]
    http: httpx.AsyncClient = ctx["http"]
    auth: GitHubAppAuth = ctx["auth"]
    job = ReviewJob(**job_kwargs)
    attempt = ctx.get("job_try", 1)
    final_attempt = attempt >= settings.job_max_tries
    try:
        token = await auth.installation_token(job.installation_id, http)
        bot_login = settings.github_bot_login or await auth.bot_login(http)
        gh = GitHubClient(http, token, settings.github_api_url)
        status = await run_review(
            job,
            gh=gh,
            settings=settings,
            bot_login=bot_login,
            provider_factory=lambda provider, model: create_provider(settings, provider, model),
            attempt=attempt,
            final_attempt=final_attempt,
        )
    except (GitHubError, LLMError) as exc:
        if exc.transient and not final_attempt:
            delay = 30 * ctx.get("job_try", 1)
            log.warning("%s: временная ошибка, повтор через %ss: %s", job.job_id, delay, exc)
            raise Retry(defer=delay) from exc
        log.error("%s: ошибка без повтора: %s", job.job_id, exc)
        raise
    except httpx.TransportError as exc:
        if final_attempt:
            raise
        delay = 30 * ctx.get("job_try", 1)
        log.warning("%s: сетевая ошибка, повтор через %ss: %s", job.job_id, delay, exc)
        raise Retry(defer=delay) from exc
    log.info("%s: %s", job.job_id, status)
    return status


_settings = get_settings()


class WorkerSettings:
    functions = [review_pr]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(_settings.redis_url)
    max_jobs = _settings.worker_max_jobs
    job_timeout = _settings.job_timeout_seconds
    max_tries = _settings.job_max_tries

"""HTTP-сервис: принимает вебхуки GitHub и ставит задачи ревью в очередь Redis.

Запуск: uvicorn pr_reviewer.api.app:create_app --factory --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Protocol

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from pr_reviewer.api.security import verify_signature
from pr_reviewer.config import Settings, get_settings
from pr_reviewer.jobs import parse_event
from pr_reviewer.logging_setup import setup_logging

log = logging.getLogger(__name__)


class JobQueue(Protocol):
    async def enqueue_job(
        self, function: str, *args: Any, _job_id: str | None = None, **kwargs: Any
    ) -> Any: ...


def create_app(settings: Settings | None = None, queue: JobQueue | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = None
        if queue is None:
            pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            app.state.queue = pool
        else:
            app.state.queue = queue
        try:
            yield
        finally:
            if pool is not None:
                await pool.aclose()

    app = FastAPI(title="PR Reviewer", lifespan=lifespan)

    @app.get("/", include_in_schema=False)
    async def home() -> FileResponse:
        return FileResponse(Path(__file__).with_name("index.html"), media_type="text/html")

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(
        request: Request,
        x_github_event: str = Header(default=""),
        x_github_delivery: str = Header(default=""),
        x_hub_signature_256: str | None = Header(default=None),
    ) -> JSONResponse:
        body = await request.body()
        if not verify_signature(settings.github_webhook_secret.get_secret_value(), body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="invalid signature")

        if x_github_event == "ping":
            return JSONResponse({"status": "pong"})

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="invalid json") from exc

        job, reason = parse_event(x_github_event, payload, settings, x_github_delivery)
        if job is None:
            log.info("delivery %s пропущен: %s", x_github_delivery, reason)
            return JSONResponse({"status": "ignored", "reason": reason}, status_code=202)

        enqueued = await request.app.state.queue.enqueue_job(
            "review_pr", _job_id=job.job_id, **job.to_kwargs()
        )
        status = "queued" if enqueued is not None else "duplicate"
        log.info("delivery %s: %s %s", x_github_delivery, status, job.job_id)
        return JSONResponse({"status": status, "job_id": job.job_id}, status_code=202)

    return app

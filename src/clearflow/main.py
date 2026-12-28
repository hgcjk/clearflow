from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from clearflow import __version__
from clearflow.api.v1.router import api_router
from clearflow.core.config import Settings, get_settings
from clearflow.core.database import SessionLocal, ping_database
from clearflow.core.errors import AppError
from clearflow.core.redis import RateLimiter, RedisCache
from clearflow.services.outbox import dispatch_pending_events, make_redis_publisher

logger = logging.getLogger("clearflow.outbox")


def _dispatch_outbox_once(cache: RedisCache, settings: Settings) -> None:
    if not cache.enabled:
        return
    with SessionLocal() as session:
        try:
            publisher = make_redis_publisher(cache, settings.outbox_stream_name)
            result = dispatch_pending_events(
                session,
                publisher=publisher,
                limit=settings.outbox_batch_size,
            )
            session.commit()
            if result.scanned:
                logger.info(
                    "outbox dispatch scanned=%s published=%s failed=%s",
                    result.scanned,
                    result.published,
                    result.failed,
                )
        except Exception:
            session.rollback()
            raise


async def _outbox_loop(cache: RedisCache, settings: Settings) -> None:
    while True:
        await asyncio.sleep(settings.outbox_poll_interval_seconds)
        try:
            await asyncio.to_thread(_dispatch_outbox_once, cache, settings)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a background poller must not crash the API process.
            logger.exception("outbox dispatch cycle failed; events remain in PostgreSQL for retry")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    cache = RedisCache(
        settings.redis_url,
        timeout_seconds=settings.redis_socket_timeout_seconds,
        enabled=settings.redis_enabled,
    )
    app.state.redis_cache = cache
    app.state.transfer_rate_limiter = RateLimiter(
        cache,
        "transfers",
        settings.rate_limit_transfer_requests,
        settings.rate_limit_window_seconds,
        settings.rate_limit_enabled,
    )
    app.state.login_rate_limiter = RateLimiter(
        cache,
        "login",
        settings.rate_limit_login_requests,
        settings.rate_limit_window_seconds,
        settings.rate_limit_enabled,
    )
    task: asyncio.Task[None] | None = None
    if settings.outbox_dispatch_enabled and cache.enabled:
        task = asyncio.create_task(_outbox_loop(cache, settings))
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        cache.close()


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(
        title=f"{settings.app_name} API",
        version=__version__,
        description=(
            "Idempotent multi-currency payment ledger, ISO 20022 camt.053 reconciliation, "
            "real-time AML monitoring, four-eyes approval, hash-chained audit, and an auditable "
            "AI Compliance Copilot."
        ),
        lifespan=lifespan,
    )

    @application.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})

    @application.get("/", include_in_schema=False)
    def root() -> dict[str, Any]:
        return {
            "name": settings.app_name,
            "version": __version__,
            "health": "/health",
            "docs": "/docs",
            "api": settings.api_v1_prefix,
        }

    @application.get("/health", tags=["ops"])
    def health(request: Request) -> JSONResponse:
        database_ok = ping_database()
        cache: RedisCache = request.app.state.redis_cache
        redis_ok = cache.ping()
        payload = {
            "status": "ok" if database_ok else "degraded",
            "service": settings.app_name,
            "version": __version__,
            "database": "ok" if database_ok else "unavailable",
            "redis": "ok" if redis_ok else "degraded",
        }
        return JSONResponse(status_code=200 if database_ok else 503, content=payload)

    application.include_router(api_router, prefix=settings.api_v1_prefix)
    return application


app = create_app()

"""Composition root: build the app, its database, providers and Nexus client.

No request path starts a timer. Commute scheduling runs in separate processes;
this app only validates input, writes durable state and answers reads.
"""

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from assistant_api.commute.bark_router import router as bark_router
from assistant_api.commute.router import router as commute_router
from assistant_api.commute.schemas import ErrorEnvelope
from assistant_api.commute.runtime import (
    CommuteRuntime,
    build_runtime,
    validate_commute_configuration,
)
from assistant_api.core.config import Settings, get_settings
from assistant_api.core.errors import AssistantError
from assistant_api.core.observability import RequestObservationMiddleware, safe_error_code
from assistant_api.infrastructure.database import create_engine_and_factory
from assistant_api.models import Base
from assistant_api.nexus_client import NexusError, NexusPilotClient
from assistant_api.routers import (
    assistant,
    auth,
    calendar_feed,
    data_sources,
    internal_tools,
    agent_responses,
    matters,
    memory,
    preferences,
    operation_catalog,
    sync_ios,
)
from assistant_api.services.run_service import shutdown_background_tasks


_CALENDAR_TOKEN_PATH = re.compile(r"(/api/v1/calendar/)[^/\s?]+(\.ics)")


class _CalendarTokenLogFilter(logging.Filter):
    """Redact private feed tokens if a server access logger records the path."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, dict):
            record.args = {
                key: (
                    _CALENDAR_TOKEN_PATH.sub(r"\1<redacted>\2", value)
                    if isinstance(value, str)
                    else value
                )
                for key, value in record.args.items()
            }
        elif record.args:
            record.args = tuple(
                _CALENDAR_TOKEN_PATH.sub(r"\1<redacted>\2", item)
                if isinstance(item, str)
                else item
                for item in record.args
            )
        return True


def _redact_calendar_tokens() -> None:
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, _CalendarTokenLogFilter) for item in logger.filters):
        logger.addFilter(_CalendarTokenLogFilter())


def create_app(
    settings: Settings | None = None,
    *,
    nexus_transport: httpx.AsyncBaseTransport | None = None,
    commute_runtime: CommuteRuntime | None = None,
    bark_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build one isolated application instance.

    Supplement routes save user content separately from the business-operation planner.
    Shared place lookups are published separately from draft mutations.
    Owned memory uses this Assistant database and a separate private encryption key;
    Nexus is composed only as the model/Agent integration, not its memory store.
    Tests pass explicit settings, an `httpx.MockTransport` and/or a fixed-clock
    commute runtime, which is why no module-level engine or client exists.
    """

    resolved = settings or get_settings()
    if resolved.web_push_enabled and (not resolved.web_push_public_key or not resolved.web_push_private_key_path
            or not resolved.web_push_private_key_path.is_file()):
        raise ValueError('Browser push requires a persistent public key and an existing private key file')
    _redact_calendar_tokens()
    validate_commute_configuration(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine, factory = create_engine_and_factory(resolved.database_url)
        app.state.engine = engine
        app.state.session_factory = factory
        from assistant_api.services.memory_repository import MemoryStore
        app.state.memory_store = MemoryStore(factory, resolved.memory_encryption_key_path)
        factory.configure(info={'memory_store':app.state.memory_store})
        if resolved.allow_schema_create:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        app.state.nexus_client = NexusPilotClient(
            base_url=resolved.nexus_base_url,
            application_id=resolved.nexus_application_id,
            application_token=resolved.nexus_application_token.get_secret_value(),
            request_timeout_seconds=resolved.nexus_request_timeout_seconds,
            stream_timeout_seconds=resolved.nexus_stream_timeout_seconds,
            transport=nexus_transport,
        )
        from assistant_api.services.conversation_analysis import configured_analyzer
        analysis = configured_analyzer(resolved, transport=nexus_transport, session_factory=factory)
        app.state.conversation_memory_executor = analysis
        app.state.commute_runtime = commute_runtime or build_runtime(resolved)
        app.state.bark_transport = bark_transport
        try:
            yield
        finally:
            await shutdown_background_tasks()
            await app.state.commute_runtime.aclose()
            if analysis:
                await analysis.client.aclose()
            await app.state.nexus_client.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Personal Assistant API",
        version="0.1.0",
        description=(
            "本地用户与业务数据服务；AI 执行通过 NexusPilot 应用接口完成。"
            "通勤提醒的天气/ETA/推送由服务端供应商适配器提供，"
            "定时任务运行在独立调度器与 worker 进程。"
        ),
        lifespan=lifespan,
        responses={
            400: {"model": ErrorEnvelope, "description": "请求无效"},
            401: {"model": ErrorEnvelope, "description": "未认证"},
            403: {"model": ErrorEnvelope, "description": "无权访问"},
            404: {"model": ErrorEnvelope, "description": "资源不存在"},
            409: {"model": ErrorEnvelope, "description": "冲突"},
            422: {"model": ErrorEnvelope, "description": "字段校验失败"},
            428: {"model": ErrorEnvelope, "description": "缺少 If-Match"},
            500: {"model": ErrorEnvelope, "description": "服务器错误"},
            503: {"model": ErrorEnvelope, "description": "供应商暂不可用"},
        },
    )
    app.state.settings = resolved
    from assistant_api.routers.browser_push import router as browser_push_router
    app.include_router(browser_push_router)

    app.include_router(auth.router)
    app.include_router(assistant.router)
    app.include_router(memory.router)
    app.include_router(memory.business_router)
    app.include_router(preferences.router)
    app.include_router(operation_catalog.router)
    app.include_router(internal_tools.router)
    app.include_router(agent_responses.router)
    app.include_router(data_sources.router)
    app.include_router(data_sources.content_router)
    app.include_router(commute_router)
    app.include_router(bark_router)
    app.include_router(calendar_feed.router)
    app.include_router(calendar_feed.feed_router)
    from assistant_api.routers import follow_ups
    from assistant_api.services.business_events import install_change_events
    install_change_events()
    app.include_router(follow_ups.router)
    from assistant_api.routers import display_cards
    app.include_router(display_cards.router)
    from assistant_api.routers import image_attachments
    app.include_router(image_attachments.router)
    from assistant_api.routers import markdown_attachments
    app.include_router(markdown_attachments.router)
    from assistant_api.routers import records
    app.include_router(records.router)
    from assistant_api.routers import next_actions
    app.include_router(next_actions.router)
    from assistant_api.routers import places
    app.include_router(places.router)
    from assistant_api.routers import conversation_topics
    app.include_router(conversation_topics.router)
    app.include_router(matters.router)
    app.include_router(sync_ios.router)

    from assistant_api.routers import supplements
    app.include_router(supplements.router)

    app.add_middleware(RequestObservationMiddleware, on_unhandled=_unexpected_request_error)

    @app.exception_handler(AssistantError)
    async def assistant_error_handler(request: Request, error: AssistantError) -> JSONResponse:
        """Return expected failures and their explicitly prepared, caller-safe business details."""

        return _error_response(
            request,
            error.status_code,
            error.code,
            error.message,
            retryable=bool(getattr(error, "retryable", False)),
            details=error.details,
        )

    @app.exception_handler(NexusError)
    async def nexus_error_handler(request: Request, error: NexusError) -> JSONResponse:
        """Translate remote failures without exposing remote internals."""

        from assistant_api.nexus_client.errors import public_nexus_message

        status_code, code = _nexus_status(error)
        return _error_response(
            request,
            status_code,
            code,
            public_nexus_message(error),
            retryable=bool(error.retryable),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, _error: RequestValidationError
    ) -> JSONResponse:
        return _error_response(
            request,
            422,
            "invalid_request",
            "请求字段格式或取值无效。",
            retryable=False,
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, error: HTTPException) -> JSONResponse:
        code = "not_found" if error.status_code == 404 else "http_error"
        if error.status_code == 405:
            code = "method_not_allowed"
        return _error_response(
            request,
            error.status_code,
            code,
            "请求无法处理。",
            retryable=False,
        )

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, Any]:
        """Report liveness plus non-secret provider configuration state."""

        return {
            "status": "ok",
            "environment": resolved.environment,
            "nexus_application": resolved.nexus_application_id,
            "schema_auto_create": resolved.allow_schema_create,
            "commute_provider_mode": resolved.commute_provider_mode,
        }

    return app


def _nexus_status(error: NexusError) -> tuple[int, str]:
    """Map a remote failure to a local status that keeps the cause distinguishable."""

    from assistant_api.nexus_client.errors import NexusAdmissionError, NexusContextWindowError, NexusMemoryError
    if isinstance(error, NexusAdmissionError):
        return 503, error.code
    if isinstance(error, NexusContextWindowError):
        return 422, error.code
    if isinstance(error, NexusMemoryError):
        return error.status_code, error.code
    if error.code == "nexus_timeout":
        return 504, error.code
    if error.code == "nexus_unavailable":
        return 503, error.code
    if error.code == "nexus_resource_not_found":
        return 404, error.code
    return 502, error.code


def _unexpected_request_error(request: Request) -> JSONResponse:
    """Return a safe 500 without exposing the raw exception, parameters or data."""
    return _error_response(request, 500, 'internal_error', '服务器暂时无法处理该请求。', retryable=True)


def _error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    *,
    retryable: bool,
    details: dict | None = None,
) -> JSONResponse:
    """Build the public error envelope, adding only explicitly supplied safe business details."""

    request.state.observation_error_code = safe_error_code(code)
    request_id = getattr(request.state, "request_id", None) or str(uuid4())
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "retryable": retryable,
                **({"details": details} if details is not None else {}),
            },
            "request_id": request_id,
        },
        headers={"Cache-Control": "no-store", "X-Request-ID": request_id},
    )


app = create_app()

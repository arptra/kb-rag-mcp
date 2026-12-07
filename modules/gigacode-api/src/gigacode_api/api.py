"""Small ASGI API with bounded input and cancellable CLI requests."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .errors import ApiError
from .schemas import ChatCompletionRequest

if TYPE_CHECKING:
    from .config import Settings
    from .runner import CliRunner

def _error_response(
    message: str,
    *,
    status_code: int,
    code: str,
    param: str | None = None,
) -> JSONResponse:
    error_type = (
        "authentication_error" if status_code == 401 else
        "server_error" if status_code >= 500 else "invalid_request_error"
    )
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return JSONResponse(
        {"error": {"message": message, "type": error_type, "param": param, "code": code}},
        status_code=status_code,
        headers=headers,
    )


class _BearerAuth:
    """Pure ASGI middleware preserves receive/disconnect semantics."""

    def __init__(self, app: ASGIApp, api_key: str | None) -> None:
        self.app = app
        self.expected = f"Bearer {api_key}".encode() if api_key else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != "/health" and self.expected:
            supplied = Headers(scope=scope).get("authorization", "").encode()
            if not secrets.compare_digest(supplied, self.expected):
                response = _error_response(
                    "Invalid or missing API key", status_code=401, code="invalid_api_key",
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def _read_json(request: Request, limit: int) -> Any:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        raise ApiError(
            "Content-Type must be application/json", status_code=415, code="invalid_content_type",
        )
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise ApiError("Request body is too large", status_code=413, code="request_too_large")
        body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise ApiError("Request body is not valid JSON", code="invalid_json") from exc


async def _wait_for_disconnect(request: Request) -> None:
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


async def _until_disconnected[T](request: Request, operation: Awaitable[T]) -> T:
    work = asyncio.ensure_future(operation)
    disconnected = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait((work, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return await work
        raise ClientDisconnect()
    finally:
        for task in (work, disconnected):
            if not task.done():
                task.cancel()
        # Await cancellation so the runner can terminate its subprocess before releasing capacity.
        await asyncio.gather(work, disconnected, return_exceptions=True)


def create_app(settings: Settings | None = None, runner: CliRunner | None = None) -> Starlette:
    """Create a standalone application; a fake runner can be injected for tests."""
    if settings is None:
        from .config import Settings

        settings = Settings.from_env()
    if runner is None:
        from .runner import CliRunner

        runner = CliRunner(settings)

    active_runner = runner
    config = settings
    slots = asyncio.Semaphore(config.max_concurrency)

    async def health(_request: Request) -> Response:
        # Liveness is deliberately independent of CLI authentication and provider availability.
        return JSONResponse({"status": "ok"})

    async def capabilities(request: Request) -> Response:
        result = await _until_disconnected(request, active_runner.capabilities())
        return JSONResponse(result)

    async def models(request: Request) -> Response:
        names = await _until_disconnected(request, active_runner.models())
        return JSONResponse({
            "object": "list",
            "data": [
                {"id": name, "object": "model", "created": 0, "owned_by": "cli"}
                for name in names
            ],
        })

    async def complete(body: ChatCompletionRequest) -> Any:
        try:
            await asyncio.wait_for(slots.acquire(), timeout=config.queue_timeout_seconds)
        except TimeoutError as exc:
            raise ApiError(
                "Model API is busy; retry later", status_code=429, code="queue_timeout",
            ) from exc
        try:
            return await active_runner.complete(body)
        finally:
            slots.release()

    async def chat_completions(request: Request) -> Response:
        payload = await _read_json(request, config.max_request_bytes)
        try:
            body = ChatCompletionRequest.model_validate(payload)
        except ValidationError as exc:
            first = exc.errors(include_url=False, include_input=False)[0]
            param = ".".join(str(item) for item in first["loc"]) or None
            raise ApiError(str(first["msg"]), param=param) from exc
        result = await _until_disconnected(request, complete(body))
        response: dict[str, Any] = {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": result.model or body.model or "cli-default",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": result.text},
                "finish_reason": result.finish_reason,
            }],
        }
        if result.usage:
            response["usage"] = result.usage
        return JSONResponse(response)

    async def api_error(_request: Request, exc: Exception) -> Response:
        assert isinstance(exc, ApiError)
        return _error_response(
            str(exc), status_code=exc.status_code, code=exc.code, param=exc.param,
        )

    async def disconnected(_request: Request, _exc: Exception) -> Response:
        # A disconnected client will never receive it, but ASGI still requires a response.
        return Response(status_code=499)

    async def unexpected_error(_request: Request, _exc: Exception) -> Response:
        return _error_response(
            "Internal model API error", status_code=500, code="internal_error",
        )

    async def http_error(_request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)
        return _error_response(
            str(exc.detail), status_code=exc.status_code, code="http_error",
        )

    app = Starlette(
        routes=[
            Route("/health", health),
            Route("/v1/models", models),
            Route("/v1/capabilities", capabilities),
            Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        ],
        middleware=[Middleware(_BearerAuth, api_key=config.api_key)],
        exception_handlers={
            ApiError: api_error,
            ClientDisconnect: disconnected,
            HTTPException: http_error,
            Exception: unexpected_error,
        },
    )
    app.state.settings = config
    app.state.runner = active_runner
    return app

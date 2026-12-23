"""Pieces every service shares: body limit, API-key check, metrics server, JSON logs."""

import hmac
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Request
from prometheus_client import start_http_server
from pydantic import SecretStr
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from canary.store import DATABASE_ERRORS

log = logging.getLogger("web")

MAX_BODY_BYTES = 64 * 1024


class BodyLimit:
    """Refuses large bodies, counting real bytes because the content-length header can be missing or false."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            size += len(message.get("body", b""))
            if size > MAX_BODY_BYTES:
                await JSONResponse({"detail": "request body too large"}, 413)(scope, receive, send)
                return
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        pending = iter(messages)

        async def replay() -> Message:
            return next(pending, None) or await receive()

        await self.app(scope, replay, send)


async def _database_unavailable(request: Request, error: Exception) -> JSONResponse:
    log.warning(
        "database unavailable", extra={"fields": {"path": request.url.path, "error": type(error).__name__}}
    )
    return JSONResponse({"detail": "database unavailable, try again"}, 503, {"Retry-After": "1"})


def handle_database_errors(app: FastAPI) -> None:
    for error in DATABASE_ERRORS:
        app.add_exception_handler(error, _database_unavailable)


def require_key(expected: SecretStr) -> Callable[[str], None]:
    secret = expected.get_secret_value().encode()

    def check(x_api_key: Annotated[str, Header()] = "") -> None:
        if not hmac.compare_digest(x_api_key.encode(), secret):
            raise HTTPException(401, "missing or wrong API key")

    return check


@contextmanager
def metrics_server(port: int) -> Iterator[None]:
    """Metrics get their own port so that the public service never exposes them."""
    if not port:
        yield
        return
    server, thread = start_http_server(port)
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"level": record.levelname, "logger": record.name, "message": record.getMessage()}
        entry |= getattr(record, "fields", {})
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx2").setLevel(logging.WARNING)

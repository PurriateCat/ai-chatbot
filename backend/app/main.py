import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from . import scheduler
from .config import settings
from .database import init_db
from .logging_config import configure_logging, reset_request_id, set_request_id
from .routers import auth, characters, chat

configure_logging()
logger = logging.getLogger("app")
access_logger = logging.getLogger("app.access")


class RequestLoggingMiddleware:
    """Pure-ASGI request logger + correlation id.

    Implemented as raw ASGI (not BaseHTTPMiddleware) on purpose:
    BaseHTTPMiddleware buffers streaming/SSE responses, which would defeat the
    typing/bubble pacing and token streaming.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        header_map = dict(scope.get("headers") or [])
        rid_raw = header_map.get(b"x-request-id")
        request_id = rid_raw.decode() if rid_raw else uuid4().hex[:8]
        token = set_request_id(request_id)
        start = time.perf_counter()
        status = {"code": 500}

        async def send_wrapper(message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                MutableHeaders(scope=message).append("X-Request-ID", request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
            elapsed = (time.perf_counter() - start) * 1000
            level = logging.DEBUG if scope.get("path") == "/health" else logging.INFO
            access_logger.log(
                level,
                "%s %s -> %s (%.0fms)",
                scope.get("method"),
                scope.get("path"),
                status["code"],
                elapsed,
            )
        except Exception:
            elapsed = (time.perf_counter() - start) * 1000
            access_logger.exception(
                "%s %s -> ERROR (%.0fms)",
                scope.get("method"),
                scope.get("path"),
                elapsed,
            )
            raise
        finally:
            reset_request_id(token)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "Starting up (model=%s, tz=%s, log_level=%s)",
        settings.openrouter_model,
        settings.timezone,
        settings.log_level,
    )
    await init_db()
    logger.info("Database ready")
    tasks = scheduler.start()
    try:
        yield
    finally:
        logger.info("Shutting down")
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except Exception:  # noqa: BLE001
                pass


app = FastAPI(title="Character AI Chat", version="1.0.0", lifespan=lifespan)

# Outermost: logging (raw ASGI, streaming-safe), then CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestLoggingMiddleware)


# Serve synthesized voice notes, generated avatars, chat pictures and user uploads.
os.makedirs(os.path.join(settings.media_dir, "voice"), exist_ok=True)
os.makedirs(os.path.join(settings.media_dir, "avatars"), exist_ok=True)
os.makedirs(os.path.join(settings.media_dir, "chat"), exist_ok=True)
os.makedirs(os.path.join(settings.media_dir, "uploads"), exist_ok=True)
app.mount("/media", StaticFiles(directory=settings.media_dir), name="media")

app.include_router(auth.router)
app.include_router(characters.router)
app.include_router(chat.router)


@app.get("/health")
async def health():
    return {"status": "ok", "model": settings.openrouter_model}

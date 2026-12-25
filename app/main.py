import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import auth, monitors
from app.checks import scheduler
from app.config import settings
from app.db import create_tables, engine

STATIC = Path(__file__).parent / "static"
CSP = "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"


@asynccontextmanager
async def lifespan(_: FastAPI):
    await create_tables()
    task = asyncio.create_task(scheduler()) if settings.scheduler_enabled else None
    yield
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    await engine.dispose()


app = FastAPI(title="ContractPulse", version="1.0.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(monitors.router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class SecurityHeaders:
    """Plain ASGI middleware, so event streams are never buffered."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                extra = {
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "same-origin",
                }
                # The generated API docs load their viewer from a CDN.
                if scope["path"] not in ("/docs", "/redoc"):
                    extra["Content-Security-Policy"] = CSP
                message["headers"] = [
                    *message["headers"],
                    *((k.lower().encode(), v.encode()) for k, v in extra.items()),
                ]
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


app.add_middleware(SecurityHeaders)


@app.get("/health", include_in_schema=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request

from app.auth import auth
from app.config import DEFAULT_PORT
from app.registry import registry
from app.routes import router
from app.tunnel import start_ngrok_tunnel, stop_ngrok_tunnels


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async def stale_loop() -> None:
        while True:
            await asyncio.sleep(10.0)
            await registry.reap_stale_devices()

    reaper_task = asyncio.create_task(stale_loop())
    try:
        yield
    finally:
        reaper_task.cancel()
        try:
            await reaper_task
        except asyncio.CancelledError:
            pass


def create_app() -> FastAPI:
    application = FastAPI(
        title="Device Dashboard Server",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    application.include_router(router)
    return application


app = create_app()


def main() -> None:
    try:
        public_url = start_ngrok_tunnel(DEFAULT_PORT)
    except Exception as exc:
        print(f"[error] {exc}")
        raise SystemExit(1) from exc

    print(f"Dashboard: {public_url}")
    print(f"Password:  {auth.password}")

    try:
        uvicorn.run(
            app,
            host="127.0.0.1",
            port=DEFAULT_PORT,
            log_level="warning",
            access_log=False,
            ws_max_size=50 * 1024 * 1024,
        )
    finally:
        stop_ngrok_tunnels()

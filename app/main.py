"""FastAPI application entrypoint, security middleware, health checks, and worker lifecycle."""

import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.config import get_settings
from app.database import Base, SessionLocal, engine
from app.routers import auth, pages, products, storage, videos, youtube
from app.services.publisher import default_worker_id, run_worker_tick

logger = logging.getLogger("autovid.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _validate_startup_config() -> None:
    settings = get_settings()
    if settings.is_production:
        if settings.app_secret_key.startswith("dev-insecure") or settings.app_secret_key.startswith("replace-with"):
            raise RuntimeError("APP_SECRET_KEY must be set to a strong random secret in production.")
        if not settings.token_encryption_key or settings.token_encryption_key.startswith("replace-with"):
            raise RuntimeError("TOKEN_ENCRYPTION_KEY must be set in production.")
        if settings.storage_mode == "r2" and not settings.r2_configured:
            raise RuntimeError("R2 credentials must be configured when STORAGE_MODE=r2.")


def _embedded_worker_loop(stop_event: threading.Event) -> None:
    settings = get_settings()
    worker_id = f"embedded-{default_worker_id()}"
    logger.info("Embedded background worker started (%s)", worker_id)
    while not stop_event.is_set():
        try:
            with SessionLocal() as db:
                processed = run_worker_tick(db, worker_id)
                if processed:
                    logger.info("Embedded worker processed %d job(s).", processed)
        except Exception:
            logger.exception("Embedded worker tick failed")
        stop_event.wait(timeout=settings.worker_poll_interval_seconds)
    logger.info("Embedded background worker stopped (%s)", worker_id)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    _validate_startup_config()

    # Ensure tables exist for zero-friction local runs (Alembic migrations are also provided)
    Base.metadata.create_all(bind=engine)
    if settings.effective_storage_mode == "local":
        settings.local_storage_path.mkdir(parents=True, exist_ok=True)

    stop_event = threading.Event()
    worker_thread: threading.Thread | None = None
    if settings.embedded_worker and settings.app_env != "test":
        worker_thread = threading.Thread(
            target=_embedded_worker_loop,
            args=(stop_event,),
            name="autovid-embedded-worker",
            daemon=True,
        )
        worker_thread.start()

    try:
        yield
    finally:
        if worker_thread is not None:
            stop_event.set()
            worker_thread.join(timeout=3.0)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(pages.router)
    app.include_router(auth.router)
    app.include_router(products.router)
    app.include_router(videos.router)
    app.include_router(youtube.router)
    app.include_router(storage.router)

    @app.get("/healthz")
    def healthz():
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "storage_mode": settings.effective_storage_mode,
            "google_oauth_configured": settings.google_oauth_configured,
            "demo_mode": settings.demo_mode,
            "embedded_worker": settings.embedded_worker,
            "timestamp": int(time.time()),
        }

    return app


app = create_app()

"""Composition root: builds the FastAPI app, DB, worker. Handlers stay thin."""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__, ai_ledger, ai_service, analytics, db, labels, ops, services
from .ai_gateway import Gateway, GatewayError, OpenRouterProvider
from .ai_routes import make_ai_router
from .config import Settings
from .ops_routes import make_ops_router
from .routes import make_router
from .worker import Worker

API = "/api/v1"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def error_body(request: Request, code: str, message: str, retry: str = "none") -> dict[str, Any]:
    return {"error": {"code": code, "message": message,
                      "request_id": getattr(request.state, "request_id", "unknown"),
                      "retry": retry}}


def openrouter_status() -> dict[str, str]:
    # Separate capability so the local dashboard starts offline (PRD §11). Key is never exposed.
    return {"status": "ok" if os.environ.get("OPENROUTER_API_KEY") else "no_key"}


def readiness(conn: sqlite3.Connection, settings: Settings, startup_integrity: bool) -> dict[str, Any]:
    version = db.current_version(conn)
    beat = conn.execute("SELECT beat_at FROM worker_heartbeat WHERE id=1").fetchone()
    worker_ok = False
    if beat:
        age = (datetime.now(UTC) - datetime.fromisoformat(beat[0])).total_seconds()
        worker_ok = age < max(10.0, settings.worker_poll_seconds * 5)
    checks = {
        "database": startup_integrity,
        "migrations": version == db.latest_version(),
        "fts5": db.fts5_available(conn),
        "worker": worker_ok or not settings.worker_enabled,
    }
    return {"ready": all(checks.values()), "checks": checks, "schema_version": version,
            "app_version": __version__}


def _release_lock(lock: Path) -> None:
    # uvicorn re-raises SIGTERM after shutdown, so cli's `finally` may not run; do it here.
    try:
        if json.loads(lock.read_text()).get("pid") == os.getpid():
            lock.unlink()
    except (OSError, ValueError):
        pass


def create_app(settings: Settings | None = None, deps: services.Deps | None = None) -> FastAPI:
    settings = settings or Settings()
    deps = deps or services.Deps()
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.migrate(conn, settings.db_path, settings.backup_dir)
    startup_integrity = db.integrity_ok(conn)  # O(db size): once at startup, not per /ready
    if startup_integrity and not ops.fts_consistent(conn):  # a derived index that disagrees with the stored text is rebuilt from it
        ops.rebuild_fts(conn)
        conn.execute("INSERT INTO app_events(kind, detail) VALUES('index_rebuilt', 'sections_fts disagreed with sections at startup')")
    services.seed_starter_boards(conn, deps.now())
    services.backfill_canonical_urls(conn)
    labels.derive_stale(conn)
    services.reextract_stale(conn)  # no-op unless the extractor version changed
    conn.close()  # request handlers and the worker open their own connections
    worker = Worker(settings.db_path, settings.worker_poll_seconds, deps)
    provider = deps.extra.get("ai_provider") or OpenRouterProvider()  # own 90 s chat timeout
    executor = ai_service.Executor(settings.db_path, lambda: Gateway(lambda: db.connect(settings.db_path), provider,
                                                                      deps.now), deps.now)

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        if settings.worker_enabled and startup_integrity:  # no background writes onto a database that failed its checks
            worker.start()
        executor.recover()  # reconcile in-flight charges, resume queued questions from checkpoints
        try:
            yield
        finally:
            executor.shutdown()
            worker.stop()
            _release_lock(settings.lock_path)

    app = FastAPI(title="Job Market Analyst", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(TrustedHostMiddleware,
                       allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.request_id = uuid.uuid4().hex[:12]
        if (request.url.path.startswith(API)
                and request.headers.get("sec-fetch-site") == "cross-site"):
            return JSONResponse(error_body(request, "cross_origin", "Cross-site request refused"),
                                status_code=403)
        if request.method not in SAFE_METHODS and request.url.path.startswith(API):
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            if origin is None or urlparse(origin).netloc != host:
                return JSONResponse(error_body(request, "cross_origin", "Origin not allowed"),
                                    status_code=403)
            if not secrets.compare_digest(request.headers.get("x-jma-token", ""),
                                           settings.launch_token):
                return JSONResponse(error_body(request, "bad_token", "Missing launch token"),
                                    status_code=403)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        # Anti-clickjacking / sniffing: a framed copy of the UI would pass the CSRF guard.
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path == f"{API}/session":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_err(request: Request, exc: StarletteHTTPException):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, f"http_{exc.status_code}", str(exc.detail)),
                            status_code=exc.status_code)

    @app.exception_handler(services.ServiceError)
    async def svc_err(request: Request, exc: services.ServiceError):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, exc.code, exc.message), status_code=exc.status)

    @app.exception_handler(analytics.AnalyticsError)
    async def ana_err(request: Request, exc: analytics.AnalyticsError):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, exc.code, exc.message), status_code=exc.status)

    @app.exception_handler(ai_service.AiError)
    async def ai_err(request: Request, exc: ai_service.AiError):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, exc.code, exc.message), status_code=exc.status)

    @app.exception_handler(ai_ledger.LedgerError)
    async def led_err(request: Request, exc: ai_ledger.LedgerError):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, exc.code, exc.message), status_code=exc.status)

    @app.exception_handler(GatewayError)
    async def gw_err(request: Request, exc: GatewayError):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, exc.kind, exc.message), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def val_err(request: Request, exc: RequestValidationError):  # type: ignore[no-untyped-def]
        fields = ", ".join(".".join(str(p) for p in e["loc"]) for e in exc.errors())
        return JSONResponse(error_body(request, "validation", f"Invalid field(s): {fields}"),
                            status_code=422)

    @app.exception_handler(ops.OpsError)
    async def ops_err(request: Request, exc: ops.OpsError):  # type: ignore[no-untyped-def]
        return JSONResponse(error_body(request, exc.code, exc.message), status_code=exc.status)

    @app.get(f"{API}/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "pid": os.getpid()}

    @app.get(f"{API}/ready")
    def ready() -> JSONResponse:
        c = db.connect(settings.db_path)
        try:
            r = readiness(c, settings, startup_integrity)
        finally:
            c.close()
        r["capabilities"] = {"openrouter": openrouter_status()}
        return JSONResponse(r, status_code=200 if r["ready"] else 503)

    @app.get(f"{API}/session")
    def session() -> dict[str, str]:
        # Same-origin bootstrap for the SPA; cross-origin pages cannot read this response (no CORS).
        return {"token": settings.launch_token}

    app.include_router(make_router(settings, deps), prefix=API)
    app.include_router(make_ai_router(settings, deps, executor, provider), prefix=API)
    app.include_router(make_ops_router(settings, deps), prefix=API)
    _mount_frontend(app, settings.frontend_dir)
    return app


def _mount_frontend(app: FastAPI, frontend: Path | None) -> None:
    if frontend is None or not (frontend / "index.html").exists():
        return
    index = frontend / "index.html"
    if (frontend / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> FileResponse:
        if path.startswith("api/"):
            raise StarletteHTTPException(404, "Not found")
        candidate = (frontend / path).resolve()
        if path and candidate.is_file() and frontend.resolve() in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(index)  # client-side routes / deep links

"""
main.py — Application entry point.
Responsibilities: .env loading, logging setup, lifespan, app assembly.
All route logic lives in routes/.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.sessions import SessionMiddleware

import db
import state
from config import AppConfig, load_config
from routes.api import router as api_router
from routes.auth import router as auth_router
from routes.generate import router as generate_router
from routes.scheduler_routes import router as scheduler_router
from routes.setup import router as setup_router
from routes.landing_pages import router as landing_pages_router
from routes.intelligence import router as intelligence_router
from routes.intelligence_api import router as intelligence_api_router
from routes.wellness_quiz_api import router as wellness_quiz_api_router
from routes.reviews_api import router as reviews_api_router
from routes.seo_growth_api import router as seo_growth_api_router
from routes.social_engine import ROUTERS as social_engine_routers, social_engine_error_handler
from security import AuthMiddleware, RootPathRedirectMiddleware, SecurityHeadersMiddleware, limiter
from services.social_engine.errors import SocialEngineError
from services.system_events import install_logging_handler

# ---------------------------------------------------------------------------
# .env loading — project dir then workspace root
# ---------------------------------------------------------------------------

_here = Path(__file__).parent
for _env_path in [_here / ".env", _here.parent / ".env"]:
    if _env_path.exists():
        load_dotenv(dotenv_path=_env_path, override=False)
        break

# ---------------------------------------------------------------------------
# Config path
# ---------------------------------------------------------------------------

CONFIG_PATH = os.environ.get("APP_CONFIG_PATH", "config.json")
DB_PATH = os.environ.get("DB_PATH", "data/ai_blog_server.db")
ROOT_PATH = str(os.environ.get("ROOT_PATH", "") or "").rstrip("/")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(cfg: AppConfig) -> None:
    log_path = Path(cfg.logging.file_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    level = logging.DEBUG if cfg.server.is_debug else logging.INFO
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.handlers.RotatingFileHandler(
        filename=str(log_path),
        maxBytes=cfg.logging.max_bytes,
        backupCount=cfg.logging.backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(level)

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(formatter)
    stdout_handler.setLevel(level)

    root = logging.getLogger("ai_blog_server")
    root.setLevel(level)
    root.addHandler(file_handler)
    root.addHandler(stdout_handler)

    # Dedicated quality.log — one JSON line per quality check run
    quality_log_path = log_path.parent / "quality.log"
    quality_handler = logging.handlers.RotatingFileHandler(
        filename=str(quality_log_path),
        maxBytes=cfg.logging.max_bytes,
        backupCount=cfg.logging.backup_count,
        encoding="utf-8",
    )
    quality_handler.setFormatter(logging.Formatter("%(message)s"))
    quality_handler.setLevel(logging.INFO)
    quality_logger = logging.getLogger("ai_blog_server.quality")
    quality_logger.setLevel(logging.INFO)
    quality_logger.addHandler(quality_handler)
    quality_logger.propagate = False  # keep quality.log separate from main.log

    if not cfg.server.is_debug:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    state._bootstrap = load_config(CONFIG_PATH)
    setup_logging(state._bootstrap)

    db.set_db_path(DB_PATH)
    await db.init_db()
    from services.landing_page_jobs import fail_interrupted_jobs
    interrupted_jobs = fail_interrupted_jobs()
    interrupted_seo_runs = await db.fail_interrupted_seo_growth_runs()
    interrupted_seo_repairs = await db.fail_interrupted_seo_repair_jobs()
    install_logging_handler()
    state.config = state._bootstrap  # server/logging config from file; all else from DB per-request

    logger = logging.getLogger("ai_blog_server")
    if interrupted_jobs:
        logger.warning(
            "Marked %d interrupted landing-page generation job(s) as failed; "
            "none were retried.",
            interrupted_jobs,
        )
    if interrupted_seo_runs:
        logger.warning(
            "Marked %d interrupted SEO Growth run(s) as failed; none were retried.",
            interrupted_seo_runs,
        )
    if interrupted_seo_repairs:
        logger.warning(
            "Marked %d interrupted SEO repair job(s) as failed; none were retried.",
            interrupted_seo_repairs,
        )
    logger.info(
        "AI Blog Server starting | mode=%s port=%d root_path=%s db=%s",
        state.config.server.mode,
        state.config.server.port,
        ROOT_PATH or "/",
        DB_PATH,
    )
    yield
    logger.info("AI Blog Server shutting down.")


# ---------------------------------------------------------------------------
# App assembly
# ---------------------------------------------------------------------------

app = FastAPI(title="AI Blog Generator", lifespan=lifespan, root_path=ROOT_PATH)


@app.exception_handler(Exception)
async def report_unhandled_exception(request, exc: Exception):
    """Guarantee that otherwise-unhandled backend failures reach System Health."""
    logger = logging.getLogger("ai_blog_server")
    logger.error(
        "Unhandled %s during %s %s: %s",
        type(exc).__name__,
        request.method,
        request.url.path,
        exc,
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={"operation": f"{request.method} {request.url.path}"},
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": f"{type(exc).__name__}: {exc}",
            "system_health": "/api/system-health",
        },
    )

# Rate limiter state
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(SocialEngineError, social_engine_error_handler)

# Middleware — order matters: outermost runs first on request, last on response.
# SessionMiddleware must wrap AuthMiddleware so sessions are available to it.
app.add_middleware(AuthMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ["SESSION_SECRET"],  # no fallback: a known secret lets anyone forge a login
    session_cookie=os.environ.get("SESSION_COOKIE_NAME", "aiblog_session"),
    max_age=60 * 60 * 8,  # 8 hours
    # Set HTTPS_ONLY=true in .env when running behind Caddy (or any TLS proxy)
    https_only=os.environ.get("HTTPS_ONLY", "false").lower() == "true",
    same_site="lax",
)
app.add_middleware(RootPathRedirectMiddleware)

app.include_router(auth_router)
app.include_router(generate_router)
app.include_router(api_router)
app.include_router(setup_router)
app.include_router(scheduler_router)
app.include_router(landing_pages_router)
app.include_router(intelligence_router)
app.include_router(intelligence_api_router)
app.include_router(wellness_quiz_api_router)
app.include_router(reviews_api_router)
app.include_router(seo_growth_api_router)
for _social_engine_router in social_engine_routers:
    app.include_router(_social_engine_router)

_STATIC_DIR = _here / "static"
_STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

_FAVICON = _here / "static" / "favicon.ico"

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    if _FAVICON.exists():
        return FileResponse(_FAVICON, media_type="image/x-icon")
    from fastapi import Response
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cfg = load_config(CONFIG_PATH)
    setup_logging(cfg)
    uvicorn.run(
        "main:app",
        host=cfg.server.host,
        port=cfg.server.port,
        reload=cfg.server.is_debug,
        log_level="debug" if cfg.server.is_debug else "info",
    )

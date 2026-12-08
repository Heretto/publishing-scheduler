"""Publishing Scheduler — FastAPI application built on hop-core."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from hop_core.app_factory import create_hop_app
from hop_core.db import get_session_factory
from hop_core.credentials.builtin import register_builtin_types
from sqlalchemy.orm import Session

from clients.http import close_shared_clients
from db_tuning import apply_sqlite_pragmas
from http_safety import request_id_for, safe_validation_errors
from limiter import setup_limiter
from security_checks import check_settings

# Import models so they register on hop-core's Base before init_db() runs
import models  # noqa: F401

# Offer the Heretto connection type under Credentials; V2 reads its Heretto
# account from it (services/heretto_connection.py).
register_builtin_types("heretto")

from routes import schedules as schedules_router
from routes import jobs as jobs_router
from routes import heretto as heretto_router
from routes import dashboard as dashboard_router
from routes import settings as settings_router
from services import scheduler as sched
from services import status_cache
from services.delivery_poller import DeliveryPollerService
from services.publish_status_poller import PublishStatusPoller
from services.job_executor import recover_interrupted_jobs, run_scheduled_job
from services.retention import prune_old_jobs
from settings import get_settings

logger = logging.getLogger(__name__)

# References to the background tasks, so they are not garbage collected while running.
_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def _forever(name: str, interval_seconds: float, work, first_delay: float = 0.0):
    """Run *work* every *interval_seconds*, for as long as the application lives.

    A failure is logged and the loop carries on. Without that, one transient error ended the
    task for good, with nothing to show for it, and the cache stopped refreshing.
    """
    if first_delay:
        await asyncio.sleep(first_delay)
    while True:
        try:
            await work()
        except Exception:
            logger.exception("Background task %s failed; will retry in %ds", name, interval_seconds)
        await asyncio.sleep(interval_seconds)


async def _prune_old_jobs_once():
    """Prune job history past the retention window (and the deliveries tied to it)."""
    db: Session = get_session_factory()()
    try:
        prune_old_jobs(db, get_settings().job_retention_days)
    finally:
        db.close()


async def _load_status_cache():
    """Populate the document status cache for every Heretto connection.

    Retries each connection up to 3 times with 30 s / 60 s back-off before giving up.
    """
    from services.heretto_connection import all_heretto_connections
    db = get_session_factory()()
    try:
        connections = all_heretto_connections(db)
    except Exception:
        logger.exception("Could not list Heretto connections to load the status cache")
        return
    finally:
        db.close()
    for conn in connections:
        for attempt in range(1, 4):
            try:
                await status_cache.load(conn)
                break
            except Exception as exc:
                logger.warning(
                    "Status cache load for connection %s, attempt %d/3 failed: %s", conn.id, attempt, exc,
                )
                if attempt < 3:
                    await asyncio.sleep(30 * attempt)
        else:
            logger.error("Status cache for connection %s could not be populated after 3 attempts", conn.id)


async def _refresh_status_cache_once():
    """Refresh every connection's status cache; one failing connection does not stop the others."""
    from services.heretto_connection import all_heretto_connections
    db = get_session_factory()()
    try:
        connections = all_heretto_connections(db)
    finally:
        db.close()
    for conn in connections:
        try:
            await status_cache.load(conn)
        except Exception as exc:
            logger.warning("Failed to refresh status cache for connection %s: %s", conn.id, exc)


def _load_schedules():
    """Load all enabled schedules from the DB into APScheduler at startup."""
    from models import Schedule
    SessionLocal = get_session_factory()
    db: Session = SessionLocal()
    try:
        schedules = db.query(Schedule).filter(Schedule.enabled.is_(True)).all()
        count = sched.load_all(schedules, run_scheduled_job)
        logger.info("Scheduler loaded %d active schedule(s)", count)
    finally:
        db.close()


app: FastAPI = create_hop_app(
    settings_factory=get_settings,
    extra_routers=[
        schedules_router.router,
        jobs_router.router,
        heretto_router.router,
        dashboard_router.router,
        settings_router.router,
    ],
    title="Heretto Publishing Scheduler",
    version="2.1.1",
    description="Scheduled publishing jobs for Heretto content, with SSO and multi-tenancy.",
    include_credentials_router=True,
    include_agents_router=False,
)

setup_limiter(app)

_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://api.fontshare.com; "
    "font-src 'self' https://fonts.gstatic.com https://api.fontshare.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'"
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = _CSP
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
    )
    if is_https:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.middleware("http")
async def _request_id(request: Request, call_next):
    request_id = request_id_for(request.headers.get("X-Request-ID"))
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(RequestValidationError)
async def _log_validation_error(request: Request, exc: RequestValidationError):
    errors = safe_validation_errors(exc)
    logger.debug("422 on %s %s: %s", request.method, request.url.path, errors)
    return JSONResponse(status_code=422, content={"detail": errors})


def _hide_api_docs(application: FastAPI) -> None:
    """Remove the interactive docs and the OpenAPI schema, which describe every endpoint."""
    hidden = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
    application.router.routes[:] = [r for r in application.router.routes if getattr(r, "path", None) not in hidden]
    application.openapi_url = None


if str(getattr(get_settings(), "app_env", "")).lower() == "production" and not get_settings().enable_api_docs:
    _hide_api_docs(app)


def _run_migrations():
    """Apply pending Alembic migrations."""
    import os
    from alembic.config import Config
    from alembic import command
    cfg = Config(os.path.join(os.path.dirname(__file__), "alembic.ini"))
    command.upgrade(cfg, "head")
    logger.info("Database migrations up to date")


def _recover_jobs():
    """Fail jobs a previous run of the app was in the middle of submitting."""
    db: Session = get_session_factory()()
    try:
        recover_interrupted_jobs(db)
    except Exception:
        logger.exception("Could not check for interrupted jobs")
        db.rollback()
    finally:
        db.close()


def _auto_seed():
    """Create the initial admin account from ADMIN_EMAIL / ADMIN_PASSWORD env vars.

    Runs only when both vars are set and no superuser exists yet, so it is
    safe to leave in place permanently — it is a no-op after the first run.
    """
    import re
    import uuid as _uuid
    from hop_core.models.user import User
    from hop_core.models.organization import Organization, OrganizationMember
    from hop_core.models.enums import OrganizationRole
    from hop_core.core.security import get_password_hash

    s = get_settings()
    if not s.admin_email or not s.admin_password:
        logger.info(
            "ADMIN_EMAIL / ADMIN_PASSWORD not set — skipping auto-seed. "
            "Run backend/scripts/seed.py to create the first admin account."
        )
        return

    SessionLocal = get_session_factory()
    db = SessionLocal()
    try:
        if db.query(User).filter(User.is_superuser.is_(True)).first():
            logger.debug("Auto-seed: superuser already exists, skipping.")
            return

        password = s.admin_password
        errors = []
        if len(password) < 12:
            errors.append("at least 12 characters")
        if not re.search(r"[A-Z]", password):
            errors.append("at least one uppercase letter")
        if not re.search(r"\d", password):
            errors.append("at least one digit")
        if not re.search(r"[^A-Za-z0-9]", password):
            errors.append("at least one special character")
        if errors:
            logger.error(
                "Auto-seed skipped: ADMIN_PASSWORD does not meet requirements (%s).",
                ", ".join(errors),
            )
            return

        slug = s.single_org_slug or "publishing-scheduler"
        org = db.query(Organization).filter(Organization.slug == slug).first()
        if not org:
            org = Organization(
                id=_uuid.uuid4(),
                name="Publishing Scheduler",
                slug=slug,
                is_active=True,
            )
            db.add(org)
            db.commit()

        admin = User(
            id=_uuid.uuid4(),
            email=s.admin_email,
            password_hash=get_password_hash(password),
            is_active=True,
            is_superuser=True,
            current_organization_id=org.id,
        )
        db.add(admin)
        db.flush()
        db.add(OrganizationMember(
            user_id=admin.id,
            organization_id=org.id,
            role=OrganizationRole.ADMIN,
        ))
        db.commit()
        logger.info("Auto-seed: created admin account <%s>.", s.admin_email)
    except Exception:
        logger.exception("Auto-seed failed — continuing startup.")
        db.rollback()
    finally:
        db.close()


# @app.on_event("startup/shutdown") does not fire when the app is created with
# an explicit lifespan= (Starlette 0.20+, which hop-core uses). Capture the
# hop-core lifespan and wrap it so our startup runs inside it — after
# hop-core's init_db() has completed.
_hop_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _lifespan(app: FastAPI):
    s = get_settings()
    errors, warnings = check_settings(s)
    for warning in warnings:
        logger.warning("Security check: %s", warning)
    if errors:
        for error in errors:
            logger.critical("Security check failed: %s", error)
        raise RuntimeError("Refusing to start with insecure settings: " + "; ".join(errors))

    async with _hop_lifespan(app):
        _run_migrations()
        # After migrations: tuning the connections earlier would have changed how they run.
        if s.sqlite_wal is not None:
            from hop_core.db import get_engine
            apply_sqlite_pragmas(get_engine(), wal=s.sqlite_wal, busy_timeout_ms=s.sqlite_busy_timeout_ms)
        _auto_seed()
        _recover_jobs()
        sched.start()
        _load_schedules()
        _spawn(_forever("prune-job-history", 24 * 60 * 60, _prune_old_jobs_once))
        _spawn(_load_status_cache())
        _spawn(_forever("refresh-status-cache", 60 * 60, _refresh_status_cache_once, first_delay=60 * 60))
        _spawn(PublishStatusPoller().run(get_session_factory()))
        _spawn(DeliveryPollerService().run(get_session_factory()))
        logger.info("Publishing Scheduler started")
        yield
        sched.shutdown(wait=True)
        await close_shared_clients()
        logger.info("Publishing Scheduler shut down")


app.router.lifespan_context = _lifespan


@app.get("/api/health")
def health():
    from hop_core.db import get_engine
    from sqlalchemy import text
    db_ok = False
    try:
        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        logger.warning("Health check database probe failed: %s", exc)
        db_ok = False

    return {
        "status": "ok" if db_ok else "degraded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": {
            "database": "ok" if db_ok else "error",
            "scheduler": {"activeJobs": sched.active_count()},
        },
    }

"""Schedule CRUD routes — org-scoped, auth-protected."""

import json
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from hop_core.core.security import decrypt_credentials, encrypt_credentials
from hop_core.db import get_db

from access import EditorCtx, OrgCtx
from limiter import limiter
from models import DeliveryTarget, Schedule
from services import scheduler as sched
from services.bundle_filename import validate_template
from services.heretto_connection import NoHerettoConnection, get_heretto_connection
from services.job_executor import get_executor, run_scheduled_job, start_run
from services.net_policy import assert_delivery_host
from services.status_exclusions import excluded_documents
from utils import parse_ids
from validation import safe_id, safe_ids, safe_publish_parameters, safe_release_map

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/schedules", tags=["schedules"])

# Shared dependency aliases (OrgCtx: any member; EditorCtx: an admin, see access.py)
DB = Annotated[Session, Depends(get_db)]


# ── Pydantic schemas ───────────────────────────────────────────────────────────

class ScheduleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: str = Field("", max_length=2000)
    cron_expression: str = Field(..., max_length=100)
    scenario_ids: list[str] = Field(..., max_length=20)

    @field_validator("cron_expression", mode="after")
    @classmethod
    def validate_cron(cls, v: str) -> str:
        from apscheduler.triggers.cron import CronTrigger
        try:
            CronTrigger.from_crontab(v)
        except Exception as exc:
            raise ValueError(f"Invalid cron expression: {exc}") from exc
        return v

    @field_validator("scenario_ids", mode="before")
    @classmethod
    def coerce_scenario_ids(cls, v: object) -> list[str]:
        if isinstance(v, list):
            return [str(x) for x in v]
        return v  # type: ignore[return-value]

    @field_validator("scenario_ids", mode="after")
    @classmethod
    def check_scenario_ids(cls, v: list[str]) -> list[str]:
        return safe_ids(v, "scenario id")

    deployment_id: str = Field("", max_length=255)
    document_ids: list[str] = Field([], max_length=500)
    folder_ids: list[str] = Field([], max_length=100)
    document_releases: dict[str, str] = {}
    enabled: bool = True
    branch: str = Field("master", max_length=255)
    locales: list[str] = Field([], max_length=50)
    publish_parameters: list[list[dict]] = Field([], max_length=50)
    required_status: str | None = Field(None, max_length=100)

    @field_validator("document_ids", "folder_ids", mode="after")
    @classmethod
    def check_ids(cls, v: list[str]) -> list[str]:
        return safe_ids(v, "document or folder id")

    @field_validator("locales", mode="after")
    @classmethod
    def check_locales(cls, v: list[str]) -> list[str]:
        return safe_ids(v, "locale", allow_empty=True)   # "" is the source language

    @field_validator("deployment_id", "branch", mode="after")
    @classmethod
    def check_single_id(cls, v: str) -> str:
        return safe_id(v, "deployment or branch id") if v else v

    @field_validator("document_releases", mode="after")
    @classmethod
    def check_releases(cls, v: dict[str, str]) -> dict[str, str]:
        return safe_release_map(v)

    @field_validator("publish_parameters", mode="after")
    @classmethod
    def check_param_set_sizes(cls, v: list[list[dict]]) -> list[list[dict]]:
        for param_set in v:
            if len(param_set) > 100:
                raise ValueError("Each parameter set may contain at most 100 entries")
        return safe_publish_parameters(v)


class ScheduleUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    description: str | None = Field(None, max_length=2000)
    cron_expression: str | None = Field(None, max_length=100)
    scenario_ids: list[str] | None = Field(None, max_length=20)

    @field_validator("cron_expression", mode="after")
    @classmethod
    def validate_cron(cls, v: str | None) -> str | None:
        if v is None:
            return v
        from apscheduler.triggers.cron import CronTrigger
        try:
            CronTrigger.from_crontab(v)
        except Exception as exc:
            raise ValueError(f"Invalid cron expression: {exc}") from exc
        return v

    @field_validator("scenario_ids", mode="before")
    @classmethod
    def coerce_scenario_ids(cls, v: object) -> list[str] | None:
        if isinstance(v, list):
            return [str(x) for x in v]
        return v  # type: ignore[return-value]

    @field_validator("scenario_ids", mode="after")
    @classmethod
    def check_scenario_ids(cls, v: list[str] | None) -> list[str] | None:
        return v if v is None else safe_ids(v, "scenario id")

    deployment_id: str | None = Field(None, max_length=255)
    document_ids: list[str] | None = Field(None, max_length=500)
    folder_ids: list[str] | None = Field(None, max_length=100)
    document_releases: dict[str, str] | None = None
    enabled: bool | None = None
    branch: str | None = Field(None, max_length=255)
    locales: list[str] | None = Field(None, max_length=50)
    publish_parameters: list[list[dict]] | None = Field(None, max_length=50)
    required_status: str | None = Field(None, max_length=100)

    @field_validator("document_ids", "folder_ids", mode="after")
    @classmethod
    def check_ids(cls, v: list[str] | None) -> list[str] | None:
        return v if v is None else safe_ids(v, "document or folder id")

    @field_validator("locales", mode="after")
    @classmethod
    def check_locales(cls, v: list[str] | None) -> list[str] | None:
        return v if v is None else safe_ids(v, "locale", allow_empty=True)

    @field_validator("deployment_id", "branch", mode="after")
    @classmethod
    def check_single_id(cls, v: str | None) -> str | None:
        return safe_id(v, "deployment or branch id") if v else v

    @field_validator("document_releases", mode="after")
    @classmethod
    def check_releases(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        return v if v is None else safe_release_map(v)

    @field_validator("publish_parameters", mode="after")
    @classmethod
    def check_param_set_sizes(cls, v: list[list[dict]] | None) -> list[list[dict]] | None:
        if v is None:
            return v
        for param_set in v:
            if len(param_set) > 100:
                raise ValueError("Each parameter set may contain at most 100 entries")
        return safe_publish_parameters(v)


class ToggleBody(BaseModel):
    enabled: bool


def _fmt(s: Schedule) -> dict:
    return {
        "id": s.id,
        "org_id": s.org_id,
        "name": s.name,
        "description": s.description,
        "cron_expression": s.cron_expression,
        "scenario_ids": parse_ids(s.scenario_id),
        "deployment_id": s.deployment_id,
        "document_ids": json.loads(s.document_ids or "[]"),
        "folder_ids": json.loads(s.folder_ids or "[]"),
        "document_releases": json.loads(s.document_releases or "{}"),
        "enabled": s.enabled,
        "branch": s.branch,
        "locales": parse_ids(s.locale),
        "publish_parameters": json.loads(s.publish_parameters or "[]"),
        "required_status": s.required_status,
        "last_run_at": s.last_run_at.isoformat() + "+00:00" if s.last_run_at else None,
        "last_run_status": s.last_run_status,
        "consecutive_failures": s.consecutive_failures,
        "next_run_time": sched.next_run_time(s.id),
        "created_at": s.created_at.isoformat() + "+00:00" if s.created_at else None,
        "updated_at": s.updated_at.isoformat() + "+00:00" if s.updated_at else None,
    }


def _get_or_404(schedule_id: str, org_id: str, db: Session) -> Schedule:
    s = (
        db.query(Schedule)
        .filter(Schedule.id == schedule_id, Schedule.org_id == str(org_id))
        .first()
    )
    if not s:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return s


# ── routes ─────────────────────────────────────────────────────────────────────

@router.get("/")
def list_schedules(ctx: OrgCtx, db: DB):
    rows = (
        db.query(Schedule)
        .filter(Schedule.org_id == str(ctx.organization_id))
        .order_by(Schedule.created_at.desc())
        .all()
    )
    return [_fmt(r) for r in rows]


@router.get("/{schedule_id}")
def get_schedule(schedule_id: str, ctx: OrgCtx, db: DB):
    return _fmt(_get_or_404(schedule_id, str(ctx.organization_id), db))


async def _reject_excluded_maps(org_id: str, doc_ids: list[str], db: Session) -> None:
    """400 if any chosen map's status is excluded under Settings › Status Value Exclusions."""
    if not doc_ids:
        return
    try:
        conn = get_heretto_connection(org_id, db)
    except NoHerettoConnection:
        return   # can't check without a connection, and runs fail without one anyway
    excluded = await excluded_documents(conn, org_id, db, doc_ids)
    if excluded:
        listed = ", ".join(f"{doc_id} ({status})" for doc_id, status in excluded.items())
        raise HTTPException(
            status_code=400,
            detail=f"These maps have a status excluded in Settings and can't be scheduled: {listed}",
        )


@router.post("/", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_schedule(request: Request, body: ScheduleCreate, ctx: EditorCtx, db: DB):
    org_id = str(ctx.organization_id)
    await _reject_excluded_maps(org_id, body.document_ids, db)
    s = Schedule(
        org_id=org_id,
        name=body.name,
        description=body.description,
        cron_expression=body.cron_expression,
        scenario_id=json.dumps(body.scenario_ids),
        deployment_id=body.deployment_id,
        document_ids=json.dumps(body.document_ids),
        folder_ids=json.dumps(body.folder_ids),
        document_releases=json.dumps(body.document_releases),
        enabled=body.enabled,
        branch=body.branch,
        locale=json.dumps(body.locales),
        publish_parameters=json.dumps(body.publish_parameters),
        required_status=body.required_status,
    )
    db.add(s)
    db.commit()
    db.refresh(s)

    if s.enabled:
        sched.add_schedule(s.id, s.cron_expression, run_scheduled_job)

    logger.info("AUDIT schedule_created id=%s name=%r org=%s", s.id, s.name, org_id)
    return _fmt(s)


@router.put("/{schedule_id}")
@limiter.limit("30/minute")
async def update_schedule(request: Request, schedule_id: str, body: ScheduleUpdate, ctx: EditorCtx, db: DB):
    org_id = str(ctx.organization_id)
    s = _get_or_404(schedule_id, org_id, db)
    if body.document_ids is not None:
        await _reject_excluded_maps(org_id, body.document_ids, db)

    if body.name is not None:
        s.name = body.name
    if body.description is not None:
        s.description = body.description
    if body.cron_expression is not None:
        s.cron_expression = body.cron_expression
    if body.scenario_ids is not None:
        s.scenario_id = json.dumps(body.scenario_ids)
    if body.deployment_id is not None:
        s.deployment_id = body.deployment_id
    if body.document_ids is not None:
        s.document_ids = json.dumps(body.document_ids)
    if body.folder_ids is not None:
        s.folder_ids = json.dumps(body.folder_ids)
    if body.document_releases is not None:
        s.document_releases = json.dumps(body.document_releases)
    if body.enabled is not None:
        if body.enabled and not s.enabled:
            s.consecutive_failures = 0   # a fresh start; otherwise one failure disables it again
        s.enabled = body.enabled
    if body.branch is not None:
        s.branch = body.branch
    if body.locales is not None:
        s.locale = json.dumps(body.locales)
    if body.publish_parameters is not None:
        s.publish_parameters = json.dumps(body.publish_parameters)
    if "required_status" in body.model_fields_set:
        s.required_status = body.required_status

    db.commit()
    db.refresh(s)

    if s.enabled:
        sched.add_schedule(s.id, s.cron_expression, run_scheduled_job)
    else:
        sched.remove_schedule(s.id)

    logger.info("AUDIT schedule_updated id=%s name=%r org=%s", s.id, s.name, org_id)
    return _fmt(s)


@router.delete("/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
def delete_schedule(request: Request, schedule_id: str, ctx: EditorCtx, db: DB):
    org_id = str(ctx.organization_id)
    s = _get_or_404(schedule_id, org_id, db)
    sched.remove_schedule(s.id)
    db.delete(s)
    db.commit()
    logger.info("AUDIT schedule_deleted id=%s name=%r org=%s", schedule_id, s.name, org_id)


@router.patch("/{schedule_id}/toggle")
@limiter.limit("30/minute")
def toggle_schedule(request: Request, schedule_id: str, body: ToggleBody, ctx: EditorCtx, db: DB):
    org_id = str(ctx.organization_id)
    s = _get_or_404(schedule_id, org_id, db)
    if body.enabled and not s.enabled:
        s.consecutive_failures = 0   # a fresh start; otherwise one failure disables it again
    s.enabled = body.enabled
    db.commit()
    db.refresh(s)

    if s.enabled:
        sched.add_schedule(s.id, s.cron_expression, run_scheduled_job)
    else:
        sched.remove_schedule(s.id)

    logger.info("AUDIT schedule_toggled id=%s enabled=%s org=%s", s.id, s.enabled, org_id)
    return _fmt(s)


@router.post("/{schedule_id}/trigger", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("10/minute")
async def trigger_schedule(request: Request, schedule_id: str, ctx: EditorCtx, db: DB):
    """Start a run now. It continues in the background; follow it under Job History.

    The run used to execute inside this request, tying the connection up for as long as the
    submission took and ending in a gateway timeout for anything but a small schedule.
    """
    org_id = str(ctx.organization_id)
    _get_or_404(schedule_id, org_id, db)  # 404 guard
    executor = get_executor()
    if executor.is_running(schedule_id) or executor.has_active_job(db, schedule_id):
        raise HTTPException(status_code=409, detail="A job for this schedule is already running")
    logger.info("AUDIT schedule_triggered id=%s org=%s", schedule_id, org_id)
    start_run(schedule_id, "manual")
    return {"status": "accepted", "schedule_id": schedule_id}


# ── Delivery target sub-resource ──────────────────────────────────────────────
# One optional delivery target per schedule: GET / PUT / DELETE
# PUT is upsert — creates on first call, replaces on subsequent calls.
# Sensitive fields (password, secret_access_key) are masked as "***" in GET
# responses.  Sending "***" back in a PUT preserves the stored value so the
# frontend does not need to re-supply credentials on every edit.

_MASK = "***"


class SFTPTargetBody(BaseModel):
    type: Literal["sftp"]
    host: str = Field(..., min_length=1, max_length=255, pattern=r"^[A-Za-z0-9.:\[\]-]+$")
    port: int = Field(22, ge=1, le=65535)
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=1024)
    remote_path: str = Field("/", max_length=1024)
    host_key: str = Field(..., min_length=1, max_length=4096)
    filename_template: str = Field("", max_length=255)
    named_folder: bool = False
    enabled: bool = True

    @field_validator("filename_template")
    @classmethod
    def _check_template(cls, value: str) -> str:
        return validate_template(value)


class S3TargetBody(BaseModel):
    type: Literal["s3"]
    bucket: str = Field(..., min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$")
    prefix: str = Field("", max_length=1024)
    region: str = Field(..., min_length=2, max_length=32, pattern=r"^[a-z0-9-]+$")
    access_key_id: str = Field(..., min_length=1, max_length=255)
    secret_access_key: str = Field(..., min_length=1, max_length=1024)
    filename_template: str = Field("", max_length=255)
    named_folder: bool = False
    enabled: bool = True

    @field_validator("filename_template")
    @classmethod
    def _check_template(cls, value: str) -> str:
        return validate_template(value)


DeliveryTargetBody = Annotated[
    SFTPTargetBody | S3TargetBody,
    Field(discriminator="type"),
]


def _mask_config(target_type: str, config: dict) -> dict:
    """Return config with sensitive fields replaced by the mask token."""
    masked = dict(config)
    if target_type == "sftp":
        masked["password"] = _MASK
    elif target_type == "s3":
        masked["secret_access_key"] = _MASK
    return masked


def _fmt_target(t: DeliveryTarget) -> dict:
    try:
        config = decrypt_credentials(t.config_encrypted)
    except Exception:
        config = {}
    return {
        "id": t.id,
        "schedule_id": t.schedule_id,
        "type": t.type,
        "config": _mask_config(t.type, config),
        "enabled": t.enabled,
        "created_at": t.created_at.isoformat() + "+00:00" if t.created_at else None,
        "updated_at": t.updated_at.isoformat() + "+00:00" if t.updated_at else None,
    }


@router.get("/{schedule_id}/delivery-target")
def get_delivery_target(schedule_id: str, ctx: OrgCtx, db: DB):
    _get_or_404(schedule_id, str(ctx.organization_id), db)
    target = (
        db.query(DeliveryTarget)
        .filter(DeliveryTarget.schedule_id == schedule_id)
        .first()
    )
    if not target:
        raise HTTPException(status_code=404, detail="No delivery target configured")
    return _fmt_target(target)


@router.put("/{schedule_id}/delivery-target", status_code=status.HTTP_200_OK)
@limiter.limit("20/minute")
def upsert_delivery_target(
    request: Request,
    schedule_id: str,
    body: DeliveryTargetBody,
    ctx: EditorCtx,
    db: DB,
):
    org_id = str(ctx.organization_id)
    _get_or_404(schedule_id, org_id, db)

    existing = (
        db.query(DeliveryTarget)
        .filter(DeliveryTarget.schedule_id == schedule_id)
        .first()
    )

    # Build the config dict from the request body, excluding meta fields.
    new_config = body.model_dump(exclude={"type", "enabled"})

    # If the client sent the mask token back, preserve the stored secret.
    if body.type == "sftp" and new_config.get("password") == _MASK:
        if existing and existing.type == "sftp":
            try:
                old = decrypt_credentials(existing.config_encrypted)
                new_config["password"] = old.get("password", "")
            except Exception:
                pass
        if not new_config.get("password") or new_config["password"] == _MASK:
            raise HTTPException(status_code=422, detail="SFTP password is required")

    if body.type == "s3" and new_config.get("secret_access_key") == _MASK:
        if existing and existing.type == "s3":
            try:
                old = decrypt_credentials(existing.config_encrypted)
                new_config["secret_access_key"] = old.get("secret_access_key", "")
            except Exception:
                pass
        if not new_config.get("secret_access_key") or new_config["secret_access_key"] == _MASK:
            raise HTTPException(status_code=422, detail="S3 secret access key is required")

    # An SFTP host that resolves to a private or loopback address would let a schedule
    # editor probe the network the app runs in.
    if body.type == "sftp":
        try:
            assert_delivery_host(body.host)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"SFTP host not allowed: {exc}")

    # Validate that the SFTP host key can be parsed before storing it.
    if body.type == "sftp":
        from clients.sftp_delivery import _parse_host_key
        try:
            _parse_host_key(new_config["host_key"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid host_key: {exc}")

    encrypted = encrypt_credentials(new_config)

    if existing:
        existing.type = body.type
        existing.config_encrypted = encrypted
        existing.enabled = body.enabled
        db.commit()
        db.refresh(existing)
        logger.info("AUDIT delivery_target_updated schedule=%s type=%s org=%s", schedule_id, body.type, org_id)
        return _fmt_target(existing)

    target = DeliveryTarget(
        schedule_id=schedule_id,
        type=body.type,
        config_encrypted=encrypted,
        enabled=body.enabled,
    )
    db.add(target)
    db.commit()
    db.refresh(target)
    logger.info("AUDIT delivery_target_created schedule=%s type=%s org=%s", schedule_id, body.type, org_id)
    return _fmt_target(target)


@router.delete("/{schedule_id}/delivery-target", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("20/minute")
def delete_delivery_target(request: Request, schedule_id: str, ctx: EditorCtx, db: DB):
    org_id = str(ctx.organization_id)
    _get_or_404(schedule_id, org_id, db)
    target = (
        db.query(DeliveryTarget)
        .filter(DeliveryTarget.schedule_id == schedule_id)
        .first()
    )
    if not target:
        raise HTTPException(status_code=404, detail="No delivery target configured")
    db.delete(target)
    db.commit()
    logger.info("AUDIT delivery_target_deleted schedule=%s org=%s", schedule_id, org_id)

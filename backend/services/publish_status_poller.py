"""Publish status poller — keeps a job "running" until Heretto finishes its publishes.

Heretto accepting a publish request only means the publish was queued, and Heretto works
through its queue with a handful of workers, so a publish can wait a long while before it
even starts. For every job still ``running`` that has submitted publishes, each tick:
  1. Calls GET /files/{fileId}/publishes/{publishId} for each publish that is due a check:
     one that is running (or never checked) every tick, one still queued only every
     ``publish_queued_poll_interval_seconds``. Checking a long queue every few seconds would
     cost hundreds of calls a minute to learn nothing, since only the front of it moves.
  2. Records the Heretto state, result and message on that entry of ``job.publish_jobs``.
  3. Once every publish is DONE, finalises the job: ``completed`` if all succeeded,
     ``failed`` otherwise (see job_executor.finalize_job).
A job is failed, so it cannot stay "running" forever, when a publish has been queued longer
than ``publish_queue_timeout_seconds`` or has been processing longer than
``publish_run_timeout_seconds``. Time spent waiting in Heretto's queue never counts against
the (shorter) processing limit.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from clients.heretto import HerettoClient
from models import JobHistory
from services.heretto_connection import NoHerettoConnection, get_heretto_connection
from services.job_executor import finalize_job
from settings import get_settings

logger = logging.getLogger(__name__)

_DONE = "DONE"
_IN_PROGRESS = "IN_PROGRESS"
# Heretto states in which a publish is waiting for a worker rather than being processed.
_QUEUED_STATES = {"ADDED", "QUEUED", "WAITING"}


@dataclass(frozen=True)
class PollConfig:
    """How patient the poller is, in seconds."""
    queue_timeout: int      # longest a publish may wait in Heretto's queue
    run_timeout: int        # longest a publish may be processing once it has started
    queued_interval: int    # gap between checks of a publish that is still queued

    @classmethod
    def from_settings(cls, s) -> "PollConfig":
        return cls(
            queue_timeout=s.publish_queue_timeout_seconds,
            run_timeout=s.publish_run_timeout_seconds,
            queued_interval=s.publish_queued_poll_interval_seconds,
        )


def _as_utc(dt: datetime) -> datetime:
    # SQLite hands timezone-aware columns back naive; they were stored as UTC.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse(value: str | None) -> datetime | None:
    try:
        return _as_utc(datetime.fromisoformat(value)) if value else None
    except ValueError:
        return None


def _duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _failure_message(entry: dict) -> str:
    name = entry.get("documentName") or entry.get("publishId")
    return f"{name}: {entry.get('message') or 'publish failed in Heretto'}"


def _is_due(entry: dict, last_checked: dict[str, float], now: float, cfg: PollConfig) -> bool:
    """Whether *entry* should be read from Heretto on this tick."""
    state = entry.get("state")
    if state == _DONE:
        return False
    if state in _QUEUED_STATES:
        last = last_checked.get(entry["publishId"])
        return last is None or now - last >= cfg.queued_interval
    return True  # never checked, or running: this is where the news is


async def _refresh_entries(
    client: HerettoClient, entries: list[dict], last_checked: dict[str, float], now: float,
) -> bool:
    """Update each of *entries* from Heretto. Returns True if any entry changed."""
    changed = False
    for entry in entries:
        # Note the attempt even if it fails, so an unwell Heretto is not hammered.
        last_checked[entry["publishId"]] = now
        try:
            status = await client.get_publish_status(entry["fileId"], entry["publishId"])
        except HTTPException as exc:
            if exc.status_code == 404:
                # Heretto no longer knows this publish; waiting will not change that.
                entry.update(state=_DONE, result="FAIL", message="Publish not found in Heretto")
                changed = True
            else:
                logger.warning("Could not read publish %s from Heretto: %s", entry["publishId"], exc.detail)
            continue
        except Exception as exc:  # network blip — try again on a later tick
            logger.warning("Could not read publish %s from Heretto: %s", entry["publishId"], exc)
            continue
        if status["state"] and (status["state"], status["result"]) != (entry.get("state"), entry.get("result")):
            entry.update(state=status["state"], result=status["result"], message=status["message"])
            changed = True
        if entry.get("state") == _IN_PROGRESS and not entry.get("processingSince"):
            # When Heretto started on it; the processing limit runs from here, not from submit.
            entry["processingSince"] = datetime.now(timezone.utc).isoformat()
            changed = True
    return changed


def _overdue(entries: list[dict], job_started: datetime | None, now: datetime, cfg: PollConfig) -> list[str]:
    """Descriptions of the publishes that have waited or run for longer than allowed."""
    late: list[str] = []
    for entry in entries:
        state = entry.get("state")
        if state == _DONE:
            continue
        name = entry.get("documentName") or entry.get("publishId")
        if state == _IN_PROGRESS:
            since = _parse(entry.get("processingSince"))
            if since and (now - since).total_seconds() > cfg.run_timeout:
                late.append(f"{name} (still processing after {_duration(cfg.run_timeout)})")
        elif job_started and (now - job_started).total_seconds() > cfg.queue_timeout:
            late.append(f"{name} (still queued after {_duration(cfg.queue_timeout)})")
    return late


def _forget(entries: list[dict], last_checked: dict[str, float]) -> None:
    for entry in entries:
        last_checked.pop(entry.get("publishId"), None)


async def _process_job(job: JobHistory, db: Session, cfg: PollConfig, last_checked: dict[str, float]) -> None:
    entries: list[dict] = json.loads(job.publish_jobs or "[]")
    if not entries:
        return  # still being submitted by the executor
    schedule = job.schedule
    now_mono = time.monotonic()

    due = [e for e in entries if _is_due(e, last_checked, now_mono, cfg)]
    changed = False
    if due:
        try:
            conn = get_heretto_connection(schedule.org_id, db)
        except NoHerettoConnection as exc:
            logger.warning("Job %s: cannot poll Heretto yet: %s", job.id, exc)
            return
        changed = await _refresh_entries(HerettoClient(conn), due, last_checked, now_mono)
    if changed:
        job.publish_jobs = json.dumps(entries)

    submit_errors = json.loads(job.response_payload or "{}").get("errors", [])
    if all(e.get("state") == _DONE for e in entries):
        problems = list(submit_errors) + [_failure_message(e) for e in entries if e.get("result") != "SUCCESS"]
        finalize_job(job, schedule, db, error="; ".join(problems) or None)
        _forget(entries, last_checked)
        return

    started = _as_utc(job.started_at) if job.started_at else None
    late = _overdue(entries, started, datetime.now(timezone.utc), cfg)
    if late:
        finalize_job(job, schedule, db, error="Timed out waiting for Heretto to finish: " + ", ".join(late))
        _forget(entries, last_checked)
        return

    if changed:
        db.commit()


class PublishStatusPoller:
    """Background service that follows running jobs to their real outcome in Heretto."""

    def __init__(self) -> None:
        # When each publish was last read from Heretto (monotonic seconds). Memory only: after
        # a restart every publish is simply read again once.
        self._last_checked: dict[str, float] = {}

    async def run(self, session_factory) -> None:
        s = get_settings()
        cfg = PollConfig.from_settings(s)
        logger.info(
            "Publish status poller started (interval=%ds, queued check=%ds, queue limit=%s, run limit=%s)",
            s.publish_status_poll_interval_seconds, cfg.queued_interval,
            _duration(cfg.queue_timeout), _duration(cfg.run_timeout),
        )
        while True:
            await asyncio.sleep(s.publish_status_poll_interval_seconds)
            db: Session = session_factory()
            try:
                await self.tick(db, cfg)
            except Exception:
                logger.exception("Publish status poller tick error")
            finally:
                db.close()

    async def tick(self, db: Session, cfg: PollConfig) -> None:
        jobs = db.query(JobHistory).filter(JobHistory.status == "running").all()
        for job in jobs:
            try:
                await _process_job(job, db, cfg, self._last_checked)
            except Exception:
                db.rollback()
                logger.exception("Unhandled error polling job %s", job.id)

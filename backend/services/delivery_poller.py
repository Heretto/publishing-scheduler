"""Delivery poller — probes Heretto for completed publish bundles and delivers them.

For each PendingDelivery row the poller:
  1. Calls GET /files/{fileId}/publishes/{publishId}/assets-all on the Heretto API.
  2. If the job is complete (HTTP 200) it streams the ZIP to a temp file.
  3. Instantiates the correct delivery client (SFTP or S3) and delivers the file.
  4. Updates the row status accordingly.

4xx responses mean the job is not yet done — the row is retried on the next tick.
After delivery_max_poll_attempts the row is marked failed to prevent infinite polling
on a permanently failed Heretto job.
"""

import asyncio
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from clients.heretto_ccms import HerettoCcmsClient
from clients.http import segment
from hop_core.core.security import decrypt_credentials
from models import DeliveryTarget, JobHistory, PendingDelivery, Schedule
from services.bundle_filename import render_bundle_filename, strip_extension, timestamp_values
from services.bundle_repack import repack_bundle
from services.heretto_connection import HerettoConnection, NoHerettoConnection, get_heretto_connection
from services.net_policy import assert_delivery_host
from settings import get_settings

logger = logging.getLogger(__name__)

_UNSAFE_FILENAME_RE = re.compile(r"[^\w\-]")


def _safe_filename(document_name: str, locale: str = "") -> str:
    """Return a filesystem-safe ZIP filename for the given document name.

    A non-source *locale* is part of the name: every locale of a map is published from the
    same source map, so without it their bundles would be delivered under one name.
    """
    stem = _UNSAFE_FILENAME_RE.sub("_", document_name).strip("_") or "bundle"
    if locale and locale != "source":
        stem = f"{stem}_{_UNSAFE_FILENAME_RE.sub('_', locale).strip('_')}"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stem}_{ts}.zip"


async def _download_bundle(
    conn: HerettoConnection, file_id: str, publish_id: str, dest_path: str,
) -> bool:
    """Stream the Heretto bundle ZIP to *dest_path*.

    Returns True if the bundle was available and written successfully.
    Returns False if the job is not yet complete (4xx response).
    Raises on network errors or unexpected 5xx responses.
    """
    url = f"{conn.api_base_url}/files/{segment(file_id)}/publishes/{segment(publish_id)}/assets-all"
    timeout = httpx.Timeout(connect=10.0, read=300.0, write=60.0, pool=5.0)
    limit = get_settings().delivery_max_bundle_bytes

    async with httpx.AsyncClient(
        auth=conn.auth,
        timeout=timeout,
    ) as client:
        async with client.stream("GET", url) as response:
            if response.status_code == 200:
                declared = int(response.headers.get("content-length") or 0)
                if declared > limit:
                    raise ValueError(f"The bundle is {declared} bytes, over the limit of {limit} bytes")
                received = 0
                with open(dest_path, "wb") as fh:
                    async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                        received += len(chunk)
                        if received > limit:
                            raise ValueError(f"The bundle is larger than the limit of {limit} bytes")
                        # Off the event loop: a slow disk would otherwise stall every request.
                        await asyncio.to_thread(fh.write, chunk)
                return True
            if response.status_code in (401, 403):
                # Not "not ready yet": Heretto is refusing the connection's credentials, and
                # waiting an hour for that to change only hides it.
                raise PermissionError(
                    f"Heretto refused the connection's credentials (HTTP {response.status_code}) "
                    "while downloading the bundle"
                )
            if 400 <= response.status_code < 500:
                logger.debug(
                    "Bundle not ready for publish %s (HTTP %d)",
                    publish_id, response.status_code,
                )
                return False
            response.raise_for_status()

    return False  # unreachable; satisfies type checkers


def _make_delivery_client(target: DeliveryTarget):
    """Return the appropriate delivery client for *target*."""
    config = decrypt_credentials(target.config_encrypted)
    if target.type == "sftp":
        from clients.sftp_delivery import SFTPDeliveryClient
        # Checked again at delivery time: the name may resolve somewhere else than when saved.
        assert_delivery_host(config["host"])
        return SFTPDeliveryClient(config)
    if target.type == "s3":
        from clients.s3_delivery import S3DeliveryClient
        return S3DeliveryClient(config)
    raise ValueError(f"Unknown delivery target type: {target.type!r}")


def _publish_entry(job: JobHistory, row: PendingDelivery) -> dict:
    """The job's record of the publish this row delivers, or {} if it has none."""
    return next(
        (e for e in json.loads(job.publish_jobs or "[]") if e.get("publishId") == row.publish_id), {}
    )


async def _delivery_filename(
    row: PendingDelivery, job: JobHistory, schedule: Schedule, target: DeliveryTarget, conn: HerettoConnection,
) -> str:
    """The name the bundle is delivered under.

    Uses the target's ``filename_template`` when it has one; otherwise the original
    ``<document>_<timestamp>.zip``. Raises ValueError for a template that cannot be
    rendered, and lets Heretto lookup errors through so the caller can retry.
    """
    template = (decrypt_credentials(target.config_encrypted).get("filename_template") or "").strip()
    if not template:
        # The default name never depended on the job's publish list, so a list that cannot
        # be read must not stop a delivery: it just goes without the locale.
        try:
            entry = _publish_entry(job, row)
        except (TypeError, ValueError):
            entry = {}
        return _safe_filename(row.document_name or row.publish_id, entry.get("locale") or "")

    entry = _publish_entry(job, row)

    scenario_id = str(entry.get("scenarioId") or "")
    scenario_names = json.loads(job.request_payload or "{}").get("scenarioNames", {})
    values = {
        "document": strip_extension(row.document_name or row.publish_id),
        "schedule": schedule.name,
        "scenario": scenario_names.get(scenario_id, scenario_id),
        "locale": entry.get("locale") or "source",
        "job_id": str(job.id)[:8],
        **timestamp_values(datetime.now(timezone.utc)),
    }
    if "{ditaval}" in template:
        ccms = HerettoCcmsClient(conn)
        names = []
        for file_id in entry.get("ditavalIds", []):
            info = await ccms.get_document_info(file_id)
            names.append(strip_extension(info.get("title") or file_id))
        values["ditaval"] = "_".join(names)
    return render_bundle_filename(template, values)


def _wants_named_folder(target: DeliveryTarget) -> bool:
    """Whether the target asks for files to be placed in a folder named after the bundle."""
    return bool(decrypt_credentials(target.config_encrypted).get("named_folder"))


async def _process_row(row: PendingDelivery, db: Session, max_attempts: int) -> None:
    """Handle one PendingDelivery row in a single poller tick."""
    job: JobHistory | None = row.job_history
    if job is None:
        # The job was removed (history pruning) while this delivery was still waiting.
        row.status = "failed"
        row.error = "The job this delivery belongs to no longer exists"
        db.commit()
        return
    schedule: Schedule = job.schedule
    target: DeliveryTarget | None = schedule.delivery_target

    if not target or not target.enabled:
        row.status = "failed"
        row.error = "No active delivery target on schedule"
        db.commit()
        return

    row.attempts += 1
    row.last_polled_at = datetime.now(timezone.utc)

    if row.attempts >= max_attempts:
        row.status = "failed"
        row.error = f"Exceeded max poll attempts ({max_attempts})"
        db.commit()
        logger.warning(
            "PendingDelivery %s failed: max attempts reached (publish=%s)",
            row.id, row.publish_id,
        )
        return

    try:
        conn = get_heretto_connection(schedule.org_id, db)
    except NoHerettoConnection as exc:
        # Keep polling: the delivery goes through once a connection is added,
        # or fails at max_attempts like any other bundle that never arrives.
        row.error = str(exc)
        db.commit()
        logger.warning("PendingDelivery %s waiting: %s", row.id, exc)
        return

    # Settle the delivered name before downloading anything: a template that cannot be
    # rendered will never work, while a failed DITAVAL lookup is worth retrying.
    try:
        filename = await _delivery_filename(row, job, schedule, target, conn)
    except ValueError as exc:
        row.status = "failed"
        row.error = f"Bundle filename: {exc}"
        db.commit()
        logger.error("PendingDelivery %s failed (publish=%s): %s", row.id, row.publish_id, row.error)
        return
    except Exception as exc:
        row.error = f"Could not work out the bundle filename: {str(exc) or type(exc).__name__}"
        db.commit()
        logger.warning("PendingDelivery %s waiting: %s", row.id, row.error)
        return

    # Create a temp file to stream the bundle into before delivery.
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".zip")
    os.close(tmp_fd)
    repacked_paths: list[str] = []
    try:
        ready = await _download_bundle(conn, row.file_id, row.publish_id, tmp_path)
        if not ready:
            db.commit()  # persist incremented attempt count
            return

        row.status = "delivering"
        db.commit()

        client = _make_delivery_client(target)
        upload_path = tmp_path
        if _wants_named_folder(target):
            repacked_path = tmp_path + ".repacked"
            repacked_paths.append(repacked_path)
            s = get_settings()
            await asyncio.to_thread(
                repack_bundle, tmp_path, repacked_path, re.sub(r"\.zip$", "", filename),
                s.repack_max_uncompressed_bytes, s.repack_max_files,
            )
            upload_path = repacked_path
        await client.deliver(filename, upload_path)

        row.status = "completed"
        row.delivered_at = datetime.now(timezone.utc)
        db.commit()
        logger.info(
            "PendingDelivery %s: delivered publish %s as %s via %s",
            row.id, row.publish_id, filename, target.type,
        )

    except Exception as exc:
        row.status = "failed"
        row.error = str(exc) or type(exc).__name__
        db.commit()
        logger.error(
            "PendingDelivery %s failed (publish=%s): %s",
            row.id, row.publish_id, exc,
        )
    finally:
        for path in (tmp_path, *repacked_paths):
            try:
                os.unlink(path)
            except OSError:
                pass


class DeliveryPollerService:
    """Background service that polls pending bundle deliveries on a fixed interval."""

    async def run(self, session_factory) -> None:
        s = get_settings()
        logger.info(
            "Delivery poller started (interval=%ds, max_attempts=%d)",
            s.delivery_poll_interval_seconds,
            s.delivery_max_poll_attempts,
        )
        while True:
            await asyncio.sleep(s.delivery_poll_interval_seconds)
            db: Session = session_factory()
            try:
                await self._tick(db, s.delivery_max_poll_attempts)
            except Exception:
                logger.exception("Delivery poller tick error")
            finally:
                db.close()

    async def _tick(self, db: Session, max_attempts: int) -> None:
        rows = (
            db.query(PendingDelivery)
            .filter(PendingDelivery.status.in_(["pending", "delivering"]))
            .filter(PendingDelivery.attempts < max_attempts)
            .all()
        )
        if not rows:
            return
        logger.debug("Delivery poller: checking %d pending row(s)", len(rows))
        for row in rows:
            try:
                await _process_row(row, db, max_attempts)
            except Exception:
                logger.exception("Unhandled error processing PendingDelivery %s", row.id)

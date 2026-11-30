"""Job executor — runs Heretto publishing jobs for all scenario × locale combos."""

import asyncio
import json
import logging
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from clients.heretto import HerettoClient
from clients.heretto_ccms import HerettoCcmsClient
from models import JobHistory, Schedule
from services.bundle_filename import ditaval_ids_from_params
from services.heretto_connection import NoHerettoConnection, get_heretto_connection
from services.status_exclusions import excluded_documents
from settings import get_settings
from utils import parse_ids

logger = logging.getLogger(__name__)


async def _retry(coro_fn, max_attempts: int, initial_delay_ms: int, max_delay_ms: int, multiplier: float):
    delay = initial_delay_ms / 1000
    for attempt in range(1, max_attempts + 1):
        try:
            return await coro_fn()
        except Exception as exc:
            if attempt == max_attempts:
                raise
            logger.warning("Retrying after error (attempt %d/%d): %s", attempt, max_attempts, exc)
            await asyncio.sleep(min(delay, max_delay_ms / 1000))
            delay *= multiplier


class JobExecutorService:
    """Executes all scenario × locale publish combinations for a schedule."""

    def __init__(self):
        self._running: set[str] = set()

    def is_running(self, schedule_id: str) -> bool:
        return schedule_id in self._running

    def running_count(self) -> int:
        return len(self._running)

    async def _resolve_source_docs(
        self, ccms: HerettoCcmsClient, source_doc_ids: list[str], folder_ids: list[str]
    ) -> list[str]:
        """Append DITA maps found in each folder, deduplicate, return merged list."""
        if folder_ids:
            try:
                for folder_id in folder_ids:
                    maps = await ccms.get_ditamaps_in_folder(folder_id)
                    source_doc_ids.extend(m["id"] for m in maps)
            except (httpx.HTTPError, httpx.TransportError, KeyError, TypeError) as exc:
                logger.warning("Could not resolve folder IDs to DITA maps: %s", exc)
        return list(dict.fromkeys(source_doc_ids))  # deduplicate, preserve order

    async def _fetch_name_maps(
        self,
        client: HerettoClient,
        ccms: HerettoCcmsClient,
        scenario_ids: list[str],
        source_doc_ids: list[str],
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Best-effort fetch of scenario and document names for payload enrichment.
        Returns (scenario_name_map, document_name_map). Never raises."""
        scenario_name_map: dict[str, str] = {}
        document_name_map: dict[str, str] = {}
        try:
            all_scenarios = await client.get_scenarios()
            scenario_name_map = {s["id"]: s["name"] for s in all_scenarios}
        except (httpx.HTTPError, httpx.TransportError) as exc:
            logger.debug("Could not fetch scenario names for enrichment: %s", exc)
        if source_doc_ids:
            try:
                for doc_id in source_doc_ids:
                    info = await ccms.get_document_info(doc_id)
                    if info.get("title"):
                        document_name_map[doc_id] = info["title"]
            except (httpx.HTTPError, httpx.TransportError, KeyError) as exc:
                logger.debug("Could not fetch document names for enrichment: %s", exc)
        return scenario_name_map, document_name_map

    async def _build_locale_doc_map(
        self, ccms: HerettoCcmsClient, source_doc_ids: list[str], locales_list: list[str]
    ) -> dict[str, list[str]]:
        """Build {locale: [doc_ids]} mapping via CCMS locale resolution.
        The "" key always present for source-language documents."""
        locale_doc_map: dict[str, list[str]] = {"": source_doc_ids}
        non_source = [l for l in locales_list if l]
        if non_source and source_doc_ids:
            for locale in non_source:
                resolved: list[str] = []
                for doc_id in source_doc_ids:
                    doc_locales = await ccms.get_document_locales(doc_id)
                    lmap = {lc["code"]: lc["uuid"] for lc in doc_locales}
                    resolved.append(lmap.get(locale, doc_id))
                locale_doc_map[locale] = resolved
        return locale_doc_map

    def _apply_release_pinning(
        self,
        locale_doc_map: dict[str, list[str]],
        document_releases: dict[str, str],
    ) -> dict[str, list[str]]:
        """Swap any map ID that has a pinned release. Returns updated map."""
        if not document_releases:
            return locale_doc_map
        return {
            locale: [document_releases.get(did, did) for did in doc_ids]
            for locale, doc_ids in locale_doc_map.items()
        }

    async def execute(
        self,
        schedule_id: str,
        db: Session,
        trigger_type: str = "scheduled",
    ) -> dict:
        if schedule_id in self._running:
            raise RuntimeError(f"Job for schedule {schedule_id} is already running")

        schedule: Schedule | None = db.query(Schedule).filter(Schedule.id == schedule_id).first()
        if not schedule:
            raise ValueError(f"Schedule {schedule_id} not found")

        self._running.add(schedule_id)
        # Clear the flag however the run ends; an exception before the job record
        # exists (e.g. a failed status lookup) used to leave it set until restart.
        try:
            return await self._run(schedule, schedule_id, db, trigger_type)
        finally:
            self._running.discard(schedule_id)

    async def _run(
        self,
        schedule: Schedule,
        schedule_id: str,
        db: Session,
        trigger_type: str,
    ) -> dict:
        s = get_settings()

        try:
            conn = get_heretto_connection(schedule.org_id, db)
        except NoHerettoConnection as exc:
            return self._fail_without_connection(schedule, schedule_id, db, trigger_type, str(exc))
        client = HerettoClient(conn)
        ccms = HerettoCcmsClient(conn)

        source_doc_ids: list[str] = json.loads(schedule.document_ids or "[]")
        folder_ids: list[str] = json.loads(getattr(schedule, "folder_ids", None) or "[]")
        raw_params = json.loads(schedule.publish_parameters or "[]")
        # Backward compat: old format is list[dict]; new format is list[list[dict]].
        # In the new format raw_params[0] is always a list; in old format it is a dict.
        if raw_params and not isinstance(raw_params[0], list):
            params_list: list[list[dict]] = [raw_params]
        else:
            params_list = raw_params or [[]]
        scenario_ids = parse_ids(schedule.scenario_id)
        locales_list = parse_ids(getattr(schedule, "locale", "") or "")

        # Treat empty locales as source-only
        if not locales_list:
            locales_list = [""]

        source_doc_ids = await self._resolve_source_docs(ccms, source_doc_ids, folder_ids)

        # Maps whose status the organization excludes are never published — including
        # ones found in folders, and ones whose status changed after the schedule was saved.
        excluded = await excluded_documents(conn, schedule.org_id, db, source_doc_ids)
        if excluded:
            logger.info(
                "Status exclusions: skipping %d/%d docs for schedule=%s: %s",
                len(excluded), len(source_doc_ids), schedule_id, excluded,
            )
            source_doc_ids = [d for d in source_doc_ids if d not in excluded]
            if not source_doc_ids:
                statuses = ", ".join(sorted(set(excluded.values())))
                return self._skip(
                    schedule, schedule_id, db, trigger_type,
                    f"Every document has an excluded status ({statuses})", {"excludedDocuments": excluded},
                )

        required_status = getattr(schedule, "required_status", None)
        if required_status and source_doc_ids:
            from services import status_cache as _sc
            qualified = []
            for doc_id in source_doc_ids:
                cached = _sc.get(conn.id, doc_id)
                doc_status = cached if cached is not None else await ccms.get_document_status(doc_id)
                if doc_status == required_status:
                    qualified.append(doc_id)
            skipped = len(source_doc_ids) - len(qualified)
            if skipped:
                logger.info(
                    "Status filter: %d/%d docs qualify (status=%r, skipped=%d) for schedule=%s",
                    len(qualified), len(source_doc_ids), required_status, skipped, schedule_id,
                )
            if not qualified:
                return self._skip(
                    schedule, schedule_id, db, trigger_type,
                    f"No documents have required status '{required_status}'",
                    {"excludedDocuments": excluded} if excluded else {},
                )
            source_doc_ids = qualified

        scenario_name_map, document_name_map = await self._fetch_name_maps(client, ccms, scenario_ids, source_doc_ids)
        locale_doc_map = await self._build_locale_doc_map(ccms, source_doc_ids, locales_list)

        document_releases: dict[str, str] = json.loads(
            getattr(schedule, "document_releases", None) or "{}"
        )
        locale_doc_map = self._apply_release_pinning(locale_doc_map, document_releases)

        combos = [
            (sid, loc, params)
            for sid in scenario_ids
            for loc in locales_list
            for params in params_list
        ]
        request_payload = {
            "scenarios": scenario_ids,
            "locales": locales_list,
            "documentIds": source_doc_ids,
            "documentReleases": document_releases,
            "parameterSets": params_list,
            "scenarioNames": scenario_name_map,
            "documentNames": document_name_map,
        }
        if excluded:
            request_payload["excludedDocuments"] = excluded

        job = JobHistory(
            schedule_id=schedule_id,
            trigger_type=trigger_type,
            status="running",
            request_payload=json.dumps(request_payload),
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        all_results: list[dict] = []
        errors: list[str] = []
        deadline = asyncio.get_running_loop().time() + s.job_timeout_seconds

        try:
            for scenario_id, locale, params in combos:
                if asyncio.get_running_loop().time() > deadline:
                    errors.append(f"Job timed out after {s.job_timeout_seconds}s")
                    logger.error("Job %s timed out (schedule=%s)", job.id, schedule_id)
                    break
                doc_ids = locale_doc_map.get(locale, source_doc_ids)
                label = f"scenario={scenario_id}, locale={locale or 'source'}"
                try:
                    results = await _retry(
                        _make_publish_fn(
                            client, scenario_id, schedule.deployment_id, doc_ids, params
                        ),
                        max_attempts=s.retry_max_attempts,
                        initial_delay_ms=s.retry_initial_delay_ms,
                        max_delay_ms=s.retry_max_delay_ms,
                        multiplier=s.retry_backoff_multiplier,
                    )
                    for r in results:
                        r["_scenario"] = scenario_id
                        r["_locale"] = locale or "source"
                        r["_ditaval_ids"] = ditaval_ids_from_params(params)
                    all_results.extend(results)
                    logger.info("Published %s", label)
                except Exception as exc:
                    err = f"{label}: {exc}"
                    errors.append(err)
                    logger.error("Publish failed — %s", err)

            if errors and not all_results:
                raise RuntimeError("; ".join(errors))

            job.heretto_job_id = ",".join(r["id"] for r in all_results if r.get("id"))
            job.response_payload = json.dumps({"results": all_results, "errors": errors})

            # Heretto accepting the publish only means it was queued. The job stays
            # "running" until the publish status poller sees every publish finish.
            publish_jobs_data = [
                {
                    "fileId": r["fileId"],
                    "publishId": r["id"],
                    "documentName": document_name_map.get(r["fileId"], r["fileId"]),
                    # What a delivery filename template needs to know about this publish.
                    "scenarioId": r.get("_scenario"),
                    "locale": r.get("_locale"),
                    "ditavalIds": r.get("_ditaval_ids", []),
                    "state": "SUBMITTED",
                    "result": None,
                    "message": "",
                }
                for r in all_results
                if r.get("id") and r.get("fileId")
            ]
            job.publish_jobs = json.dumps(publish_jobs_data)

            schedule.last_run_at = datetime.now(timezone.utc)
            if publish_jobs_data:
                schedule.last_run_status = "running"
                db.commit()
                logger.info(
                    "Job %s: submitted %d publish(es), waiting on Heretto (schedule=%s)",
                    job.id, len(publish_jobs_data), schedule_id,
                )
                return self._format_job(job)

            # Nothing to wait on (Heretto returned no publish ids).
            finalize_job(job, schedule, db, error="; ".join(errors) or None)
            return self._format_job(job)

        except Exception as exc:
            finalize_job(job, schedule, db, error=str(exc))
            return self._format_job(job)

    def _skip(
        self, schedule: Schedule, schedule_id: str, db: Session, trigger_type: str,
        reason: str, extra: dict | None = None,
    ) -> dict:
        """Record a run that published nothing because no document qualified."""
        now = datetime.now(timezone.utc)
        job = JobHistory(
            schedule_id=schedule_id,
            trigger_type=trigger_type,
            status="skipped",
            request_payload=json.dumps({"reason": reason, **(extra or {})}),
            response_payload="{}",
            completed_at=now,
        )
        db.add(job)
        schedule.last_run_at = now
        schedule.last_run_status = "skipped"
        db.commit()
        db.refresh(job)
        logger.info("Job skipped (schedule=%s): %s", schedule_id, reason)
        return self._format_job(job)

    def _fail_without_connection(
        self, schedule: Schedule, schedule_id: str, db: Session, trigger_type: str, message: str,
    ) -> dict:
        """Record a failed run when the organization has no Heretto connection.

        Not counted toward consecutive failures: nothing was published, and the
        schedule works again as soon as a connection is added.
        """
        now = datetime.now(timezone.utc)
        job = JobHistory(
            schedule_id=schedule_id,
            trigger_type=trigger_type,
            status="failed",
            request_payload="{}",
            response_payload="{}",
            error=message,
            completed_at=now,
        )
        db.add(job)
        schedule.last_run_at = now
        schedule.last_run_status = "failed"
        db.commit()
        db.refresh(job)
        logger.error("Job not run (schedule=%s): %s", schedule_id, message)
        return self._format_job(job)

    @staticmethod
    def _format_job(job: JobHistory) -> dict:
        return {
            "id": job.id,
            "schedule_id": job.schedule_id,
            "status": job.status,
            "trigger_type": job.trigger_type,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "heretto_job_id": job.heretto_job_id,
            "request_payload": json.loads(job.request_payload or "{}"),
            "response_payload": json.loads(job.response_payload or "{}"),
            "error": job.error,
        }


def finalize_job(job: JobHistory, schedule: Schedule, db: Session, error: str | None = None) -> None:
    """Move a job to its final state: ``failed`` when *error* is set, else ``completed``.

    Shared by the executor (submission failed, or nothing to wait for) and the
    publish status poller (every publish in Heretto is DONE). Owns the schedule
    bookkeeping, the auto-disable rule and the creation of bundle deliveries, so
    those only ever happen once the real outcome is known.
    """
    s = get_settings()
    now = datetime.now(timezone.utc)
    job.status = "failed" if error else "completed"
    job.completed_at = now
    job.error = error
    schedule.last_run_at = now
    schedule.last_run_status = job.status

    if error:
        schedule.consecutive_failures = (schedule.consecutive_failures or 0) + 1
        if schedule.consecutive_failures >= s.scheduler_max_consecutive_failures:
            schedule.enabled = False
            logger.error(
                "Auto-disabling schedule %s after %d consecutive failures",
                schedule.id, schedule.consecutive_failures,
            )
    else:
        schedule.consecutive_failures = 0
        _create_pending_deliveries(schedule, job, json.loads(job.publish_jobs or "[]"), db)

    db.commit()
    logger.log(
        logging.ERROR if error else logging.INFO,
        "Job %s: %s (schedule=%s)%s", job.id, job.status, schedule.id, f": {error}" if error else "",
    )


def _create_pending_deliveries(
    schedule,
    job,
    publish_jobs_data: list[dict],
    db,
) -> None:
    """Create PendingDelivery rows if the schedule has an active delivery target."""
    from models import PendingDelivery
    target = schedule.delivery_target
    if not target or not target.enabled or not publish_jobs_data:
        return
    for pj in publish_jobs_data:
        db.add(PendingDelivery(
            job_history_id=job.id,
            file_id=pj["fileId"],
            publish_id=pj["publishId"],
            document_name=pj["documentName"],
            status="pending",
        ))
    logger.info(
        "Created %d pending delivery row(s) for job %s (target type=%s)",
        len(publish_jobs_data), job.id, target.type,
    )


def _make_publish_fn(client: HerettoClient, scenario_id: str, deployment_id: str,
                     doc_ids: list[str], params: list[dict]):
    """Return a zero-arg coroutine factory for use with _retry (avoids closure pitfalls)."""
    async def _fn():
        return await client.trigger_publishing_job(
            scenario_id=scenario_id,
            deployment_id=deployment_id,
            document_ids=doc_ids,
            parameters=params,
        )
    return _fn

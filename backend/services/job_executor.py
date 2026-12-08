"""Job executor — runs Heretto publishing jobs for all scenario × locale combos."""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from clients.heretto import HerettoClient, is_permanent_failure
from clients.heretto_ccms import HerettoCcmsClient
from models import JobHistory, Schedule
from services.bundle_filename import ditaval_ids_from_params
from services.heretto_connection import NoHerettoConnection, get_heretto_connection
from services.status_exclusions import document_statuses, excluded_documents_for, excluded_values
from settings import get_settings
from utils import parse_ids

logger = logging.getLogger(__name__)

# Lookups against Heretto made while preparing a run (names, translations, statuses).
_LOOKUP_CONCURRENCY = 5
# Warnings kept on a job; a schedule with hundreds of untranslated maps must not bloat it.
_MAX_WARNINGS = 50


class _SkipRun(Exception):
    """Raised while preparing a run that has nothing to publish."""

    def __init__(self, reason: str, extra: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.extra = extra or {}


@dataclass
class _Prepared:
    source_doc_ids: list[str]
    excluded: dict[str, str]
    scenario_name_map: dict[str, str]
    document_name_map: dict[str, str]
    locale_doc_map: dict[str, list[str]]
    warnings: list[str] = field(default_factory=list)


async def _retry(coro_fn, max_attempts: int, initial_delay_ms: int, max_delay_ms: int, multiplier: float):
    delay = initial_delay_ms / 1000
    for attempt in range(1, max_attempts + 1):
        try:
            return await coro_fn()
        except Exception as exc:
            # Asking again cannot fix a request Heretto has rejected (bad id, no access, gone).
            if attempt == max_attempts or is_permanent_failure(exc):
                raise
            logger.warning("Retrying after error (attempt %d/%d): %s", attempt, max_attempts, exc)
            await asyncio.sleep(min(delay, max_delay_ms / 1000))
            delay *= multiplier


class JobExecutorService:
    """Executes all scenario × locale publish combinations for a schedule."""

    def __init__(self):
        self._running: set[str] = set()
        self._slots: asyncio.Semaphore | None = None

    def _slot_semaphore(self) -> asyncio.Semaphore:
        """Limits how many schedule runs prepare and submit at the same time.

        Every active run holds a database connection (briefly) and makes a stream of Heretto
        calls; letting all of a day's schedules fire at once exhausts both.
        """
        if self._slots is None:
            self._slots = asyncio.Semaphore(max(1, int(get_settings().max_concurrent_runs)))
        return self._slots

    def is_running(self, schedule_id: str) -> bool:
        return schedule_id in self._running

    @staticmethod
    def has_active_job(db: Session, schedule_id: str) -> bool:
        """Whether a previous run of this schedule is still going in Heretto.

        The in-memory ``_running`` set only covers submission; a job then waits in Heretto's
        queue, possibly for hours, and survives a restart. Only the database knows about that.
        """
        return (
            db.query(JobHistory.id)
            .filter(JobHistory.schedule_id == schedule_id, JobHistory.status == "running")
            .first()
        ) is not None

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

        Returns (scenario_name_map, document_name_map). Never raises: a map that can't be
        read just keeps its id as its name, and its publish then reports the real problem.
        """
        scenario_name_map: dict[str, str] = {}
        document_name_map: dict[str, str] = {}
        try:
            all_scenarios = await client.get_scenarios()
            scenario_name_map = {s["id"]: s["name"] for s in all_scenarios}
        except Exception as exc:
            logger.debug("Could not fetch scenario names for enrichment: %s", exc)

        gate = asyncio.Semaphore(_LOOKUP_CONCURRENCY)

        async def one(doc_id: str) -> tuple[str, str | None]:
            async with gate:
                try:
                    info = await ccms.get_document_info(doc_id)
                    return doc_id, info.get("title") or None
                except Exception as exc:
                    logger.debug("Could not read the name of %s: %s", doc_id, exc)
                    return doc_id, None

        for doc_id, title in await asyncio.gather(*(one(d) for d in source_doc_ids)):
            if title:
                document_name_map[doc_id] = title
        return scenario_name_map, document_name_map

    async def _build_locale_doc_map(
        self,
        ccms: HerettoCcmsClient,
        source_doc_ids: list[str],
        locales_list: list[str],
        names: dict[str, str],
    ) -> tuple[dict[str, list[str]], list[str]]:
        """Build {locale: [doc_ids]} plus any warnings.

        The "" key is always present. Every locale maps to the source map ids: a locale is
        published from the source map with a ``locale`` parameter, not from the translated
        map's own UUID. The CCMS lookup only finds maps with no translation in a locale;
        those are reported as a warning so it is never silent.
        """
        locale_doc_map: dict[str, list[str]] = {"": source_doc_ids}
        warnings: list[str] = []
        non_source = [l for l in locales_list if l]
        if not (non_source and source_doc_ids):
            return locale_doc_map, warnings

        gate = asyncio.Semaphore(_LOOKUP_CONCURRENCY)

        async def locales_of(doc_id: str):
            async with gate:
                try:
                    return doc_id, await ccms.get_document_locales(doc_id), None
                except Exception as exc:
                    logger.warning("Could not read the translations of %s: %s", doc_id, exc)
                    return doc_id, [], exc

        found = {d: (locs, err) for d, locs, err in await asyncio.gather(*(locales_of(d) for d in source_doc_ids))}
        for locale in non_source:
            resolved: list[str] = []
            for doc_id in source_doc_ids:
                locs, err = found[doc_id]
                lmap = {lc["code"]: lc["uuid"] for lc in locs}
                # Heretto publishes a locale from the source map with a `locale` parameter
                # (what its own UI sends). The translated map's UUID from `lang_*` is not a
                # publishable resource: /files/{uuid}/publishes answers "Cannot locate
                # resource version". So the source id is used either way.
                resolved.append(doc_id)
                if locale not in lmap:
                    if err:
                        warnings.append(
                            f"{names.get(doc_id, doc_id)}: its translations could not be read, "
                            f"so {locale} could not be checked; published with locale {locale} anyway"
                        )
                    else:
                        warnings.append(
                            f"{names.get(doc_id, doc_id)}: it has no {locale} translation; "
                            f"the source map is published as {locale}"
                        )
            locale_doc_map[locale] = resolved
        return locale_doc_map, warnings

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

        # Taken before anything is awaited, so a second request for the same schedule is
        # refused straight away even while this one is still waiting for a free slot.
        self._running.add(schedule_id)
        try:
            async with self._slot_semaphore():
                return await self._execute(schedule_id, db, trigger_type)
        finally:
            self._running.discard(schedule_id)

    async def _execute(self, schedule_id: str, db: Session, trigger_type: str) -> dict:
        schedule: Schedule | None = db.query(Schedule).filter(Schedule.id == schedule_id).first()
        if not schedule:
            raise ValueError(f"Schedule {schedule_id} not found")

        if self.has_active_job(db, schedule_id):
            reason = "The previous run of this schedule is still in progress in Heretto"
            if trigger_type == "manual":
                raise RuntimeError(reason)
            return self._skip(schedule, schedule_id, db, trigger_type, reason, update_schedule=False)

        return await self._run(schedule, schedule_id, db, trigger_type)

    async def _prepare(
        self,
        conn,
        client: HerettoClient,
        ccms: HerettoCcmsClient,
        *,
        schedule_id: str,
        source_doc_ids: list[str],
        folder_ids: list[str],
        scenario_ids: list[str],
        locales_list: list[str],
        excluded_set: set[str],
        required_status: str | None,
    ) -> _Prepared:
        """Everything a run needs from Heretto before it can submit. Raises _SkipRun if empty.

        None of this touches the database, so the run holds no connection while it waits.
        """
        s = get_settings()
        max_age = s.status_check_max_age_seconds

        source_doc_ids = await self._resolve_source_docs(ccms, source_doc_ids, folder_ids)

        # Maps whose status the organization excludes are never published, including ones
        # found in folders and ones whose status changed after the schedule was saved. The
        # check reads recent statuses, and treats an unreadable one as excluded.
        excluded = await excluded_documents_for(conn, excluded_set, source_doc_ids, max_age, ccms=ccms)
        if excluded:
            logger.info(
                "Status exclusions: skipping %d/%d docs for schedule=%s: %s",
                len(excluded), len(source_doc_ids), schedule_id, excluded,
            )
            source_doc_ids = [d for d in source_doc_ids if d not in excluded]
            if not source_doc_ids:
                statuses = ", ".join(sorted(set(excluded.values())))
                raise _SkipRun(f"Every document has an excluded status ({statuses})", {"excludedDocuments": excluded})

        if required_status and source_doc_ids:
            statuses = await document_statuses(conn, source_doc_ids, max_age, ccms=ccms)
            # An unreadable status (None) never equals the required one, so it does not qualify.
            qualified = [d for d in source_doc_ids if statuses.get(d) == required_status]
            skipped = len(source_doc_ids) - len(qualified)
            if skipped:
                logger.info(
                    "Status filter: %d/%d docs qualify (status=%r, skipped=%d) for schedule=%s",
                    len(qualified), len(source_doc_ids), required_status, skipped, schedule_id,
                )
            if not qualified:
                raise _SkipRun(
                    f"No documents have required status '{required_status}'",
                    {"excludedDocuments": excluded} if excluded else {},
                )
            source_doc_ids = qualified

        scenario_name_map, document_name_map = await self._fetch_name_maps(client, ccms, scenario_ids, source_doc_ids)
        locale_doc_map, warnings = await self._build_locale_doc_map(
            ccms, source_doc_ids, locales_list, document_name_map,
        )
        return _Prepared(
            source_doc_ids=source_doc_ids,
            excluded=excluded,
            scenario_name_map=scenario_name_map,
            document_name_map=document_name_map,
            locale_doc_map=locale_doc_map,
            warnings=warnings,
        )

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

        # Read everything the run needs from the database up front, then hand the connection
        # back. The preparation below can take minutes of Heretto calls, and a session holds
        # its pooled connection until the transaction ends: with dozens of schedules firing at
        # once that exhausted the pool and starved the API and both pollers.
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
        document_releases: dict[str, str] = json.loads(getattr(schedule, "document_releases", None) or "{}")
        required_status = getattr(schedule, "required_status", None)
        deployment_id = schedule.deployment_id
        excluded_set = excluded_values(schedule.org_id, db)
        db.rollback()

        client = HerettoClient(conn)
        ccms = HerettoCcmsClient(conn)

        try:
            prepared = await asyncio.wait_for(
                self._prepare(
                    conn, client, ccms,
                    schedule_id=schedule_id, source_doc_ids=source_doc_ids, folder_ids=folder_ids,
                    scenario_ids=scenario_ids, locales_list=locales_list,
                    excluded_set=excluded_set, required_status=required_status,
                ),
                timeout=s.job_timeout_seconds,
            )
        except _SkipRun as skip:
            return self._skip(schedule, schedule_id, db, trigger_type, skip.reason, skip.extra)
        except asyncio.TimeoutError:
            return self._fail_before_submit(
                schedule, schedule_id, db, trigger_type,
                f"Preparing the run took longer than {s.job_timeout_seconds}s",
            )
        except Exception as exc:
            logger.exception("Could not prepare run for schedule=%s", schedule_id)
            return self._fail_before_submit(
                schedule, schedule_id, db, trigger_type, f"Could not prepare the run: {exc}",
            )

        source_doc_ids = prepared.source_doc_ids
        document_name_map = prepared.document_name_map
        locale_doc_map = self._apply_release_pinning(prepared.locale_doc_map, document_releases)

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
            "scenarioNames": prepared.scenario_name_map,
            "documentNames": document_name_map,
        }
        if prepared.excluded:
            request_payload["excludedDocuments"] = prepared.excluded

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
        loop = asyncio.get_running_loop()
        deadline = loop.time() + s.job_timeout_seconds
        timed_out = False

        try:
            for scenario_id, locale, params in combos:
                doc_ids = locale_doc_map.get(locale, source_doc_ids)
                ditaval_ids = ditaval_ids_from_params(params)
                publish_params = params
                if locale:
                    publish_params = [p for p in params if p.get("name") != "locale"]
                    publish_params.append({"name": "locale", "value": locale})
                # One map at a time, each retried on its own. Retrying a whole list after a
                # failure part-way through re-submitted the maps that had already gone through.
                for doc_id in doc_ids:
                    if loop.time() > deadline:
                        timed_out = True
                        break
                    label = (
                        f"scenario={scenario_id}, locale={locale or 'source'}, "
                        f"document={document_name_map.get(doc_id, doc_id)}"
                    )
                    try:
                        results = await _retry(
                            _make_publish_fn(client, scenario_id, deployment_id, [doc_id], publish_params),
                            max_attempts=s.retry_max_attempts,
                            initial_delay_ms=s.retry_initial_delay_ms,
                            max_delay_ms=s.retry_max_delay_ms,
                            multiplier=s.retry_backoff_multiplier,
                        )
                        for r in results:
                            r["_scenario"] = scenario_id
                            r["_locale"] = locale or "source"
                            r["_ditaval_ids"] = ditaval_ids
                        all_results.extend(results)
                        logger.info("Published %s", label)
                    except Exception as exc:
                        err = f"{label}: {exc}"
                        errors.append(err)
                        logger.error("Publish failed — %s", err)
                if timed_out:
                    errors.append(f"Job timed out after {s.job_timeout_seconds}s")
                    logger.error("Job %s timed out (schedule=%s)", job.id, schedule_id)
                    break

            if errors and not all_results:
                raise RuntimeError("; ".join(errors))

            job.heretto_job_id = ",".join(r["id"] for r in all_results if r.get("id"))
            warnings = prepared.warnings[:_MAX_WARNINGS]
            if len(prepared.warnings) > _MAX_WARNINGS:
                warnings.append(f"…and {len(prepared.warnings) - _MAX_WARNINGS} more")
            job.response_payload = json.dumps({"results": all_results, "errors": errors, "warnings": warnings})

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
        reason: str, extra: dict | None = None, update_schedule: bool = True,
    ) -> dict:
        """Record a run that published nothing (no document qualified, or one is still going).

        With ``update_schedule=False`` the schedule's last-run fields are left alone, so a
        skipped duplicate does not overwrite the status of the run that is still in progress.
        """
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
        if update_schedule:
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

    def _fail_before_submit(
        self, schedule: Schedule, schedule_id: str, db: Session, trigger_type: str, message: str,
    ) -> dict:
        """Record a run that failed while preparing, before anything was submitted.

        Without this record a scheduled run that hit an error here left no trace but a log
        line. It counts toward the circuit breaker like any other failed run.
        """
        job = JobHistory(
            schedule_id=schedule_id,
            trigger_type=trigger_type,
            status="running",
            request_payload="{}",
            response_payload="{}",
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        finalize_job(job, schedule, db, error=message)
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


# ── one shared executor ──────────────────────────────────────────────────────

_executor: JobExecutorService | None = None


def get_executor() -> JobExecutorService:
    """The single executor for the process.

    The scheduled-run entry point and the schedule routes used to each build their own, so
    their "already running" guards and run limits knew nothing of each other.
    """
    global _executor
    if _executor is None:
        _executor = JobExecutorService()
    return _executor


async def run_job(schedule_id: str, trigger_type: str = "scheduled") -> None:
    """Run a schedule on a database session of its own, logging rather than raising."""
    from hop_core.db import get_session_factory

    db = get_session_factory()()
    try:
        await get_executor().execute(schedule_id, db, trigger_type=trigger_type)
    except RuntimeError as exc:
        logger.warning("Run not started for schedule=%s: %s", schedule_id, exc)
    except Exception:
        logger.exception("Run failed for schedule=%s", schedule_id)
    finally:
        db.close()


async def run_scheduled_job(schedule_id: str) -> None:
    """Entry point APScheduler calls when a schedule's cron fires."""
    await run_job(schedule_id, "scheduled")


_background: set[asyncio.Task] = set()


def start_run(schedule_id: str, trigger_type: str = "manual") -> asyncio.Task:
    """Start a run in the background and keep a reference so it cannot be collected mid-run."""
    task = asyncio.get_running_loop().create_task(run_job(schedule_id, trigger_type))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def recover_interrupted_jobs(db: Session) -> int:
    """Fail jobs left ``running`` with nothing recorded as submitted.

    That is a run the application stopped in the middle of preparing or submitting. Left
    alone it would block the schedule forever (the next run sees it as still in progress).
    Jobs that did record publishes are carried on by the status poller, so they are kept.
    """
    now = datetime.now(timezone.utc)
    recovered = 0
    for job in db.query(JobHistory).filter(JobHistory.status == "running").all():
        if json.loads(job.publish_jobs or "[]"):
            continue
        job.status = "failed"
        job.completed_at = now
        job.error = (
            "Interrupted: the application stopped before this run finished submitting its "
            "publishes. Some may have reached Heretto; check there before running it again."
        )
        if job.schedule is not None and job.schedule.last_run_status == "running":
            job.schedule.last_run_status = "failed"
        recovered += 1
    if recovered:
        db.commit()
        logger.warning("Marked %d interrupted job(s) as failed", recovered)
    return recovered

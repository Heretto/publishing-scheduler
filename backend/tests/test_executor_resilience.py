"""Tests for how a schedule run behaves when Heretto is slow, unreliable or partly broken."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from clients.heretto import HerettoAPIError, is_permanent_failure
from services.job_executor import JobExecutorService, _retry, recover_interrupted_jobs
from tests.test_job_executor import _make_db, _make_schedule


@pytest.fixture
def run(mock_settings, heretto_conn):
    """Run one schedule against fakes. Returns a helper that yields (job_kwargs, result, client, ccms)."""
    def _run(schedule, *, client=None, ccms=None, svc=None, patches=()):
        svc = svc or JobExecutorService()
        db, job = _make_db(schedule)
        client = client or MagicMock()
        if not isinstance(getattr(client, "trigger_publishing_job", None), AsyncMock):
            client.trigger_publishing_job = AsyncMock(
                side_effect=lambda **kw: [{"id": f"pub-{kw['document_ids'][0]}", "fileId": kw["document_ids"][0]}]
            )
        client.get_scenarios = AsyncMock(return_value=[])
        if ccms is None:
            ccms = MagicMock()
            ccms.get_document_info = AsyncMock(return_value={})
            ccms.get_ditamaps_in_folder = AsyncMock(return_value=[])
            ccms.get_document_locales = AsyncMock(return_value=[])
            ccms.get_document_status = AsyncMock(return_value="")

        async def go():
            with patch("services.job_executor.get_heretto_connection", return_value=heretto_conn), \
                 patch("services.job_executor.HerettoClient", return_value=client), \
                 patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
                 patch("services.job_executor.JobHistory") as MockJob:
                MockJob.return_value = job
                result = await svc.execute("sched-1", db)
            return MockJob, job, db, result, svc
        return go(), client, ccms
    return _run


# ── retries ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestPerMapRetries:
    async def test_a_hiccup_on_one_map_does_not_resubmit_the_others(self, run, mock_settings):
        mock_settings.retry_max_attempts = 3
        seen = {}

        async def trigger(**kw):
            doc = kw["document_ids"][0]
            seen[doc] = seen.get(doc, 0) + 1
            if doc == "map-4" and seen[doc] == 1:
                raise HerettoAPIError(502, "Heretto API error (503)", 503)
            return [{"id": f"pub-{doc}", "fileId": doc}]

        client = MagicMock(trigger_publishing_job=AsyncMock(side_effect=trigger))
        schedule = _make_schedule(document_ids=json.dumps([f"map-{i}" for i in range(1, 7)]))
        go, *_ = run(schedule, client=client)
        await go
        assert seen == {"map-1": 1, "map-2": 1, "map-3": 1, "map-4": 2, "map-5": 1, "map-6": 1}

    async def test_one_failing_map_does_not_stop_the_rest(self, run, mock_settings):
        async def trigger(**kw):
            doc = kw["document_ids"][0]
            if doc == "bad":
                raise HerettoAPIError(404, "Heretto API: resource not found", 404)
            return [{"id": f"pub-{doc}", "fileId": doc}]

        client = MagicMock(trigger_publishing_job=AsyncMock(side_effect=trigger))
        schedule = _make_schedule(document_ids='["good-1", "bad", "good-2"]')
        go, *_ = run(schedule, client=client)
        MockJob, job, db, result, svc = await go
        payload = json.loads(job.response_payload)
        assert [r["fileId"] for r in payload["results"]] == ["good-1", "good-2"]
        assert len(payload["errors"]) == 1 and "bad" in payload["errors"][0]
        assert len(json.loads(job.publish_jobs)) == 2          # the good ones are tracked

    async def test_a_rejected_request_is_not_retried(self):
        calls = []

        async def fn():
            calls.append(1)
            raise HerettoAPIError(404, "Heretto API: resource not found", 404)

        with pytest.raises(HerettoAPIError):
            await _retry(fn, max_attempts=3, initial_delay_ms=0, max_delay_ms=0, multiplier=1.0)
        assert len(calls) == 1

    async def test_a_temporary_failure_is_retried(self):
        calls = []

        async def fn():
            calls.append(1)
            if len(calls) < 3:
                raise HerettoAPIError(502, "Heretto API error (503)", 503)
            return "ok"

        assert await _retry(fn, max_attempts=3, initial_delay_ms=0, max_delay_ms=0, multiplier=1.0) == "ok"



def test_permanent_and_temporary_statuses():
    assert is_permanent_failure(HerettoAPIError(404, "x", 404))
    assert is_permanent_failure(HerettoAPIError(502, "x", 403))
    assert not is_permanent_failure(HerettoAPIError(502, "x", 503))
    assert not is_permanent_failure(HerettoAPIError(502, "x", 429))
    assert not is_permanent_failure(RuntimeError("timeout"))


# ── an unreadable map must not abort the run ────────────────────────────────

@pytest.mark.asyncio
class TestUnreadableMaps:
    async def test_a_deleted_map_does_not_stop_the_run_or_hide_it(self, run):
        ccms = MagicMock()
        ccms.get_document_info = AsyncMock(
            side_effect=lambda d: {"title": "Good"} if d == "good" else (_ for _ in ()).throw(
                HerettoAPIError(404, "Heretto API: resource not found", 404))
        )
        ccms.get_ditamaps_in_folder = AsyncMock(return_value=[])
        ccms.get_document_locales = AsyncMock(return_value=[])
        ccms.get_document_status = AsyncMock(return_value="")
        schedule = _make_schedule(document_ids='["good", "deleted"]')
        go, client, _ = run(schedule, ccms=ccms)
        MockJob, job, db, result, svc = await go
        assert MockJob.called                                   # a job record exists
        submitted = [c.kwargs["document_ids"][0] for c in client.trigger_publishing_job.await_args_list]
        assert submitted == ["good", "deleted"]                 # both are attempted
        assert json.loads(MockJob.call_args.kwargs["request_payload"])["documentNames"] == {"good": "Good"}

    async def test_an_unexpected_error_while_preparing_leaves_a_failed_record(self, run):
        schedule = _make_schedule(document_ids='["m1"]')
        with patch("services.job_executor.excluded_documents_for", AsyncMock(side_effect=RuntimeError("boom"))), \
             patch("services.job_executor.excluded_values", return_value={"x"}):
            go, client, _ = run(schedule)
            MockJob, job, db, result, svc = await go
        assert MockJob.called
        assert job.status == "failed"
        assert "Could not prepare the run" in job.error and "boom" in job.error
        client.trigger_publishing_job.assert_not_awaited()
        assert not svc.is_running("sched-1")

    async def test_preparation_that_takes_too_long_is_recorded(self, run, mock_settings):
        mock_settings.job_timeout_seconds = 0.05

        async def slow(*a, **k):
            await asyncio.sleep(1)
            return {}

        schedule = _make_schedule(document_ids='["m1"]')
        with patch("services.job_executor.excluded_documents_for", slow), \
             patch("services.job_executor.excluded_values", return_value={"x"}):
            go, client, _ = run(schedule)
            MockJob, job, db, result, svc = await go
        assert job.status == "failed" and "took longer" in job.error
        client.trigger_publishing_job.assert_not_awaited()


# ── database connection and concurrency ──────────────────────────────────────

@pytest.mark.asyncio
class TestConnectionHandling:
    async def test_the_database_connection_is_released_before_heretto_is_called(self, run):
        order = []
        ccms = MagicMock()
        ccms.get_document_info = AsyncMock(side_effect=lambda d: order.append("heretto") or {})
        ccms.get_ditamaps_in_folder = AsyncMock(return_value=[])
        ccms.get_document_locales = AsyncMock(return_value=[])
        ccms.get_document_status = AsyncMock(return_value="")
        schedule = _make_schedule(document_ids='["m1"]')
        go, *_ = run(schedule, ccms=ccms)
        MockJob, job, db, result, svc = await go
        db.rollback.side_effect = lambda: order.append("release")
        # rollback was already called during the run; re-run to capture ordering
        db2, job2 = _make_db(schedule)
        db2.rollback.side_effect = lambda: order.append("release")
        order.clear()
        with patch("services.job_executor.get_heretto_connection"), \
             patch("services.job_executor.HerettoClient", return_value=MagicMock(
                 get_scenarios=AsyncMock(return_value=[]),
                 trigger_publishing_job=AsyncMock(return_value=[{"id": "p", "fileId": "m1"}]))), \
             patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
             patch("services.job_executor.JobHistory") as MockJob2:
            MockJob2.return_value = job2
            await JobExecutorService().execute("sched-1", db2)
        assert order.index("release") < order.index("heretto")

    async def test_at_most_the_configured_number_of_runs_prepare_at_once(self, mock_settings, heretto_conn):
        mock_settings.max_concurrent_runs = 2
        svc = JobExecutorService()
        active = {"now": 0, "peak": 0}

        async def slow_prepare(*a, **k):
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
            await asyncio.sleep(0.05)
            active["now"] -= 1
            return {}

        async def one(i):
            db, job = _make_db(_make_schedule(schedule_id=f"s{i}", document_ids='["m"]'))
            await svc.execute(f"s{i}", db)

        # Patched once around the whole batch: patching inside each concurrent task would have
        # the tasks restore each other's originals.
        client = MagicMock(get_scenarios=AsyncMock(return_value=[]), trigger_publishing_job=AsyncMock(return_value=[]))
        ccms = MagicMock(get_document_info=AsyncMock(return_value={}), get_document_locales=AsyncMock(return_value=[]),
                         get_ditamaps_in_folder=AsyncMock(return_value=[]))
        with patch("services.job_executor.get_heretto_connection", return_value=heretto_conn), \
             patch("services.job_executor.HerettoClient", return_value=client), \
             patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
             patch("services.job_executor.excluded_values", return_value={"x"}), \
             patch("services.job_executor.excluded_documents_for", slow_prepare), \
             patch("services.job_executor.JobHistory", side_effect=lambda **kw: MagicMock(id="j", status="running",
                   request_payload="{}", response_payload="{}", publish_jobs="[]", error=None, started_at=None,
                   completed_at=None, heretto_job_id=None, trigger_type="scheduled", schedule_id="s")):
            await asyncio.gather(*(one(i) for i in range(6)))
        assert active["peak"] == 2


# ── overlapping runs ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestOverlappingRuns:
    async def test_a_scheduled_run_is_skipped_while_the_previous_one_is_still_in_heretto(self, run):
        schedule = _make_schedule(document_ids='["m1"]')
        schedule.last_run_status = "running"
        with patch("services.job_executor.JobExecutorService.has_active_job", staticmethod(lambda db, sid: True)):
            go, client, _ = run(schedule)
            MockJob, job, db, result, svc = await go
        assert MockJob.call_args.kwargs["status"] == "skipped"
        assert "still in progress" in json.loads(MockJob.call_args.kwargs["request_payload"])["reason"]
        assert schedule.last_run_status == "running"           # the live run's status is not overwritten
        client.trigger_publishing_job.assert_not_awaited()

    async def test_a_manual_run_is_refused_while_the_previous_one_is_still_in_heretto(self, run):
        schedule = _make_schedule(document_ids='["m1"]')
        svc = JobExecutorService()
        db, _ = _make_db(schedule)
        with patch("services.job_executor.JobExecutorService.has_active_job", staticmethod(lambda db, sid: True)):
            with pytest.raises(RuntimeError, match="still in progress"):
                await svc.execute("sched-1", db, trigger_type="manual")
        assert not svc.is_running("sched-1")


class TestRecoverInterruptedJobs:
    def _job(self, publish_jobs, status="running"):
        j = MagicMock(status=status, publish_jobs=publish_jobs, error=None)
        j.schedule = MagicMock(last_run_status="running")
        return j

    def test_a_job_with_nothing_submitted_is_failed(self):
        stuck, tracked = self._job("[]"), self._job('[{"publishId": "p1"}]')
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [stuck, tracked]
        assert recover_interrupted_jobs(db) == 1
        assert stuck.status == "failed" and "Interrupted" in stuck.error
        assert stuck.schedule.last_run_status == "failed"
        assert tracked.status == "running"                       # the status poller carries on with it
        db.commit.assert_called_once()

    def test_nothing_to_recover_commits_nothing(self):
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [self._job('[{"publishId": "p"}]')]
        assert recover_interrupted_jobs(db) == 0
        db.commit.assert_not_called()


# ── translations ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestLocaleWarnings:
    def _ccms(self, locales_by_doc):
        ccms = MagicMock()
        ccms.get_document_info = AsyncMock(side_effect=lambda d: {"title": f"Title {d}"})
        ccms.get_ditamaps_in_folder = AsyncMock(return_value=[])
        ccms.get_document_status = AsyncMock(return_value="")

        async def locales(doc):
            v = locales_by_doc[doc]
            if isinstance(v, Exception):
                raise v
            return v
        ccms.get_document_locales = AsyncMock(side_effect=locales)
        return ccms

    async def test_a_missing_translation_is_reported_not_silent(self, run):
        ccms = self._ccms({"m1": [{"code": "fr-FR", "uuid": "m1-fr"}], "m2": []})
        schedule = _make_schedule(document_ids='["m1", "m2"]', locale='["fr-FR"]')
        go, client, _ = run(schedule, ccms=ccms)
        MockJob, job, db, result, svc = await go
        warnings = json.loads(job.response_payload)["warnings"]
        assert len(warnings) == 1
        assert "Title m2" in warnings[0] and "no fr-FR translation" in warnings[0]
        submitted = [c.kwargs["document_ids"][0] for c in client.trigger_publishing_job.await_args_list]
        assert submitted == ["m1", "m2"]                          # source maps, published with the locale parameter
        locales = [c.kwargs["parameters"] for c in client.trigger_publishing_job.await_args_list]
        assert locales == [[{"name": "locale", "value": "fr-FR"}]] * 2

    async def test_unreadable_translations_fall_back_with_a_warning(self, run):
        ccms = self._ccms({"m1": RuntimeError("boom")})
        schedule = _make_schedule(document_ids='["m1"]', locale='["fr-FR"]')
        go, client, _ = run(schedule, ccms=ccms)
        MockJob, job, db, result, svc = await go
        assert "could not be read" in json.loads(job.response_payload)["warnings"][0]

    async def test_translations_are_read_once_per_map_not_once_per_locale(self, run):
        ccms = self._ccms({"m1": [{"code": "fr-FR", "uuid": "a"}, {"code": "de-DE", "uuid": "b"}]})
        schedule = _make_schedule(document_ids='["m1"]', locale='["fr-FR", "de-DE"]')
        go, *_ = run(schedule, ccms=ccms)
        await go
        assert ccms.get_document_locales.await_count == 1

    async def test_warnings_are_capped(self, run):
        docs = [f"m{i}" for i in range(80)]
        ccms = self._ccms({d: [] for d in docs})
        schedule = _make_schedule(document_ids=json.dumps(docs), locale='["fr-FR"]')
        go, *_ = run(schedule, ccms=ccms)
        MockJob, job, db, result, svc = await go
        warnings = json.loads(job.response_payload)["warnings"]
        assert len(warnings) == 51 and warnings[-1] == "…and 30 more"

"""Tests for JobExecutorService — multi-scenario × locale execution."""

import json
import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


def _make_schedule(
    schedule_id="sched-1",
    scenario_id='["500009"]',
    locale="",
    document_ids='["doc-1"]',
    folder_ids="[]",
    document_releases="{}",
    deployment_id="dep-1",
    publish_parameters="[]",
    enabled=True,
    consecutive_failures=0,
    required_status=None,
):
    s = MagicMock()
    s.id = schedule_id
    s.scenario_id = scenario_id
    s.locale = locale
    s.document_ids = document_ids
    s.folder_ids = folder_ids
    s.document_releases = document_releases
    s.deployment_id = deployment_id
    s.publish_parameters = publish_parameters
    s.enabled = enabled
    s.consecutive_failures = consecutive_failures
    s.required_status = required_status
    s.last_run_at = None
    s.last_run_status = None
    return s


def _make_db(schedule=None):
    """Return a mock DB session that returns the given schedule on query."""
    db = MagicMock()
    query_chain = db.query.return_value.filter.return_value
    query_chain.first.return_value = schedule

    # job created via db.add / db.commit / db.refresh
    job = MagicMock()
    job.id = "job-1"
    job.schedule_id = schedule.id if schedule else None
    job.status = "running"
    job.trigger_type = "manual"
    job.started_at = None
    job.completed_at = None
    job.heretto_job_id = None
    job.request_payload = "{}"
    job.response_payload = "{}"
    job.error = None

    # Make db.refresh populate job attributes from what was set before the call
    def _refresh(obj):
        pass

    db.refresh.side_effect = _refresh
    db.add.return_value = None

    return db, job


@pytest.fixture
def executor(mock_settings, heretto_conn):
    from services.job_executor import JobExecutorService
    svc = JobExecutorService()
    # Mock publishing client, built per run from the schedule's Heretto connection
    mock_client = MagicMock()
    mock_client.trigger_publishing_job = AsyncMock(return_value=[
        {"id": "job-heretto-1", "status": "submitted", "fileId": "doc-1"}
    ])
    mock_client.get_scenarios = AsyncMock(return_value=[])
    # Default CCMS client so no test reaches the network; tests patch their own over it
    mock_ccms = MagicMock()
    mock_ccms.get_document_info = AsyncMock(return_value={})
    mock_ccms.get_ditamaps_in_folder = AsyncMock(return_value=[])
    mock_ccms.get_document_locales = AsyncMock(return_value=[])
    mock_ccms.get_document_status = AsyncMock(return_value="")
    with patch("services.job_executor.get_heretto_connection", return_value=heretto_conn), \
         patch("services.job_executor.HerettoClient", return_value=mock_client), \
         patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
        yield svc, mock_client


class TestIsRunning:
    def test_not_running_initially(self, executor):
        svc, _ = executor
        assert svc.is_running("sched-1") is False

    def test_running_count_zero_initially(self, executor):
        svc, _ = executor
        assert svc.running_count() == 0


@pytest.mark.asyncio
class TestExecute:
    async def test_missing_schedule_raises(self, executor):
        svc, _ = executor
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None

        with pytest.raises(ValueError, match="not found"):
            await svc.execute("no-such-id", db)

    async def test_already_running_raises(self, executor):
        svc, _ = executor
        svc._running.add("sched-1")
        db = MagicMock()

        with pytest.raises(RuntimeError, match="already running"):
            await svc.execute("sched-1", db)

        svc._running.discard("sched-1")

    async def test_single_scenario_no_locale_calls_publish_once(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule(scenario_id='["500009"]', locale="", document_ids='["doc-1"]')
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once_with(
            scenario_id="500009",
            deployment_id="dep-1",
            document_ids=["doc-1"],
            parameters=[],
        )

    async def test_multiple_scenarios_calls_publish_for_each(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009", "500010"]',
            locale="",
            document_ids='["doc-1"]',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert mock_client.trigger_publishing_job.await_count == 2
        called_scenarios = [
            call.kwargs["scenario_id"]
            for call in mock_client.trigger_publishing_job.await_args_list
        ]
        assert "500009" in called_scenarios
        assert "500010" in called_scenarios

    async def test_locale_publishes_source_map_with_locale_parameter(self, executor):
        """A locale is published from the source map with a `locale` parameter, as Heretto's UI does.

        The translated map's UUID (lang_*) is not publishable: /files/{uuid}/publishes
        answers "Cannot locate resource version by Resource UUID".
        """
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009"]',
            locale='["fr-fr"]',
            document_ids='["doc-1"]',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_document_locales = AsyncMock(
            return_value=[{"code": "fr-fr", "uuid": "doc-fr-uuid"}]
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once_with(
            scenario_id="500009",
            deployment_id="dep-1",
            document_ids=["doc-1"],
            parameters=[{"name": "locale", "value": "fr-fr"}],
        )

    async def test_unknown_locale_falls_back_to_source_doc(self, executor):
        """If locale UUID not found, source doc ID is used as fallback."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009"]',
            locale='["ja-jp"]',  # doc has no Japanese locale
            document_ids='["doc-1"]',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_document_locales = AsyncMock(
            return_value=[{"code": "fr-fr", "uuid": "doc-fr-uuid"}]  # only French
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once_with(
            scenario_id="500009",
            deployment_id="dep-1",
            document_ids=["doc-1"],  # source map, published as the locale
            parameters=[{"name": "locale", "value": "ja-jp"}],
        )

    async def test_scenario_x_locale_cartesian_product(self, executor):
        """2 scenarios × 2 locales = 4 publish calls."""
        svc, mock_client = executor
        mock_client.trigger_publishing_job = AsyncMock(return_value=[
            {"id": "j", "status": "submitted", "fileId": "doc-1"}
        ])
        schedule = _make_schedule(
            scenario_id='["500009", "500010"]',
            locale='["fr-fr", "de-de"]',
            document_ids='["doc-1"]',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_document_locales = AsyncMock(return_value=[
            {"code": "fr-fr", "uuid": "doc-fr"},
            {"code": "de-de", "uuid": "doc-de"},
        ])
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert mock_client.trigger_publishing_job.await_count == 4

    async def test_job_stays_running_after_heretto_accepts_publish(self, executor):
        """Heretto accepting the publish only queues it; the poller decides the outcome."""
        svc, mock_client = executor
        schedule = _make_schedule()
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert job.status == "running"
        assert job.completed_at is None
        assert schedule.last_run_status == "running"
        entries = json.loads(job.publish_jobs)
        assert entries and entries[0]["state"] == "SUBMITTED" and entries[0]["result"] is None

    async def test_no_deliveries_or_failure_reset_before_heretto_finishes(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule(consecutive_failures=3)
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor._create_pending_deliveries") as mock_deliveries:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_deliveries.assert_not_called()
        assert schedule.consecutive_failures == 3

    async def test_job_status_failed_on_publish_error(self, executor):
        svc, mock_client = executor
        mock_client.trigger_publishing_job = AsyncMock(side_effect=RuntimeError("API down"))
        schedule = _make_schedule()
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert job.status == "failed"

    async def test_consecutive_failures_incremented(self, executor):
        svc, mock_client = executor
        mock_client.trigger_publishing_job = AsyncMock(side_effect=RuntimeError("fail"))
        schedule = _make_schedule(consecutive_failures=2)
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert schedule.consecutive_failures == 3

    async def test_auto_disable_after_max_consecutive_failures(self, executor, mock_settings):
        svc, mock_client = executor
        mock_settings.scheduler_max_consecutive_failures = 3
        mock_client.trigger_publishing_job = AsyncMock(side_effect=RuntimeError("fail"))
        # Already at 2 failures; this run pushes it to 3 → auto-disable
        schedule = _make_schedule(consecutive_failures=2)
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert schedule.enabled is False

    async def test_schedule_not_disabled_below_threshold(self, executor, mock_settings):
        svc, mock_client = executor
        mock_settings.scheduler_max_consecutive_failures = 5
        mock_client.trigger_publishing_job = AsyncMock(side_effect=RuntimeError("fail"))
        schedule = _make_schedule(consecutive_failures=1)
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert schedule.enabled is True  # not yet at threshold

    async def test_running_set_cleared_after_completion(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule()
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert not svc.is_running("sched-1")

    async def test_running_set_cleared_after_failure(self, executor):
        svc, mock_client = executor
        mock_client.trigger_publishing_job = AsyncMock(side_effect=RuntimeError("fail"))
        schedule = _make_schedule()
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert not svc.is_running("sched-1")

    async def test_legacy_bare_scenario_id_handled(self, executor):
        """Schedules created before multi-select store a plain string, not JSON."""
        svc, mock_client = executor
        schedule = _make_schedule(scenario_id="500009")  # legacy format
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once()
        assert mock_client.trigger_publishing_job.call_args.kwargs["scenario_id"] == "500009"


@pytest.mark.asyncio
class TestFolderResolution:
    """Folder IDs are resolved to their current direct-child DITA maps at run time."""

    async def test_folder_maps_published(self, executor):
        """Maps resolved from a folder are passed to the publish call."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids="[]",
            folder_ids='["folder-1"]',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_ditamaps_in_folder = AsyncMock(
            return_value=[{"id": "map-from-folder", "title": "Map", "name": "map.ditamap"}]
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert "map-from-folder" in called_ids

    async def test_folder_maps_merged_with_explicit_docs(self, executor):
        """Explicit document_ids and folder-resolved maps are merged."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["explicit-doc"]',
            folder_ids='["folder-1"]',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_ditamaps_in_folder = AsyncMock(
            return_value=[{"id": "folder-map", "title": "FM", "name": "fm.ditamap"}]
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert "explicit-doc" in called_ids
        assert "folder-map" in called_ids

    async def test_duplicate_map_deduped(self, executor):
        """A map appearing in both document_ids and a folder is published only once."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["shared-map"]',
            folder_ids='["folder-1"]',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_ditamaps_in_folder = AsyncMock(
            return_value=[{"id": "shared-map", "title": "S", "name": "s.ditamap"}]
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids.count("shared-map") == 1

    async def test_empty_folder_ids_skips_ccms_call(self, executor):
        """When folder_ids is empty, no CCMS folder resolution call is made."""
        svc, mock_client = executor
        schedule = _make_schedule(document_ids='["doc-1"]', folder_ids="[]")
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_ditamaps_in_folder = AsyncMock(return_value=[])
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_ccms.get_ditamaps_in_folder.assert_not_awaited()

    async def test_folder_resolution_failure_does_not_abort_job(self, executor):
        """A folder lookup error is logged and swallowed; the job continues."""
        svc, mock_client = executor
        schedule = _make_schedule(document_ids='["doc-1"]', folder_ids='["folder-bad"]')
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_ditamaps_in_folder = AsyncMock(
            side_effect=httpx.HTTPError("CCMS down")
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        # Job should still publish the explicit doc despite folder error
        mock_client.trigger_publishing_job.assert_awaited_once()
        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids == ["doc-1"]


@pytest.mark.asyncio
class TestReleasePinning:
    """document_releases swaps map IDs for snapshot file UUIDs before publishing."""

    async def test_pinned_release_replaces_source_doc_id(self, executor):
        """When a release is pinned, its snapshot UUID is used instead of the map UUID."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["map-1"]',
            document_releases='{"map-1": "snapshot-uuid-1"}',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids == ["snapshot-uuid-1"]

    async def test_unpinned_map_uses_original_id(self, executor):
        """A map with no pinned release keeps its original UUID."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["map-1", "map-2"]',
            document_releases='{"map-1": "snapshot-uuid-1"}',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids == ["snapshot-uuid-1", "map-2"]

    async def test_empty_document_releases_no_swap(self, executor):
        """When document_releases is empty no substitution occurs."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["map-1"]',
            document_releases="{}",
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids == ["map-1"]

    async def test_release_applied_to_locale_docs(self, executor):
        """A pinned release of the source map is still used when publishing a locale."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["map-1"]',
            locale='["fr-fr"]',
            document_releases='{"map-1": "snapshot-map-1"}',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_document_locales = AsyncMock(
            return_value=[{"code": "fr-fr", "uuid": "fr-map-uuid"}]
        )
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids == ["snapshot-map-1"]

    async def test_release_included_in_request_payload(self, executor):
        """document_releases map is captured in the job's request_payload."""
        svc, mock_client = executor
        schedule = _make_schedule(
            document_ids='["map-1"]',
            document_releases='{"map-1": "snapshot-uuid-1"}',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        # The request_payload is set via the JobHistory constructor kwargs
        raw = MockJobHistory.call_args.kwargs["request_payload"]
        payload = json.loads(raw)
        assert payload["documentReleases"] == {"map-1": "snapshot-uuid-1"}


def _status_ccms(statuses):
    """Mock CCMS client whose get_document_status returns statuses[doc_id]."""
    ccms = MagicMock()
    ccms.get_document_status = AsyncMock(side_effect=lambda doc_id: statuses[doc_id])
    ccms.get_document_info = AsyncMock(return_value={})
    return ccms


@pytest.mark.asyncio
class TestRequiredStatus:
    async def test_only_docs_with_required_status_are_published(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule(document_ids='["doc-1", "doc-2"]', required_status="Approved")
        db, job = _make_db(schedule)
        ccms = _status_ccms({"doc-1": "Approved", "doc-2": "Draft"})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
             patch("services.status_cache.get", return_value=None):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        called_ids = [i for c in mock_client.trigger_publishing_job.call_args_list for i in c.kwargs["document_ids"]]
        assert called_ids == ["doc-1"]

    async def test_cached_status_skips_live_lookup(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule(required_status="Approved")
        db, job = _make_db(schedule)
        ccms = _status_ccms({})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
             patch("services.status_cache.get", return_value="Approved"):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        ccms.get_document_status.assert_not_awaited()
        mock_client.trigger_publishing_job.assert_awaited_once()

    async def test_job_skipped_when_no_docs_qualify(self, executor):
        svc, mock_client = executor
        schedule = _make_schedule(required_status="Approved")
        db, job = _make_db(schedule)
        ccms = _status_ccms({"doc-1": "Draft"})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
             patch("services.status_cache.get", return_value=None):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert MockJobHistory.call_args.kwargs["status"] == "skipped"
        assert schedule.last_run_status == "skipped"
        mock_client.trigger_publishing_job.assert_not_awaited()
        assert not svc.is_running("sched-1")

    async def test_running_set_cleared_when_status_lookup_fails(self, executor):
        """A failed lookup used to leave the schedule stuck as 'already running'; it now
        fails closed (the map is not published) and the run is recorded as skipped."""
        svc, mock_client = executor
        schedule = _make_schedule(required_status="Approved")
        db, job = _make_db(schedule)
        ccms = MagicMock()
        ccms.get_document_status = AsyncMock(side_effect=httpx.ConnectError("CCMS unreachable"))

        with patch("services.job_executor.HerettoCcmsClient", return_value=ccms), \
             patch("services.status_cache.get", return_value=None), \
             patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            result = await svc.execute("sched-1", db)

        # An unreadable status never satisfies the gate, so nothing is published; the run is
        # recorded as skipped (not lost) and the schedule is free to run again.
        assert not svc.is_running("sched-1")
        assert MockJobHistory.call_args.kwargs["status"] == "skipped"
        mock_client.trigger_publishing_job.assert_not_awaited()


@pytest.mark.asyncio
class TestNoHerettoConnection:
    async def test_run_recorded_as_failed_without_publishing(self, executor):
        from services.heretto_connection import NO_CONNECTION_MESSAGE, NoHerettoConnection
        svc, mock_client = executor
        schedule = _make_schedule()
        db, job = _make_db(schedule)

        with patch("services.job_executor.get_heretto_connection",
                   side_effect=NoHerettoConnection(NO_CONNECTION_MESSAGE)), \
             patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        kwargs = MockJobHistory.call_args.kwargs
        assert kwargs["status"] == "failed"
        assert kwargs["error"] == NO_CONNECTION_MESSAGE
        assert schedule.last_run_status == "failed"
        assert schedule.consecutive_failures == 0  # not counted toward auto-disable
        mock_client.trigger_publishing_job.assert_not_awaited()
        assert not svc.is_running("sched-1")


@pytest.mark.asyncio
class TestMultipleParamSets:
    """publish_parameters is a list of param sets; each set triggers its own publish run."""

    async def test_empty_params_list_uses_empty_params_once_per_combo(self, executor):
        """Empty publish_parameters still fires one publish per combo with empty params."""
        svc, mock_client = executor
        schedule = _make_schedule(publish_parameters="[]")
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once_with(
            scenario_id="500009",
            deployment_id="dep-1",
            document_ids=["doc-1"],
            parameters=[],
        )

    async def test_single_param_set_fires_once_per_combo(self, executor):
        """One param set → one publish per scenario/locale combo."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009"]',
            publish_parameters='[[{"name": "ditaval", "value": "product-a.ditaval"}]]',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once_with(
            scenario_id="500009",
            deployment_id="dep-1",
            document_ids=["doc-1"],
            parameters=[{"name": "ditaval", "value": "product-a.ditaval"}],
        )

    async def test_two_param_sets_fire_two_publishes_per_combo(self, executor):
        """1 scenario × 1 locale × 2 param sets = 2 publish calls."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009"]',
            publish_parameters='['
                '[{"name": "ditaval", "value": "product-a.ditaval"}],'
                '[{"name": "ditaval", "value": "product-b.ditaval"}]'
            ']',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert mock_client.trigger_publishing_job.await_count == 2

    async def test_each_param_set_passed_to_its_publish_call(self, executor):
        """Each param set's values are forwarded to the matching publish call."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009"]',
            publish_parameters='['
                '[{"name": "ditaval", "value": "product-a.ditaval"}],'
                '[{"name": "ditaval", "value": "product-b.ditaval"}]'
            ']',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        all_params = [
            call.kwargs["parameters"]
            for call in mock_client.trigger_publishing_job.await_args_list
        ]
        assert [{"name": "ditaval", "value": "product-a.ditaval"}] in all_params
        assert [{"name": "ditaval", "value": "product-b.ditaval"}] in all_params

    async def test_two_param_sets_x_two_scenarios(self, executor):
        """2 scenarios × 2 param sets = 4 publish calls."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009", "500010"]',
            publish_parameters='['
                '[{"name": "ditaval", "value": "product-a.ditaval"}],'
                '[{"name": "ditaval", "value": "product-b.ditaval"}]'
            ']',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert mock_client.trigger_publishing_job.await_count == 4

    async def test_two_param_sets_x_two_scenarios_x_two_locales(self, executor):
        """2 scenarios × 2 locales × 2 param sets = 8 publish calls."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009", "500010"]',
            locale='["fr-fr", "de-de"]',
            publish_parameters='['
                '[{"name": "ditaval", "value": "product-a.ditaval"}],'
                '[{"name": "ditaval", "value": "product-b.ditaval"}]'
            ']',
        )
        db, job = _make_db(schedule)

        mock_ccms = MagicMock()
        mock_ccms.get_document_locales = AsyncMock(return_value=[
            {"code": "fr-fr", "uuid": "doc-fr"},
            {"code": "de-de", "uuid": "doc-de"},
        ])
        mock_ccms.get_document_info = AsyncMock(return_value={})

        with patch("services.job_executor.JobHistory") as MockJobHistory, \
             patch("services.job_executor.HerettoCcmsClient", return_value=mock_ccms):
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        assert mock_client.trigger_publishing_job.await_count == 8

    async def test_all_combos_covered_across_param_sets(self, executor):
        """Every (scenario, param_set) pair appears in the publish calls."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009", "500010"]',
            publish_parameters='['
                '[{"name": "ditaval", "value": "a.ditaval"}],'
                '[{"name": "ditaval", "value": "b.ditaval"}]'
            ']',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        calls = mock_client.trigger_publishing_job.await_args_list
        combos = {
            (c.kwargs["scenario_id"], c.kwargs["parameters"][0]["value"])
            for c in calls
        }
        assert combos == {
            ("500009", "a.ditaval"),
            ("500009", "b.ditaval"),
            ("500010", "a.ditaval"),
            ("500010", "b.ditaval"),
        }

    async def test_legacy_flat_params_treated_as_single_param_set(self, executor):
        """Old-format flat list of dicts is wrapped into one param set (backward compat)."""
        svc, mock_client = executor
        schedule = _make_schedule(
            scenario_id='["500009"]',
            publish_parameters='[{"name": "ditaval", "value": "product-a.ditaval"}]',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        mock_client.trigger_publishing_job.assert_awaited_once_with(
            scenario_id="500009",
            deployment_id="dep-1",
            document_ids=["doc-1"],
            parameters=[{"name": "ditaval", "value": "product-a.ditaval"}],
        )

    async def test_param_set_failure_does_not_abort_remaining_sets(self, executor):
        """A failed publish for one param set continues to the next set."""
        svc, mock_client = executor
        mock_client.trigger_publishing_job = AsyncMock(
            side_effect=[RuntimeError("API error"), [{"id": "j2", "status": "submitted", "fileId": "doc-1"}]]
        )
        schedule = _make_schedule(
            scenario_id='["500009"]',
            publish_parameters='['
                '[{"name": "ditaval", "value": "a.ditaval"}],'
                '[{"name": "ditaval", "value": "b.ditaval"}]'
            ']',
        )
        db, job = _make_db(schedule)

        with patch("services.job_executor.JobHistory") as MockJobHistory:
            MockJobHistory.return_value = job
            await svc.execute("sched-1", db)

        # Both were attempted; one failed, one succeeded
        assert mock_client.trigger_publishing_job.await_count == 2
        # One publish was accepted, so the job waits on it; the submit error is kept
        # and fails the job when the poller finalises it.
        assert job.status == "running"
        assert len(json.loads(job.publish_jobs)) == 1
        assert "API error" in json.loads(job.response_payload)["errors"][0]

"""Tests for the publish status poller and finalize_job."""

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from services.job_executor import finalize_job
from services.publish_status_poller import PollConfig, PublishStatusPoller, _process_job

CFG = PollConfig(queue_timeout=86400, run_timeout=7200, queued_interval=60)


def _entry(pid="p1", state="SUBMITTED", result=None, name="Guide"):
    return {"fileId": f"f-{pid}", "publishId": pid, "documentName": name,
            "state": state, "result": result, "message": ""}


def _job(entries, errors=None, started_ago=10):
    job = MagicMock()
    job.id = "job-1"
    job.status = "running"
    job.publish_jobs = json.dumps(entries)
    job.response_payload = json.dumps({"results": [], "errors": errors or []})
    job.started_at = datetime.now(timezone.utc) - timedelta(seconds=started_ago)
    job.schedule = MagicMock(id="sched-1", consecutive_failures=0, enabled=True)
    return job


def _status(state, result=None, message=""):
    return {"state": state, "result": result, "message": message}


@pytest.fixture
def heretto():
    client = MagicMock()
    client.get_publish_status = AsyncMock()
    with patch("services.publish_status_poller.get_heretto_connection"), \
         patch("services.publish_status_poller.HerettoClient", return_value=client), \
         patch("services.job_executor._create_pending_deliveries") as deliveries:
        client.deliveries = deliveries
        yield client


@pytest.mark.asyncio
class TestProcessJob:
    async def test_still_in_progress_keeps_job_running(self, heretto):
        job = _job([_entry()])
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        db = MagicMock()
        await _process_job(job, db, CFG, {})
        assert job.status == "running"
        assert json.loads(job.publish_jobs)[0]["state"] == "IN_PROGRESS"
        db.commit.assert_called()

    async def test_all_success_completes_and_creates_deliveries(self, heretto):
        job = _job([_entry("p1"), _entry("p2")])
        heretto.get_publish_status.return_value = _status("DONE", "SUCCESS")
        job.schedule.consecutive_failures = 2
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "completed"
        assert job.error is None
        assert job.completed_at is not None
        assert job.schedule.last_run_status == "completed"
        assert job.schedule.consecutive_failures == 0
        heretto.deliveries.assert_called_once()

    async def test_heretto_fail_fails_job_with_message_and_no_delivery(self, heretto):
        job = _job([_entry(name="My Map")])
        heretto.get_publish_status.return_value = _status("DONE", "FAIL", "Property args.filter cannot be set")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "failed"
        assert "My Map: Property args.filter cannot be set" in job.error
        assert job.schedule.consecutive_failures == 1
        heretto.deliveries.assert_not_called()

    async def test_waits_until_every_publish_is_done(self, heretto):
        job = _job([_entry("p1"), _entry("p2")])
        heretto.get_publish_status.side_effect = [_status("DONE", "SUCCESS"), _status("QUEUED")]
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "running"
        states = [e["state"] for e in json.loads(job.publish_jobs)]
        assert states == ["DONE", "QUEUED"]

    async def test_done_entries_are_not_requeried(self, heretto):
        job = _job([_entry("p1", "DONE", "SUCCESS"), _entry("p2")])
        heretto.get_publish_status.return_value = _status("DONE", "SUCCESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert heretto.get_publish_status.await_count == 1

    async def test_submit_errors_fail_job_even_if_publishes_succeed(self, heretto):
        job = _job([_entry()], errors=["scenario=2, locale=source: API error"])
        heretto.get_publish_status.return_value = _status("DONE", "SUCCESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "failed"
        assert "API error" in job.error

    async def test_404_marks_publish_failed(self, heretto):
        job = _job([_entry()])
        heretto.get_publish_status.side_effect = HTTPException(404, "not found")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "failed"
        assert "not found in Heretto" in job.error

    async def test_transient_error_keeps_polling(self, heretto):
        job = _job([_entry()])
        heretto.get_publish_status.side_effect = HTTPException(502, "Heretto API error (503)")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "running"

    async def test_job_with_no_publishes_yet_is_left_alone(self, heretto):
        job = _job([])
        await _process_job(job, MagicMock(), CFG, {})
        heretto.get_publish_status.assert_not_called()
        assert job.status == "running"

    async def test_naive_started_at_from_sqlite_is_handled(self, heretto):
        job = _job([_entry()])
        job.started_at = datetime.utcnow()  # naive, as SQLite returns it
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "running"


@pytest.mark.asyncio
async def test_tick_isolates_failures_between_jobs():
    bad, good = MagicMock(id="bad"), MagicMock(id="good")
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [bad, good]
    seen = []

    async def fake(job, db_, cfg, last_checked):
        seen.append(job.id)
        if job.id == "bad":
            raise RuntimeError("boom")

    with patch("services.publish_status_poller._process_job", fake):
        await PublishStatusPoller().tick(db, CFG)
    assert seen == ["bad", "good"]
    db.rollback.assert_called_once()


class TestFinalizeJob:
    def test_auto_disables_schedule_at_failure_threshold(self):
        job = _job([_entry()])
        job.schedule.consecutive_failures = 4
        with patch("services.job_executor.get_settings") as gs:
            gs.return_value.scheduler_max_consecutive_failures = 5
            finalize_job(job, job.schedule, MagicMock(), error="boom")
        assert job.schedule.enabled is False
        assert job.status == "failed" and job.error == "boom"


# ── queue-aware timeouts ─────────────────────────────────────────────────────

def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


@pytest.mark.asyncio
class TestTimeouts:
    async def test_a_long_queue_wait_does_not_fail_the_job(self, heretto):
        """Waiting 3 hours in Heretto's queue is fine: only processing time has the short limit."""
        job = _job([_entry(state="QUEUED")], started_ago=3 * 3600)
        heretto.get_publish_status.return_value = _status("QUEUED")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "running"

    async def test_queue_backstop_fails_a_publish_queued_too_long(self, heretto):
        job = _job([_entry(state="QUEUED", name="Stuck Map")], started_ago=86400 + 60)
        heretto.get_publish_status.return_value = _status("QUEUED")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "failed"
        assert "Stuck Map (still queued after 24h)" in job.error

    async def test_processing_limit_runs_from_when_heretto_started_it(self, heretto):
        # Submitted 5 hours ago, but only started processing 10 minutes ago: not overdue.
        entry = {**_entry(state="IN_PROGRESS"), "processingSince": _ago(600)}
        job = _job([entry], started_ago=5 * 3600)
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "running"

    async def test_processing_for_too_long_fails_the_job(self, heretto):
        entry = {**_entry(state="IN_PROGRESS", name="Slow PDF"), "processingSince": _ago(7200 + 60)}
        job = _job([entry])
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert job.status == "failed"
        assert "Slow PDF (still processing after 2h)" in job.error

    async def test_processing_since_is_recorded_when_a_publish_first_runs(self, heretto):
        job = _job([_entry(state="QUEUED")])
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, {})
        since = json.loads(job.publish_jobs)[0]["processingSince"]
        assert (datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds() < 5

    async def test_processing_since_is_kept_once_set(self, heretto):
        entry = {**_entry(state="IN_PROGRESS"), "processingSince": _ago(900)}
        job = _job([entry])
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert json.loads(job.publish_jobs)[0]["processingSince"] == entry["processingSince"]

    async def test_only_the_overdue_publishes_are_named(self, heretto):
        slow = {**_entry("p1", "IN_PROGRESS", name="Slow"), "processingSince": _ago(9000)}
        fine = {**_entry("p2", "IN_PROGRESS", name="Fine"), "processingSince": _ago(60)}
        job = _job([slow, fine])
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, {})
        assert "Slow" in job.error and "Fine" not in job.error


# ── queued publishes are only checked occasionally ───────────────────────────

@pytest.mark.asyncio
class TestPollCadence:
    async def test_never_checked_publish_is_read_immediately(self, heretto):
        job = _job([_entry(state="SUBMITTED")])
        heretto.get_publish_status.return_value = _status("QUEUED")
        await _process_job(job, MagicMock(), CFG, {})
        heretto.get_publish_status.assert_awaited_once()

    async def test_queued_publish_is_not_re_read_within_the_interval(self, heretto):
        job = _job([_entry(state="QUEUED")])
        checked = {"p1": time.monotonic() - 10}          # read 10s ago; interval is 60s
        await _process_job(job, MagicMock(), CFG, checked)
        heretto.get_publish_status.assert_not_awaited()

    async def test_queued_publish_is_re_read_after_the_interval(self, heretto):
        job = _job([_entry(state="QUEUED")])
        checked = {"p1": time.monotonic() - 61}
        heretto.get_publish_status.return_value = _status("QUEUED")
        await _process_job(job, MagicMock(), CFG, checked)
        heretto.get_publish_status.assert_awaited_once()

    async def test_running_publish_is_read_on_every_tick(self, heretto):
        job = _job([{**_entry(state="IN_PROGRESS"), "processingSince": _ago(30)}])
        checked = {"p1": time.monotonic() - 1}           # just read, still read again
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, checked)
        heretto.get_publish_status.assert_awaited_once()

    async def test_a_mixed_job_reads_only_the_publishes_that_are_due(self, heretto):
        running = {**_entry("p1", "IN_PROGRESS"), "processingSince": _ago(30)}
        queued = _entry("p2", "QUEUED")
        job = _job([running, queued])
        checked = {"p1": time.monotonic() - 1, "p2": time.monotonic() - 5}
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, checked)
        assert heretto.get_publish_status.await_count == 1
        assert heretto.get_publish_status.await_args.args == ("f-p1", "p1")

    async def test_a_job_with_nothing_due_skips_the_heretto_connection(self):
        job = _job([_entry(state="QUEUED")])
        with patch("services.publish_status_poller.get_heretto_connection") as conn:
            await _process_job(job, MagicMock(), CFG, {"p1": time.monotonic()})
        conn.assert_not_called()

    async def test_a_failed_read_still_counts_as_a_check(self, heretto):
        job = _job([_entry(state="QUEUED")])
        checked: dict = {}
        heretto.get_publish_status.side_effect = HTTPException(502, "down")
        await _process_job(job, MagicMock(), CFG, checked)
        assert "p1" in checked                            # not retried on the very next tick

    async def test_finished_publishes_are_forgotten(self, heretto):
        job = _job([_entry(state="QUEUED")])
        checked = {"p1": time.monotonic() - 100}
        heretto.get_publish_status.return_value = _status("DONE", "SUCCESS")
        await _process_job(job, MagicMock(), CFG, checked)
        assert job.status == "completed" and checked == {}

    async def test_queued_state_changes_are_detected_at_the_next_read(self, heretto):
        job = _job([_entry(state="QUEUED")])
        checked = {"p1": time.monotonic() - 100}
        heretto.get_publish_status.return_value = _status("IN_PROGRESS")
        await _process_job(job, MagicMock(), CFG, checked)
        assert json.loads(job.publish_jobs)[0]["state"] == "IN_PROGRESS"


def test_poll_config_reads_the_settings():
    s = MagicMock(publish_queue_timeout_seconds=1, publish_run_timeout_seconds=2, publish_queued_poll_interval_seconds=3)
    assert PollConfig.from_settings(s) == PollConfig(queue_timeout=1, run_timeout=2, queued_interval=3)

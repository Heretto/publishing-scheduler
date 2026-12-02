"""Shared test configuration and fixtures."""

import sys
import os

# Ensure the backend package root is on sys.path so test imports work.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from unittest.mock import MagicMock, patch


def _make_mock_settings():
    s = MagicMock()
    s.heretto_org = "testorg"
    s.heretto_branch = "master"
    s.heretto_repository = "content"
    s.retry_max_attempts = 1
    s.retry_initial_delay_ms = 0
    s.retry_max_delay_ms = 0
    s.retry_backoff_multiplier = 1.0
    s.scheduler_max_consecutive_failures = 5
    s.job_timeout_seconds = 300
    s.job_retention_days = 90
    s.delivery_poll_interval_seconds = 60
    s.delivery_max_poll_attempts = 60
    # Added for load and security hardening
    s.max_concurrent_runs = 8
    s.status_check_max_age_seconds = 300
    s.scheduler_misfire_grace_seconds = 3600
    s.members_can_edit = False
    s.trusted_proxies = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128"
    s.heretto_allowed_hosts = "heretto.com"
    s.delivery_allow_private_hosts = False
    s.delivery_upload_timeout_seconds = 1800
    s.delivery_max_bundle_bytes = 5 * 1024 ** 3
    s.repack_max_uncompressed_bytes = 20 * 1024 ** 3
    s.repack_max_files = 200_000
    return s


@pytest.fixture(autouse=True)
def mock_settings():
    """Patch get_settings everywhere so tests never need a real .env file."""
    s = _make_mock_settings()
    with patch("settings.get_settings", return_value=s), \
         patch("services.heretto_connection.get_settings", return_value=s), \
         patch("clients.heretto_ccms.get_settings", return_value=s), \
         patch("services.job_executor.get_settings", return_value=s), \
         patch("services.delivery_poller.get_settings", return_value=s), \
         patch("services.net_policy.get_settings", return_value=s), \
         patch("services.scheduler.get_settings", return_value=s), \
         patch("limiter.get_settings", return_value=s), \
         patch("access.get_settings", return_value=s), \
         patch("clients.sftp_delivery.get_settings", return_value=s), \
         patch("services.net_policy.validate_server_url", side_effect=lambda url: url):
        # A fresh cache per test, and no real DNS lookups.
        from services import net_policy
        net_policy._verified.clear()
        yield s


@pytest.fixture(autouse=True)
def fresh_dashboard_cache():
    """The dashboard summary is cached per organization; tests must not see each other's."""
    from routes import dashboard
    dashboard._cache.clear()
    yield
    dashboard._cache.clear()


@pytest.fixture(autouse=True)
def no_active_job():
    """Tests use a mock database, which would look like "a previous run is still active"."""
    with patch(
        "services.job_executor.JobExecutorService.has_active_job",
        staticmethod(lambda db, schedule_id: False),
    ):
        yield


@pytest.fixture
def heretto_conn():
    """An organization's Heretto connection, as services.heretto_connection returns it."""
    from services.heretto_connection import HerettoConnection
    return HerettoConnection(
        id="conn-1", name="Test Heretto", host="test.heretto.com",
        username="testuser", token="testtoken",
    )

"""Application settings — extends HopCoreSettings with scheduler-specific config."""

from functools import lru_cache
from typing import Optional
from hop_core.config import HopCoreSettings


class AppSettings(HopCoreSettings):
    # Override redis_url to be optional — reserved for future use in hop-core
    redis_url: str = ""

    # First-run admin bootstrap — if set and no superuser exists at startup,
    # an admin account is created automatically (Docker / unattended installs).
    admin_email: Optional[str] = None
    admin_password: Optional[str] = None

    # Heretto
    # The Heretto account (server, username, API token) is the organization's
    # Heretto connection under Credentials — see services/heretto_connection.py.
    # heretto_org: org identifier used in CCMS content paths
    #   (/db/organizations/{org}/repositories/...). Defaults to the first label
    #   of the connection's host; set it when they differ (e.g. host
    #   "demo-nxt.heretto.com", org "jorsek").
    heretto_org: str = ""
    heretto_branch: str = "master"
    heretto_repository: str = "content"

    # Scheduler
    scheduler_max_consecutive_failures: int = 5
    job_retention_days: int = 90

    # Retry
    retry_max_attempts: int = 3
    retry_initial_delay_ms: int = 1000
    retry_max_delay_ms: int = 30000
    retry_backoff_multiplier: float = 2.0

    # Job execution
    job_timeout_seconds: int = 1800  # 30 minutes

    # Publish status poller — watches Heretto until each publish is DONE
    publish_status_poll_interval_seconds: int = 15
    # How often a publish that is still queued in Heretto is re-checked. Heretto works through
    # its queue a few publishes at a time, so a long queue changes slowly.
    publish_queued_poll_interval_seconds: int = 60
    # A publish queued longer than this is failed (a backstop, not an expected wait)...
    publish_queue_timeout_seconds: int = 86400   # 24 hours
    # ...and one still processing this long after Heretto started it is failed. Time spent
    # waiting in the queue does not count towards this.
    publish_run_timeout_seconds: int = 7200      # 2 hours

    # Bundle delivery poller
    delivery_poll_interval_seconds: int = 60
    delivery_max_poll_attempts: int = 60  # 60 × 60 s ≈ 1 hour ceiling


@lru_cache
def get_settings() -> AppSettings:
    return AppSettings()

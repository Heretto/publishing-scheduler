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
    # A run missed because the app was down is still run if it comes back within this
    # long (otherwise a restart at the wrong minute silently loses a weekly publish).
    scheduler_misfire_grace_seconds: int = 3600
    # Schedule runs allowed to prepare and submit at once; the rest wait their turn. Each
    # running one holds a database connection and makes a stream of Heretto calls.
    max_concurrent_runs: int = 8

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

    # Access control. Changing schedules, delivery targets and exclusions, and running a
    # schedule, needs an organization admin unless this is switched on.
    members_can_edit: bool = False

    # Which Heretto hosts a connection may point at: comma-separated domain suffixes, or
    # empty for any public host. A connection that can be pointed anywhere would send its
    # API token to wherever it is pointed.
    heretto_allowed_hosts: str = "heretto.com"

    # Proxies whose X-Forwarded-For header is believed (comma-separated networks). The header
    # is only read when the request came from one of these; from anyone else it is ignored,
    # since a client can write anything into it.
    trusted_proxies: str = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128"

    # SQLite tuning (ignored for other databases): WAL lets readers and the writer work
    # at the same time, and the busy timeout makes a contended write wait, not fail.
    sqlite_wal: bool = True
    sqlite_busy_timeout_ms: int = 30000

    # Serve /docs, /redoc and /openapi.json. Off in production.
    enable_api_docs: bool = False

    # Status-based publishing gates trust a cached status only if it is this recent (seconds);
    # otherwise the document's status is read from Heretto.
    status_check_max_age_seconds: int = 300

    # Bundle delivery
    # Allow SFTP targets on private/loopback addresses (an SFTP server inside your own network).
    delivery_allow_private_hosts: bool = False
    delivery_upload_timeout_seconds: int = 1800
    delivery_max_bundle_bytes: int = 5 * 1024 ** 3        # refuse to download more than this
    repack_max_uncompressed_bytes: int = 20 * 1024 ** 3   # refuse to repack more than this
    repack_max_files: int = 200_000

    # Bundle delivery poller
    delivery_poll_interval_seconds: int = 60
    delivery_max_poll_attempts: int = 60  # 60 × 60 s ≈ 1 hour ceiling


@lru_cache
def get_settings() -> AppSettings:
    return AppSettings()

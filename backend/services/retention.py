"""Pruning of old job history."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import JobHistory, PendingDelivery

logger = logging.getLogger(__name__)


def prune_old_jobs(db: Session, retention_days: int) -> int:
    """Delete finished jobs older than *retention_days*, with their deliveries. Returns the job count.

    Dependent rows are removed explicitly. The database does not enforce the foreign keys
    (see db_tuning), and a bulk delete bypasses the ORM's own cascade, so relying on either
    left delivery rows pointing at jobs that no longer existed. A job still ``running`` is
    never pruned, however old: it is waiting on Heretto.
    """
    cutoff = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=retention_days
    )
    old = select(JobHistory.id).where(JobHistory.started_at < cutoff, JobHistory.status != "running")
    db.query(PendingDelivery).filter(PendingDelivery.job_history_id.in_(old)).delete(synchronize_session=False)
    deleted = (
        db.query(JobHistory)
        .filter(JobHistory.started_at < cutoff, JobHistory.status != "running")
        .delete(synchronize_session=False)
    )
    # Rows orphaned by earlier prunes, before they cleaned up after themselves.
    orphans = (
        db.query(PendingDelivery)
        .filter(~PendingDelivery.job_history_id.in_(select(JobHistory.id)))
        .delete(synchronize_session=False)
    )
    db.commit()
    if deleted or orphans:
        logger.info("Pruned %d old job(s) and %d orphaned delivery row(s)", deleted, orphans)
    return deleted

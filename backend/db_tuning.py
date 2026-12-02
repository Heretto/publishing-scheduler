"""SQLite connection tuning.

hop-core creates the engine with SQLAlchemy's defaults, which for SQLite means the
rollback journal (readers and the writer block each other) and a 5 second busy timeout.
Under a burst of runs plus the two pollers that produces "database is locked" errors, so
every new connection is set to WAL mode with a longer busy timeout.

Foreign-key enforcement is deliberately NOT switched on: schedules.org_id is stored in a
different UUID format from hop-core's organizations.id, so every insert would fail it.
Deleting dependent rows is done explicitly instead.
"""

import logging

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def apply_sqlite_pragmas(engine: Engine, wal: bool = True, busy_timeout_ms: int = 30000) -> bool:
    """Tune *engine* if it is SQLite. Returns True when it was applied."""
    if engine.dialect.name != "sqlite":
        return False

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _record):  # pragma: no cover - exercised via the engine
        cursor = dbapi_connection.cursor()
        try:
            if wal:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        except Exception as exc:  # e.g. a read-only or in-memory database
            logger.warning("Could not apply SQLite pragmas: %s", exc)
        finally:
            cursor.close()

    # Pooled connections opened before the listener existed would miss the pragmas.
    engine.dispose()
    logger.info("SQLite tuned: WAL=%s, busy_timeout=%dms", wal, busy_timeout_ms)
    return True

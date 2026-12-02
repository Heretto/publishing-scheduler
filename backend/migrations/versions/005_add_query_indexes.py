"""Add indexes the pollers, job list, dashboard and pruning rely on.

Revision ID: 005
"""
revision = "005"
down_revision = "004"

from alembic import op
from sqlalchemy import inspect

# (table, index name, columns)
_INDEXES = [
    ("job_history", "ix_job_history_status", ["status"]),
    ("job_history", "ix_job_history_started_at", ["started_at"]),
    ("job_history", "ix_job_history_schedule_started", ["schedule_id", "started_at"]),
    ("pending_deliveries", "ix_pending_deliveries_status", ["status"]),
]


def upgrade():
    # A fresh database gets these from create_all() before migrations run, so only add the
    # ones that are missing.
    inspector = inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())
    for table, name, columns in _INDEXES:
        if table not in existing_tables:
            continue
        if name not in {ix["name"] for ix in inspector.get_indexes(table)}:
            op.create_index(name, table, columns)


def downgrade():
    inspector = inspect(op.get_bind())
    for table, name, _columns in reversed(_INDEXES):
        if table in inspector.get_table_names() and name in {ix["name"] for ix in inspector.get_indexes(table)}:
            op.drop_index(name, table_name=table)

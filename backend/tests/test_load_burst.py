"""A day's worth of schedules firing at the same moment, against the real connection pool.

Before the fix, each run held a pooled database connection for the whole time it spent
talking to Heretto. The pool allows 15, so with 40 schedules firing together 25 blocked, and
anything waiting more than 30 seconds failed (taking the API and both pollers down with it).
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine

from hop_core import db as hop_db
from hop_core.db import Base
import hop_core.models  # noqa: F401
import models  # noqa: F401
from models import JobHistory, Schedule
from services.job_executor import JobExecutorService

N_SCHEDULES = 40


@pytest.fixture
def real_db(tmp_path):
    """hop-core's engine pointed at a temporary SQLite file, restored afterwards."""
    saved = (hop_db._engine, hop_db._SessionLocal)
    hop_db.init_engine(f"sqlite:///{tmp_path}/burst.db")
    Base.metadata.create_all(bind=hop_db.get_engine())
    yield hop_db.get_engine(), hop_db.get_session_factory()
    hop_db.get_engine().dispose()
    hop_db._engine, hop_db._SessionLocal = saved


@pytest.mark.asyncio
async def test_forty_schedules_firing_at_once_all_run_without_exhausting_the_pool(real_db, heretto_conn, mock_settings):
    engine, Session = real_db
    mock_settings.max_concurrent_runs = 8
    ids = []
    seed = Session()
    for i in range(N_SCHEDULES):
        s = Schedule(org_id=str(uuid.uuid4()), name=f"s{i}", cron_expression="0 3 * * 0", scenario_id='["44"]',
                     document_ids=json.dumps([f"map-{i}-{j}" for j in range(4)]))
        seed.add(s)
        seed.flush()
        ids.append(str(s.id))
    seed.commit()
    seed.close()

    checked_out_while_waiting_on_heretto = []

    async def slow_heretto_lookup(doc_id):
        checked_out_while_waiting_on_heretto.append(engine.pool.checkedout())
        await asyncio.sleep(0.05)               # a Heretto round trip
        return {"title": doc_id}

    client = MagicMock(get_scenarios=AsyncMock(return_value=[]),
                       trigger_publishing_job=AsyncMock(side_effect=lambda **kw: [
                           {"id": f"pub-{kw['document_ids'][0]}", "fileId": kw["document_ids"][0]}]))
    ccms = MagicMock(get_document_info=AsyncMock(side_effect=slow_heretto_lookup),
                     get_document_locales=AsyncMock(return_value=[]), get_ditamaps_in_folder=AsyncMock(return_value=[]),
                     get_document_status=AsyncMock(return_value=""))

    svc = JobExecutorService()

    async def run(schedule_id):
        db = Session()
        try:
            return await svc.execute(schedule_id, db)
        finally:
            db.close()

    with patch("services.job_executor.get_heretto_connection", return_value=heretto_conn), \
         patch("services.job_executor.HerettoClient", return_value=client), \
         patch("services.job_executor.HerettoCcmsClient", return_value=ccms):
        results = await asyncio.wait_for(asyncio.gather(*(run(i) for i in ids)), timeout=60)

    check = Session()
    try:
        jobs = check.query(JobHistory).all()
        assert len(results) == N_SCHEDULES and len(jobs) == N_SCHEDULES
        assert {j.status for j in jobs} == {"running"}              # all submitted, now waiting on Heretto
        assert sum(len(json.loads(j.publish_jobs)) for j in jobs) == N_SCHEDULES * 4
    finally:
        check.close()

    # The point of the fix: while a run waits on Heretto it holds no connection, so a burst
    # cannot use up the pool however long Heretto takes.
    assert checked_out_while_waiting_on_heretto, "the lookups should have run"
    assert max(checked_out_while_waiting_on_heretto) <= 1, max(checked_out_while_waiting_on_heretto)
    assert engine.pool.checkedout() == 0

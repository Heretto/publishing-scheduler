"""A small app around the real routers, with only authentication replaced."""

import uuid
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from hop_core.api.dependencies import CurrentUserContext, get_current_user_context
from hop_core.db import Base, get_db
import hop_core.models  # noqa: F401  (registers hop-core's tables)
import models  # noqa: F401

from http_safety import safe_validation_errors
from limiter import limiter, setup_limiter
from hop_core.models.enums import OrganizationRole

ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


def make_client(tmp_path, routers, role=OrganizationRole.ADMIN):
    """Return (client, session_factory). Requests act as a member of ORG_ID with *role*."""
    engine = create_engine(f"sqlite:///{tmp_path}/api.db")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False)

    app = FastAPI()
    setup_limiter(app)
    limiter.reset()

    @app.exception_handler(RequestValidationError)
    async def _validation(request, exc):
        return JSONResponse(status_code=422, content={"detail": safe_validation_errors(exc)})

    for router in routers:
        app.include_router(router, prefix="/api/v1")

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_context] = lambda: CurrentUserContext(
        user=MagicMock(is_active=True), organization_id=ORG_ID, organization_role=role,
    )
    return TestClient(app, raise_server_exceptions=False), Session


SCHEDULE = {
    "name": "Weekly", "cron_expression": "0 22 * * 0", "scenario_ids": ["44"],
    "document_ids": ["30e733ae-4caa-4e12-8777-cdf883b5f0f1"],
}

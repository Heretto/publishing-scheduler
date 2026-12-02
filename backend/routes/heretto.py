"""Heretto proxy routes — deployments, scenarios, CCMS browsing."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from hop_core.api.dependencies import CurrentUserContext, get_current_active_user_with_org
from hop_core.db import get_db

from clients.heretto import HerettoClient
from clients.heretto_ccms import HerettoCcmsClient
from limiter import limiter
from validation import SAFE_ID_PATTERN, safe_ids
from services import status_cache
from services.heretto_connection import Conn, NoHerettoConnection, get_heretto_connection

router = APIRouter(prefix="/scheduler/heretto", tags=["heretto"])

OrgCtx = Annotated[CurrentUserContext, Depends(get_current_active_user_with_org)]
DB = Annotated[Session, Depends(get_db)]


# An id, branch or similar value that ends up in a Heretto URL: a plain id only.
IdPath = Path(pattern=SAFE_ID_PATTERN)
Branch = Query(None, pattern=SAFE_ID_PATTERN)


class SearchBody(BaseModel):
    queryString: str = Field("", max_length=1000)
    searchResultType: str = Field("FILES_ONLY", pattern=r"^[A-Z_]{1,50}$")
    branch: str | None = Field(None, max_length=255, pattern=SAFE_ID_PATTERN)
    foldersToSearch: dict[str, bool] | None = Field(None, max_length=50)
    startOffset: int = Field(0, ge=0)
    endOffset: int = Field(50, ge=1, le=200)
    statusFilter: str | None = Field(None, max_length=255)

    @field_validator("foldersToSearch", mode="after")
    @classmethod
    def check_folder_paths(cls, v: dict[str, bool] | None) -> dict[str, bool] | None:
        if v is not None and any(len(k) > 1024 for k in v):
            raise ValueError("A folder path to search is too long")
        return v


class LocalesBody(BaseModel):
    document_ids: list[str] = Field(..., max_length=200)

    @field_validator("document_ids", mode="after")
    @classmethod
    def check_ids(cls, v: list[str]) -> list[str]:
        return safe_ids(v, "document id")


@router.get("/deployments")
async def list_deployments(conn: Conn):
    return await HerettoClient(conn).get_deployments()


@router.get("/scenarios")
async def list_scenarios(conn: Conn):
    return await HerettoClient(conn).get_scenarios()


@router.get("/scenarios/{scenario_id}/parameters")
async def get_scenario_parameters(conn: Conn, scenario_id: str = IdPath):
    return await HerettoClient(conn).get_scenario_parameters(scenario_id)


@router.get("/releases")
async def list_releases(conn: Conn):
    return await HerettoClient(conn).get_releases()


@router.get("/ccms/branches")
async def list_branches(conn: Conn):
    return await HerettoCcmsClient(conn).get_branches()


@router.get("/ccms/root")
async def get_root_folder(conn: Conn, branch: str | None = Branch):
    return await HerettoCcmsClient(conn).get_root_folder(branch)


@router.post("/ccms/locales")
@limiter.limit("60/minute")
async def get_locales_for_documents(request: Request, body: LocalesBody, conn: Conn):
    return await HerettoCcmsClient(conn).get_locales_for_documents(body.document_ids)


@router.get("/ccms/folders/search")
@limiter.limit("60/minute")
async def search_folders(
    request: Request,
    conn: Conn,
    q: str = Query(alias="q", default="", max_length=255),
    branch: str | None = Branch,
):
    return await HerettoCcmsClient(conn).search_folders(q, branch)


@router.get("/ccms/folders/{folder_id}")
@limiter.limit("120/minute")
async def get_folder_contents(request: Request, conn: Conn, folder_id: str = IdPath):
    return await HerettoCcmsClient(conn).get_folder_contents(folder_id)


@router.get("/ccms/documents/{doc_id}/releases")
@limiter.limit("120/minute")
async def get_document_releases(request: Request, conn: Conn, doc_id: str = IdPath):
    return await HerettoCcmsClient(conn).get_releases_for_document(doc_id)


@router.get("/ccms/documents/{doc_id}")
@limiter.limit("120/minute")
async def get_document_info(request: Request, conn: Conn, doc_id: str = IdPath):
    return await HerettoCcmsClient(conn).get_document_info(doc_id)


@router.post("/ccms/search")
@limiter.limit("60/minute")
async def search_documents(request: Request, body: SearchBody, conn: Conn):
    drilldowns = [["status", body.statusFilter]] if body.statusFilter else None
    return await HerettoCcmsClient(conn).search_documents(
        query_string=body.queryString,
        search_result_type=body.searchResultType,
        branch=body.branch,
        folders_to_search=body.foldersToSearch,
        start_offset=body.startOffset,
        end_offset=body.endOffset,
        drilldowns=drilldowns,
    )


@router.get("/ccms/metadata/status-values")
async def get_status_values(ctx: OrgCtx, db: DB, conn: Conn, branch: str | None = Branch):
    from models import StatusValueExclusion
    org_id = str(ctx.organization_id)
    excluded = {
        row.value
        for row in db.query(StatusValueExclusion.value)
            .filter(StatusValueExclusion.org_id == org_id)
            .all()
    }

    if status_cache.is_ready(conn.id):
        values = status_cache.get_distinct_values(conn.id)
    else:
        status_cache.ensure_loading(conn)
        values = await HerettoCcmsClient(conn).get_status_values(branch)

    return [v for v in values if v not in excluded]


@router.get("/ccms/documents/{doc_id}/status")
async def get_document_status(conn: Conn, doc_id: str = IdPath):
    cached = status_cache.get(conn.id, doc_id)
    if cached is not None:
        return {"status": cached}
    status_cache.ensure_loading(conn)
    return {"status": await HerettoCcmsClient(conn).get_document_status(doc_id)}


@router.get("/connection")
async def get_connection(ctx: OrgCtx, db: DB):
    """The Heretto connection this organization's schedules use.

    Always 200, so the Settings page can show "not connected" inline rather
    than as an error.
    """
    try:
        conn = get_heretto_connection(ctx.organization_id, db)
    except NoHerettoConnection as exc:
        return {"connected": False, "message": str(exc)}
    return {"connected": True, "id": conn.id, "name": conn.name, "host": conn.host}

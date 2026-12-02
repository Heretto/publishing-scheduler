"""Heretto publishing API client."""

import httpx
import logging
from fastapi import HTTPException
from typing import Any

from clients.http import segment, shared_client
from services.heretto_connection import HerettoConnection

logger = logging.getLogger(__name__)


class HerettoAPIError(HTTPException):
    """An HTTP error from Heretto, remembering the status Heretto actually returned.

    ``status_code`` is what this API tells its own caller (often a generic 502), while
    ``upstream_status`` lets a retry tell a temporary failure from a permanent one.
    """

    def __init__(self, status_code: int, detail: str, upstream_status: int):
        super().__init__(status_code=status_code, detail=detail)
        self.upstream_status = upstream_status


# Heretto answers like this when the request itself is wrong; asking again cannot help.
PERMANENT_UPSTREAM_STATUSES = frozenset({400, 401, 403, 404, 405, 409, 410, 422})


def is_permanent_failure(exc: BaseException) -> bool:
    """True when retrying *exc* is pointless (a rejected or missing request, not a hiccup)."""
    return getattr(exc, "upstream_status", None) in PERMANENT_UPSTREAM_STATUSES


def _heretto_exc(exc: httpx.HTTPStatusError) -> HerettoAPIError:
    status = exc.response.status_code
    try:
        body = exc.response.text[:500].strip()
    except Exception:
        body = ""
    if body:
        logger.debug("Heretto API %d response body: %s", status, body)
    if status == 401:
        return HerettoAPIError(502, "Heretto API: authentication failed", status)
    if status == 403:
        return HerettoAPIError(502, "Heretto API: access forbidden", status)
    if status == 404:
        return HerettoAPIError(404, "Heretto API: resource not found", status)
    return HerettoAPIError(502, f"Heretto API error ({status})", status)


class HerettoClient:
    def __init__(self, conn: HerettoConnection):
        self._base_url = conn.api_base_url
        self._auth = conn.auth

    def _client(self):
        return shared_client(self._base_url, self._auth, {"Content-Type": "application/json"})

    async def get_deployments(self) -> list[dict]:
        async with self._client() as c:
            r = await c.get("/deployments")
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _heretto_exc(exc) from exc
            data = r.json()
            items: list[dict] = data if isinstance(data, list) else data.get("content", [])
            return [
                {**d, "id": str(d.get("id") or d.get("deploymentIdentifier") or ""),
                 "name": str(d.get("name") or "")}
                for d in items
            ]

    async def get_scenarios(self) -> list[dict]:
        async with self._client() as c:
            r = await c.get("/publishes/scenarios")
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _heretto_exc(exc) from exc
            data = r.json()
            items: list[dict] = data if isinstance(data, list) else data.get("content", [])
            # Normalise id to str — the Heretto API returns integer IDs
            return [{**s, "id": str(s.get("id") or ""), "name": str(s.get("name") or "")}
                    for s in items]

    async def get_releases(self) -> list[dict]:
        async with self._client() as c:
            r = await c.get("/releases")
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _heretto_exc(exc) from exc
            return r.json()

    async def get_scenario_parameters(self, scenario_id: str) -> list[dict]:
        async with self._client() as c:
            r = await c.get(f"/publishes/scenarios/{segment(scenario_id)}/parameters")
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _heretto_exc(exc) from exc
            data = r.json()
            params = data if isinstance(data, list) else data.get("content", [])
            logger.debug("Scenario %s parameters (raw): %s", scenario_id, params)
            return params

    async def get_publish_status(self, file_id: str, publish_id: str) -> dict:
        """State of one publish in Heretto, normalised.

        GET /files/{fileId}/publishes/{publishId}. Heretto's ``status.status`` is
        ADDED / QUEUED / IN_PROGRESS / WAITING until the publish is DONE, and
        ``status.result`` (SUCCESS / FAIL) is only set once it is.
        """
        async with self._client() as c:
            r = await c.get(f"/files/{segment(file_id)}/publishes/{segment(publish_id)}")
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _heretto_exc(exc) from exc
            data = r.json()
        status = data.get("status") or {}
        if isinstance(status, str):  # defensive: tolerate a flat status string
            status = {"status": status}
        return {
            "state": str(status.get("status") or "").upper(),
            "result": (str(status["result"]).upper() if status.get("result") else None),
            "message": str(status.get("description") or ""),
        }

    async def trigger_publishing_job(
        self,
        scenario_id: str,
        deployment_id: str,
        document_ids: list[str],
        parameters: list[dict] | None = None,
    ) -> list[dict]:
        if not document_ids:
            raise ValueError("At least one document ID is required to trigger a publish")

        def _coerce_param_value(v: Any) -> str:
            if isinstance(v, list):
                return ",".join(str(x) for x in v)
            return str(v) if v is not None else ""

        results = []
        async with self._client() as c:
            for file_id in document_ids:
                # Merge all parameters into a single key-value object
                merged_params: dict = {}
                for p in (parameters or []):
                    v = p.get("value")
                    # Skip parameters with no meaningful value — sending empty strings
                    # or empty lists would override scenario defaults with nothing.
                    if v is None or v == [] or v == "":
                        continue
                    merged_params[p["name"]] = _coerce_param_value(v)
                body = {
                    "scenario": int(scenario_id),
                    "description": "",
                    "parameters": [merged_params] if merged_params else [],
                }
                logger.debug(
                    "Heretto publish POST /files/%s/publishes scenario=%s",
                    file_id, scenario_id,
                )
                r = await c.post(f"/files/{segment(file_id)}/publishes", json=body)
                logger.debug("Heretto publish response: status=%d", r.status_code)
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise _heretto_exc(exc) from exc
                data = r.json()
                results.append({
                    **data,
                    "id": str(data.get("id") or data.get("jobId") or ""),
                    "status": str(data.get("status") or "submitted"),
                    "fileId": file_id,
                })
        return results

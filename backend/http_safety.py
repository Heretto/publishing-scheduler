"""Small response-safety helpers used by the application's middleware and handlers."""

import re
import uuid

from fastapi.exceptions import RequestValidationError

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def request_id_for(supplied: str | None) -> str:
    """The id to attach to a response: the client's own if it looks like one, else a new one.

    An unchecked value was echoed straight into a response header and the logs, so a client
    could put anything there, of any length.
    """
    supplied = supplied or ""
    return supplied if _REQUEST_ID_RE.fullmatch(supplied) else str(uuid.uuid4())


def safe_validation_errors(exc: RequestValidationError) -> list[dict]:
    """The validation errors without the values that were submitted.

    FastAPI includes each offending value as ``input``, which for a delivery target or a
    credential means the password or API token, in the response and in the debug log.
    """
    return [{"type": e.get("type"), "loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]

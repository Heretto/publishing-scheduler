"""Input rules shared by the API routes.

Ids and names from a request end up in URLs sent to Heretto and in values sent as publish
parameters. Accepting only the characters real ids contain closes off path tricks such as
``../`` and ``?`` before they get that far, and bounding sizes stops one request from
filling the database.
"""

import json
import re

# Heretto ids are UUIDs or integers; locale codes, branch names and release ids fit too.
SAFE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,254}$"
_SAFE_ID_RE = re.compile(SAFE_ID_PATTERN)
_PARAM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}$")

MAX_DOCUMENT_RELEASES = 500
MAX_PARAMETER_KEYS = 20
MAX_PARAMETER_LIST = 1000
MAX_PARAMETER_TEXT = 4096
MAX_PARAMETERS_JSON = 200_000


def safe_id(value: str, what: str = "id") -> str:
    """*value* if it is a plain id, else ValueError."""
    if not isinstance(value, str) or not _SAFE_ID_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"{what} may only contain letters, digits and . _ : @ - (and must not contain '..')")
    return value


def safe_ids(values: list[str], what: str = "id", allow_empty: bool = False) -> list[str]:
    for v in values:
        if allow_empty and v == "":
            continue
        safe_id(v, what)
    return values


def safe_release_map(releases: dict[str, str]) -> dict[str, str]:
    if len(releases) > MAX_DOCUMENT_RELEASES:
        raise ValueError(f"At most {MAX_DOCUMENT_RELEASES} pinned releases are allowed")
    for key, value in releases.items():
        safe_id(key, "release map id")
        safe_id(value, "release id")
    return releases


def safe_publish_parameters(sets: list[list[dict]]) -> list[list[dict]]:
    """Each parameter needs a plain name and a scalar or list-of-scalars value, within size limits."""
    total = 0
    for parameter_set in sets:
        for param in parameter_set:
            name = param.get("name")
            if not isinstance(name, str) or not _PARAM_NAME_RE.fullmatch(name):
                raise ValueError("Every publish parameter needs a name of letters, digits and . _ : -")
            if len(param) > MAX_PARAMETER_KEYS:
                raise ValueError(f"A publish parameter may have at most {MAX_PARAMETER_KEYS} fields")
            for value in param.values():
                if isinstance(value, dict):
                    raise ValueError("Publish parameter fields cannot be objects")
                if isinstance(value, list):
                    if len(value) > MAX_PARAMETER_LIST or any(isinstance(i, (dict, list)) for i in value):
                        raise ValueError("A publish parameter list is too long or nested")
                    value = [i for i in value if isinstance(i, str)]
                    if any(len(i) > MAX_PARAMETER_TEXT for i in value):
                        raise ValueError("A publish parameter value is too long")
                elif isinstance(value, str) and len(value) > MAX_PARAMETER_TEXT:
                    raise ValueError("A publish parameter value is too long")
            total += len(json.dumps(param))
    if total > MAX_PARAMETERS_JSON:
        raise ValueError("The publish parameters are too large")
    return sets

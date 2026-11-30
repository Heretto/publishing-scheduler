"""Bundle filename templates for deliveries.

A delivery target can carry a ``filename_template`` such as
``AcmeDocs_{document}``. Fixed text is kept as typed and each
``{token}`` is filled in per publish, so every map delivered by one schedule gets
its own name. An empty template keeps the original ``<document>_<timestamp>.zip``
naming.
"""

import re
from datetime import datetime

# What each token means. Document, ditaval, scenario and locale vary per publish,
# which is what keeps the maps of one schedule from overwriting each other.
TOKENS: dict[str, str] = {
    "document": "Map name, without the file extension",
    "ditaval": "DITAVAL file name, without the extension",
    "schedule": "Schedule name",
    "scenario": "Publishing scenario name",
    "locale": "Locale, or 'source'",
    "date": "UTC date, YYYYMMDD",
    "timestamp": "UTC date and time, YYYYMMDDThhmmssZ",
    "job_id": "First 8 characters of the job id",
}

MAX_FILENAME_LENGTH = 200

_TOKEN_RE = re.compile(r"\{([^{}]*)\}")
_UNSAFE_RE = re.compile(r"[^\w.\-]")
_EXTENSION_RE = re.compile(r"\.(ditamap|dita|ditaval|xml)$", re.IGNORECASE)
_FILE_PARAM_TYPES = {"file_picker", "file_uuid_picker"}


def unknown_tokens(template: str) -> list[str]:
    """Names used as ``{token}`` in *template* that are not supported, in order of appearance."""
    seen: list[str] = []
    for name in _TOKEN_RE.findall(template or ""):
        if name not in TOKENS and name not in seen:
            seen.append(name)
    return seen


def validate_template(template: str) -> str:
    """Return *template* stripped, or raise ValueError describing what is wrong with it."""
    template = (template or "").strip()
    bad = unknown_tokens(template)
    if bad:
        names = ", ".join("{" + b + "}" for b in bad)
        raise ValueError(f"Unknown filename token(s): {names}. Supported: " + ", ".join("{" + t + "}" for t in TOKENS))
    leftover = _TOKEN_RE.sub("", template)
    if "{" in leftover or "}" in leftover:
        raise ValueError("Filename template has an unmatched '{' or '}'")
    return template


def strip_extension(name: str) -> str:
    """``lm_Guide.ditamap`` -> ``lm_Guide``."""
    return _EXTENSION_RE.sub("", name or "")


def _clean(text: str) -> str:
    """Make *text* safe to use inside a remote filename."""
    return _UNSAFE_RE.sub("_", text)


def render_bundle_filename(template: str, values: dict[str, str]) -> str:
    """Fill *template* with *values* and return a safe ``.zip`` filename.

    Raises ValueError if the template is invalid or renders to nothing.
    """
    template = validate_template(template)
    pieces: list[str] = []
    position = 0
    for match in _TOKEN_RE.finditer(template):
        pieces.append(_clean(template[position:match.start()]))
        pieces.append(_clean(str(values.get(match.group(1), ""))))
        position = match.end()
    pieces.append(_clean(template[position:]))

    stem = "".join(pieces)
    stem = re.sub(r"\.zip$", "", stem, flags=re.IGNORECASE)
    stem = stem.replace("..", "_").lstrip(".")  # no hidden files, no path tricks
    stem = stem[: MAX_FILENAME_LENGTH - len(".zip")]
    if not stem.strip("_-."):
        raise ValueError("Filename template produced an empty name")
    return f"{stem}.zip"


def timestamp_values(now: datetime) -> dict[str, str]:
    """The ``{date}`` and ``{timestamp}`` token values for *now* (UTC)."""
    return {"date": now.strftime("%Y%m%d"), "timestamp": now.strftime("%Y%m%dT%H%M%SZ")}


def ditaval_ids_from_params(params: list[dict] | None) -> list[str]:
    """File ids of the DITAVAL parameters in one publish's parameter list.

    A DITAVAL is a file-picker parameter named ``args.filter`` or whose display
    name mentions "ditaval". Mirrors the frontend's ``extractDitavalIds``.
    """
    ids: list[str] = []
    for p in params or []:
        if not isinstance(p, dict) or str(p.get("type") or "") not in _FILE_PARAM_TYPES:
            continue
        if p.get("name") != "args.filter" and not re.search("ditaval", str(p.get("displayName") or ""), re.IGNORECASE):
            continue
        value = p.get("value")
        if isinstance(value, str) and value and value not in ids:
            ids.append(value)
    return ids

"""Keep diagnostics safe and arbitrary remote documents representable in Postgres."""

from __future__ import annotations

import re
from typing import Any

from litwatch.core.privacy import diagnostic

# Only match the status in a known adapter's prefix. Zotero and Notion append
# remote response text, which can itself quote an unrelated HTTP status.
_STATUS = re.compile(
    r"^(?:(?:ZoteroError|GoneError|WebDAVError|NotionError): (?:GET|POST|PUT|PATCH|DELETE) \S+: "
    r"|RuntimeError: the webhook answered HTTP |the archive: archive HTTP "
    r"|(?:finding the deep job|following the deep job|submitting failed): "
    r"(?:Client|Server) error ')"
    r"([1-5][0-9]{2})\b"
)


def transport_failure(operation: str, error: str) -> str:
    """Keep the operation and a known transport cause without copying URLs or replies."""
    if status := _STATUS.match(error):
        return f"{operation} (HTTP {status[1]})"
    if re.match(r"(?:Read|Write|Connect|Pool)?Timeout(?:Error)?:", error):
        return f"{operation} (timeout)"
    if error.startswith("ConnectError:"):
        return f"{operation} (connection failed)"
    return operation


def stored(text: str, limit: int | None = 2000) -> str:
    """Sanitize a diagnostic before truncating it to at most `limit` characters (None, all of it):
    PostgreSQL refuses a NUL, and the database's encoding a lone surrogate, so the write that
    records a failure would fail itself and leave nothing to retry."""
    return _clean(diagnostic(text))[:limit]


def _clean(text: str) -> str:
    return text.replace("\x00", "�").encode("utf-8", "replace").decode("utf-8")


def stored_json(value: Any) -> Any:
    """`value` as a JSONB column takes it: every string in it, keys included, cleaned whole,
    since JSONB refuses the same characters a text column does."""
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, dict):
        return {stored_json(k): stored_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [stored_json(v) for v in value]
    return value

"""Keep diagnostics safe and arbitrary remote documents representable in Postgres."""

from __future__ import annotations

from typing import Any

from litwatch.core.privacy import diagnostic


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

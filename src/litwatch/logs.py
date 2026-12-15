"""Logging for the CLI and the service: plain lines by default, or one JSON object per line with
`LITWATCH_LOG_FORMAT=json`, as the image sets (the homelab's telemetry convention: `ts`, `level`,
`msg`, and `component`, the logger's name; a record's `fields`, given as `extra={"fields": ...}`,
join the object as context fields)."""

from __future__ import annotations

import json
import logging
import os
import traceback
from copy import copy
from datetime import UTC, datetime

from litwatch.core.privacy import diagnostic, fields

# The convention's level names.
LEVELS = {"WARNING": "warn", "CRITICAL": "error"}


def _diagnostic(text: str, record: logging.LogRecord) -> str:
    safe = diagnostic(text)
    if safe != text and record.exc_info and (exc := record.exc_info[1]) is not None:
        # Recover frame locations without source lines or locals. Even the first
        # line of a private exception may repeat a credential labelled later.
        frames = [
            f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
            for frame in traceback.extract_tb(record.exc_info[2])
        ]
        message = "".join(traceback.format_exception_only(exc)).rstrip("\n")
        summary = diagnostic(message)
        if summary != message:
            summary = f"{type(exc).__name__}: {summary}"
        return "\n".join([safe, *frames, summary])
    return safe


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _diagnostic(super().format(record), record)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": LEVELS.get(record.levelname, record.levelname.lower()),
            "msg": record.getMessage(),
            "component": record.name,
        }
        line |= getattr(record, "fields", {})
        line = fields(line)
        if record.exc_info:
            line["error"] = _diagnostic(self.formatException(record.exc_info), record)
        return json.dumps(line, ensure_ascii=False)


def _operational(record: logging.LogRecord) -> bool | logging.LogRecord:
    # SDKs can enable request and header logging after setup, on first import.
    if record.name.partition(".")[0] in {"anthropic", "openai", "httpx", "httpx2", "httpcore"}:
        return record.levelno >= logging.WARNING
    if record.name == "uvicorn.access":
        # The query may itself be an encoded signed URL shared from the phone.
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return False
        client, method, target, version, status = args
        record = copy(record)
        record.args = (client, method, str(target).partition("?")[0], version, status)
        return record
    return True


def _handler() -> logging.StreamHandler:
    handler = logging.StreamHandler()
    handler.addFilter(_operational)
    if os.environ.get("LITWATCH_LOG_FORMAT", "text").lower() == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(TextFormatter("%(asctime)s %(levelname)s %(message)s"))
    return handler


def setup(level: int = logging.INFO) -> None:
    """Send every logger's records, uvicorn's included, to stderr in the configured format."""
    root = logging.getLogger()
    root.handlers = [_handler()]
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # The MCP SDK logs every stateless request at info; /mcp logs its own line per call.
    logging.getLogger("mcp").setLevel(logging.WARNING)

"""JSON logs as the homelab's telemetry convention names their fields."""

import json
import logging
import sys

import pytest

from litwatch.logs import JsonFormatter, TextFormatter


def test_a_record_is_one_json_object_with_the_conventions_fields():
    record = logging.LogRecord("litwatch.jobs", logging.WARNING, "x.py", 1, "%s left", (3,), None)
    line = json.loads(JsonFormatter().format(record))
    assert line["level"] == "warn"
    assert line["msg"] == "3 left"
    assert line["component"] == "litwatch.jobs"
    assert line["ts"].endswith("+00:00")


def test_a_records_fields_join_the_object_as_context():
    record = logging.LogRecord("litwatch.api.mcp", logging.INFO, "x.py", 1, "done", (), None)
    record.fields = {"event": "mcp.call", "tool": "get_paper", "outcome": "ok"}
    line = json.loads(JsonFormatter().format(record))
    assert (line["msg"], line["event"], line["tool"], line["outcome"]) == (
        "done", "mcp.call", "get_paper", "ok",
    )  # fmt: skip


@pytest.mark.parametrize("formatter", [TextFormatter(), JsonFormatter()])
@pytest.mark.parametrize("chained", [False, True])
def test_traceback_keeps_the_failure_after_a_private_frame(formatter, chained):
    api_key = "private-canary"

    def submit(*, api_key):
        if not chained:
            raise RuntimeError("submission failed")
        try:
            raise ValueError("Authorization: Basic\n" + api_key)
        except ValueError as exc:
            raise RuntimeError(f"failed for {api_key}\naccess_token=\n{api_key}") from exc

    try:
        submit(api_key=api_key)
    except RuntimeError:
        record = logging.LogRecord("test", logging.ERROR, "x", 1, "job failed", (), sys.exc_info())
    text = formatter.format(record)
    assert "private-canary" not in text
    error = json.loads(text)["error"] if isinstance(formatter, JsonFormatter) else text
    assert "test_logs.py" in error
    expected = "[private detail withheld]" if chained else "submission failed"
    assert f"RuntimeError: {expected}" in error

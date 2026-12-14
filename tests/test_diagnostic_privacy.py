"""Account metadata can arrive inside an error, a refusal or a nested SDK exception."""

import json
import logging
import sys
import traceback

import pytest
from psycopg.types.json import Jsonb

from litwatch import store
from litwatch.llm import CallError
from litwatch.logs import JsonFormatter, TextFormatter
from litwatch.store import work
from litwatch.store.text import stored
from tests.conftest import calls, started
from tests.fakes import SdkClient, anthropic_message
from tests.sessions import Session, in_read, in_write
from tests.test_llm import MODELS, REQUEST, gateway
from tests.working import command

SECRET = "private-canary"
ERROR = f"""account: PermissionDeniedError: Error code: 403 - {{'user_id': '{SECRET}'}}"""


PUBLIC = "DBLP 503 for 2610.00001 at https://sparql.dblp.org/sparql?query=paper"
REASON = "The register token: a way to route attention."
OUTPUT = {"gist": "In this model, token=0 marks padding."}


def test_plain_http_diagnostics_and_research_terms_survive():
    assert stored(PUBLIC) == PUBLIC
    assert stored(REASON) == REASON
    signed = "503 for 2610.00001 at https://example.org/file?key=" + SECRET
    safe = TextFormatter("%(levelname)s %(message)s").format(
        logging.LogRecord("test", logging.ERROR, "x", 1, signed, (), None)
    )
    assert safe.startswith("ERROR 503 for 2610.00001") and SECRET not in safe
    assert stored(f"{work.STOPPED}: api_token={SECRET}").startswith(work.STOPPED)


def test_logs_do_not_echo_nested_credentials_or_signed_urls():
    try:
        try:
            raise ValueError("https://example.test/download?X-Amz-Signature=" + SECRET)
        except ValueError as exc:
            raise RuntimeError("Authorization: Bearer " + SECRET) from exc
    except RuntimeError:
        record = logging.LogRecord("test", logging.ERROR, "x", 1, ERROR, (), sys.exc_info())
    record.fields = {"provider": "openrouter", "info": {"user_id": SECRET}, "cost": 0}
    assert SECRET not in TextFormatter().format(record)
    text = JsonFormatter().format(record)
    assert SECRET not in text
    found = json.loads(text)
    assert found["provider"] == "openrouter" and found["cost"] == 0


async def test_validation_trace_does_not_reveal_the_reply(conn: Session, journal):
    raw = json.dumps({"yes": SECRET, "why": "arbitrary text"})
    with pytest.raises(CallError) as caught:
        await gateway(MODELS, SdkClient(anthropic_message(raw)), journal=journal).ask(
            "writer", REQUEST
        )
    assert caught.value.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert (await calls(conn))[0]["error"].startswith("invalid:")


async def test_unsafe_failed_capture_and_provider_observation(conn: Session, journal):
    raw = json.dumps({"yes": "bad", "why": "Authorization: Bearer " + SECRET})
    with pytest.raises(CallError):
        await gateway(MODELS, SdkClient(anthropic_message(raw)), journal=journal, debug=True).ask(
            "writer", REQUEST
        )
    await journal.account_error("openrouter", ERROR)
    assert SECRET not in (await calls(conn))[0]["reply"]
    row = await (
        await conn.execute(
            "SELECT account_error FROM provider_observations WHERE provider='openrouter'"
        )
    ).fetchone()
    assert row["account_error"].startswith("account:") and SECRET not in row["account_error"]


async def test_upgrade_scrubs_old_copies_without_changing_work_or_charges(
    conn: Session, tmp_path, monkeypatch
):
    run = await started(conn, "nightly")
    await conn.execute("UPDATE runs SET error = %s WHERE id = %s", (ERROR, run))
    await conn.execute(
        "INSERT INTO inference_calls(run_id, operation, usage, error, reply) VALUES "
        "(%s, 'check', '{\"cost\":0.01}', 'refused: moderation', %s),"
        "(%s, 'check', '{}', %s, NULL), (%s, 'check', '{}', 'invalid', 'harmless')",
        (run, json.dumps({"metadata": {"user_id": SECRET}}), run, ERROR, run),
    )
    await conn.execute(
        "INSERT INTO provider_observations(provider, account_error) VALUES ('openrouter', %s)",
        (ERROR,),
    )
    item = await (
        await conn.execute(
            "INSERT INTO work_items(kind,key,error,result,state,outcome,ended_at) "
            "VALUES ('command:ping','x',%s,%s,'ended','failed',now()) RETURNING id",
            (ERROR, Jsonb([{"say": ERROR}])),
        )
    ).fetchone()
    await conn.execute(
        "INSERT INTO work_results(work_id,body) VALUES (%s,%s)",
        (item["id"], Jsonb({"say": ERROR, "count": 0})),
    )
    await conn.execute("INSERT INTO runs(kind,error) VALUES ('publications',%s)", (PUBLIC,))
    line = json.dumps(
        {"paper_id": "2610.00001", "cost": 0, "error": ERROR, "reason": REASON, "output": OUTPUT}
    )
    await conn.execute(
        "INSERT INTO work_results(work_id,body) VALUES (%s,%s)",
        (item["id"], Jsonb({"line": line, "to": "out.jsonl"})),
    )
    unsafe = [
        f"OPENROUTER_API_KEY={SECRET}",
        "provider: HTTP 400 " + json.dumps({"message": SECRET, "user_id": SECRET}),
        f"serve stopped while it ran: api_token={SECRET}",
        f"https://host.example/file?X-Amz-Signature={SECRET}",
        f"account: user_id {SECRET}",
        f"provider: Authorization: Bearer {SECRET}",
    ]
    for message in unsafe:
        assert SECRET not in stored(message)
        await conn.execute("INSERT INTO runs(kind,error) VALUES ('test',%s)", (message,))
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    for query in (
        "SELECT error FROM runs",
        "SELECT account_error FROM provider_observations",
        "SELECT error, result FROM work_items",
        "SELECT error,reply FROM inference_calls",
    ):
        assert SECRET not in str(await (await conn.execute(query)).fetchall())
    [(_, body), (_, progress)] = await in_read(conn, work.results, item["id"])
    assert SECRET not in str(progress)
    record = json.loads(progress["line"])
    assert record["reason"] == REASON and record["output"] == OUTPUT
    public = await (
        await conn.execute("SELECT error FROM runs WHERE kind='publications'")
    ).fetchone()
    assert public["error"] == PUBLIC
    assert record["paper_id"] == "2610.00001" and record["cost"] == 0
    assert SECRET not in str(body) and body["count"] == 0
    refusal, error, benign = await calls(conn)
    assert refusal["error"] == "refused: moderation" and refusal["usage"]["cost"] == 0.01
    assert error["error"].startswith("account:")
    assert benign["reply"] == "harmless"
    assert await store.migrate(conn) == []
    replay = await command(conn, tmp_path, monkeypatch, "work", "follow", str(item["id"]))
    assert replay.exit_code == 1 and "failed: account:" in replay.output
    assert SECRET not in replay.output and SECRET not in (tmp_path / "out.jsonl").read_text()


async def test_new_command_progress_preserves_the_evaluation_line(conn: Session):
    await conn.execute("INSERT INTO work_items(kind,key) VALUES ('command:classify','eval')")
    item = await in_read(conn, work.get, 1)
    assert item
    raw = {"paper_id": "2610.00001", "cost": 0, "error": ERROR, "reason": REASON, "output": OUTPUT}
    await in_write(conn, work.put_result, item, {"to": "progress", "line": json.dumps(raw)})
    [(_, body)] = await in_read(conn, work.results, item.id)
    assert SECRET not in str(body) and body["to"] == "progress"
    kept = json.loads(body["line"])
    assert kept["reason"] == REASON and kept["output"] == OUTPUT
    assert kept["paper_id"] == raw["paper_id"] and kept["cost"] == 0
    assert kept["error"].startswith("account:")

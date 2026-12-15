"""Account metadata can arrive inside an error, a refusal or a nested SDK exception."""

import json
import logging
import sys
import traceback

import pytest
from psycopg.types.json import Jsonb

from litwatch import logs, store
from litwatch.llm import CallError
from litwatch.logs import JsonFormatter, TextFormatter
from litwatch.quality import briefs
from litwatch.store import integrations, runs, work
from litwatch.store.text import stored
from tests.conftest import calls, started
from tests.fakes import SdkClient, anthropic_message
from tests.sessions import Session, in_read, in_write
from tests.test_deep import NOTE, REVIEWS, RICH
from tests.test_llm import MODELS, REQUEST, gateway
from tests.test_quality_briefs import ANSWER, P, entries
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
    old = await command(conn, tmp_path, monkeypatch, "work", "follow", str(item["id"]))
    assert old.exit_code == 1 and "failed: account:" in old.output
    assert SECRET not in old.output and SECRET not in (tmp_path / "out.jsonl").read_text()
    unsafe = [
        f"workspace_id: {SECRET}",
        f"org_id={SECRET}",
        f"OpenAI-Organization: {SECRET}",
        json.dumps([["Authorization", "Basic " + SECRET]]),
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
    body, progress = [
        row["body"]
        for row in await (
            await conn.execute("SELECT body FROM work_results ORDER BY id")
        ).fetchall()
    ]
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
    assert error["error"].startswith("account:") and "403" in error["error"]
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


@pytest.mark.parametrize("style", ["text", "json"])
def test_access_log_omits_query_and_sdk_debug(monkeypatch, capsys, style):
    monkeypatch.setenv("LITWATCH_LOG_FORMAT", style)
    handler = logs._handler()
    target = "/share?url=https%3A%2F%2Fexample.org%2Fpaper%3Fsig%3D" + SECRET
    handler.handle(
        logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "h11_impl.py",
            477,
            '%s - "%s %s HTTP/%s" %d',
            ("local", "GET", target, "1.1", 200),
            None,
        )
    )
    for name in ("anthropic._base_client", "openai", "httpx2"):
        handler.handle(logging.LogRecord(name, logging.DEBUG, "sdk", 1, SECRET, (), None))
    output = capsys.readouterr().err
    assert "GET /share HTTP/1.1" in output and "200" in output
    assert SECRET not in output and "?url=" not in output


async def test_paid_brief_still_valid_after_upgrade_follow_and_resume(
    conn: Session, tmp_path, monkeypatch
):
    entry = entries()[0]
    brief = "The next token: " + ANSWER["brief"]
    result = briefs.Result.model_validate(
        {
            "paper_id": P.id,
            "cost": 0.1,
            "request": "a",
            "chars": 500,
            "inputs": briefs.inputs(P, entry),
            "output": ANSWER | {"brief": brief},
        }
    )
    await conn.execute(
        "INSERT INTO work_items(kind,key,state,outcome,ended_at) "
        "VALUES ('command:briefs','b','ended','done',now())"
    )
    await conn.execute(
        "INSERT INTO work_results(work_id,body) VALUES (1,%s)",
        (Jsonb({"to": "brief.jsonl", "line": result.model_dump_json()}),),
    )
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    ran = await command(conn, tmp_path, monkeypatch, "work", "follow", "1")
    assert ran.exit_code == 0, ran.output
    out = tmp_path / "brief.jsonl"
    assert briefs.spent(out) == [0.1] and briefs.left(out, "a", [(P, entry)]) == []
    assert brief in briefs.report(
        "trial", [entry], {P.id: P}, briefs.results(out), {}, briefs.spent(out)
    )
    failure = result.model_copy(update={"error": ERROR, "output": None})
    report = briefs.report("trial", [entry], {P.id: P}, {P.id: failure}, {}, [0.1])
    assert SECRET not in report and "account:" in report


async def test_private_trace_redaction_across_old_and_new_writers(
    conn: Session, tmp_path, monkeypatch
):
    await conn.execute("INSERT INTO papers(id,title,abstract) VALUES (%s,'paper','test')", (P.id,))
    await conn.execute("INSERT INTO deep_attempts(paper_id,automatic) VALUES (%s,false)", (P.id,))
    trace = json.loads(json.dumps(RICH))
    trace[1]["fetch"]["hops"][0]["url"] = "https://example.org/file?sig=" + SECRET
    trace[1]["fetch"]["hops"][0]["headers"] = [["Authorization", "Basic " + SECRET]]
    reviews = [REVIEWS[0] | {"retelling": "workspace_id: " + SECRET}]
    await in_write(
        conn, integrations.attempt_ended, 1, {"turns": 1}, None, trace=trace, reviews=reviews
    )

    async def check():
        attempt = await (
            await conn.execute("SELECT trace,reviews,usage FROM deep_attempts")
        ).fetchone()
        assert SECRET not in str(attempt)
        assert attempt["usage"]["turns"] == 1 and attempt["reviews"][0]["round"] == 1
        assert attempt["trace"][1]["fetch"]["hops"][0]["status"] == 302

    await check()
    await conn.execute(
        "UPDATE deep_attempts SET trace=%s,reviews=%s,error=%s",
        (Jsonb(trace), Jsonb(reviews), ERROR),
    )
    for flags in ([], ["--json"]):
        shown = await command(conn, tmp_path, monkeypatch, "deep", "trace", P.id, *flags)
        assert shown.exit_code == 0 and "302" in shown.output, shown.output
        assert SECRET not in shown.output
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    await check()


async def test_nested_intake_and_settle_diagnostics(conn: Session):
    run = await started(conn, "nightly")
    intake = {"categories": {"cs.CL": {"errors": [ERROR], "records": 0}}}
    await in_write(conn, runs.harvested, run, fetched=0, inserted=0, updated=0, intake=intake)
    assert SECRET not in str(await in_read(conn, runs.get, run))
    await conn.execute("UPDATE runs SET intake=%s", (Jsonb(intake),))
    await conn.execute(
        "INSERT INTO work_items(kind,key,scope) VALUES ('settle','queue',%s)",
        (Jsonb({"failures": 5, "error": ERROR}),),
    )
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    found = await in_read(conn, runs.get, run)
    assert (
        found
        and SECRET not in str(found)
        and found["intake"]["categories"]["cs.CL"]["records"] == 0
    )
    item = await in_read(conn, work.get, 1)
    assert item and SECRET not in str(item.scope) and item.scope["failures"] == 5


async def test_deep_process_notes_keep_the_card_and_drop_private_links(conn: Session):
    await conn.execute("INSERT INTO papers(id,title,abstract) VALUES (%s,'paper','test')", (P.id,))
    note = NOTE | {"source": "service", "note": ERROR, "url": "https://example.org/?sig=" + SECRET}
    card = OUTPUT | {"process_notes": [NOTE, note]}
    await in_write(
        conn,
        integrations.put_card,
        P.id,
        card,
        "writer",
        {},
        revision=1,
        version=1,
        source="latex",
        pass_id=None,
    )

    async def check_storage():
        row = await (await conn.execute("SELECT card FROM deep_cards")).fetchone()
        kept = row["card"]
        assert SECRET not in str(kept) and kept["gist"] == OUTPUT["gist"]
        public, private = kept["process_notes"]
        assert public == NOTE and private["note"].startswith("account:") and "url" not in private

    await check_storage()
    await conn.execute("UPDATE deep_cards SET card = %s", (Jsonb(card),))
    for read in (integrations.process_notes, integrations.deep_notes):
        [found] = await in_read(conn, read)
        assert SECRET not in str(found["notes"])
    found = await in_read(conn, integrations.card, P.id)
    assert found and SECRET not in str(found["card"])
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    await check_storage()


@pytest.mark.parametrize("header", ["anthropic-workspace-id", "Zotero-API-Key", "Authorization"])
async def test_decoded_trace_fields_agree_before_and_after_migration(conn: Session, header: str):
    await conn.execute("INSERT INTO papers(id,title,abstract) VALUES (%s,'paper','test')", (P.id,))
    trace = [
        {"type": "review", "round": 1, "error": "quota exceeded for " + SECRET},
        {"headers": [[header, SECRET], ["Accept", "application/json"]], "meta": {header: SECRET}},
        {"error": "failed\nAuthorization: Basic " + SECRET},
        {"ok": False, "usage": [0, None, {}, []]},
    ]
    await conn.execute("INSERT INTO deep_attempts(paper_id,automatic) VALUES (%s,false)", (P.id,))
    await in_write(conn, integrations.attempt_ended, 1, {}, None, trace=trace)

    async def read():
        return (await (await conn.execute("SELECT trace FROM deep_attempts")).fetchone())["trace"]

    new = await read()
    await conn.execute("UPDATE deep_attempts SET trace=%s", (Jsonb(trace),))
    old = await in_read(conn, integrations.attempt_trace, 1)
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    migrated = await read()
    assert migrated == new == old
    assert SECRET not in str(migrated) and migrated[-1] == trace[-1]
    assert migrated[0]["round"] == 1 and migrated[0]["error"]
    assert migrated[1]["headers"][1] == trace[1]["headers"][1]


async def test_migration_preserves_non_diagnostic_execution_results(conn: Session):
    result = {"counts": {"token": 1}, "coverage": {"why": REASON}, **OUTPUT}
    await conn.execute(
        "INSERT INTO work_items(kind,key,result) VALUES ('nightly:intake','example',%s)",
        (Jsonb(result),),
    )
    for _ in range(2):
        item = await in_read(conn, work.get, 1)
        assert item and item.result == result
        await conn.execute("DELETE FROM schema_migrations WHERE version=65")
        await store.migrate(conn)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ERROR, "Deep job failed"),
        ("quota exceeded for " + SECRET, "usage limit reached"),
        (
            "not running on the ChatGPT subscription: " + SECRET,
            "not running on the ChatGPT subscription",
        ),
        (
            "the deep service refused the find: 413 " + SECRET,
            "the deep service refused the find: 413",
        ),
        ("the finder stopped without answering", "the finder stopped without answering"),
    ],
)
async def test_link_failure_keeps_recovery_record_without_the_credential(
    conn: Session, error, expected
):
    await conn.execute("INSERT INTO work_items(kind,key) VALUES ('links','test')")
    item = await in_read(conn, work.get, 1)
    assert item
    await conn.execute("UPDATE work_items SET error=%s", ("FindError: " + error,))
    original = {"failed": error, "model": "test", "usage": {"input": 8, "list_cost": 0.0}}
    await in_write(conn, work.put_result, item, original)
    await conn.execute("INSERT INTO work_results(work_id,body) VALUES (1,%s)", (Jsonb(original),))
    before = await in_read(conn, work.results, 1)
    older = await in_read(conn, work.get, 1)
    assert older and older.error == "FindError: " + expected
    assert SECRET not in str(before)
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    rows = await (await conn.execute("SELECT body FROM work_results")).fetchall()
    assert len(rows) == 2 and SECRET not in str(rows)
    for row in rows:
        assert row["body"]["failed"] == expected
        assert row["body"]["usage"] == original["usage"]
    assert (await (await conn.execute("SELECT error FROM work_items")).fetchone())[
        "error"
    ] == "FindError: " + expected


async def test_a_prior_deep_provider_failure_is_summarized_with_its_copies(conn: Session):
    await conn.execute("INSERT INTO papers(id,title,abstract) VALUES (%s,'paper','test')", (P.id,))
    message = "unexpected provider reply for " + SECRET
    await conn.execute(
        "INSERT INTO deep_attempts(paper_id, automatic, job_id, usage, ended_at, error, failure) "
        "VALUES (%s, false, 'job', '{\"list_cost\":0.42}', now(), %s, 'service')",
        (P.id, message),
    )
    await conn.execute("INSERT INTO deep_cards(paper_id,error) VALUES (%s,%s)", (P.id, message))
    [attempt] = await in_read(conn, integrations.attempts, P.id)
    assert SECRET not in attempt["error"]
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    row = await (
        await conn.execute(
            "SELECT a.error, c.error AS card, a.usage FROM deep_attempts a "
            "JOIN deep_cards c USING(paper_id)"
        )
    ).fetchone()
    assert row["error"] == row["card"] == "Deep job failed"
    assert row["usage"]["list_cost"] == 0.42


async def test_reuse_and_cleanup_keep_charges_but_drop_unsafe_sdk_labels(conn: Session, journal):
    client = SdkClient(anthropic_message('{"yes": true, "why": "fine"}'))
    original = await gateway(MODELS, client, journal=journal).ask("writer", REQUEST)
    [row] = await calls(conn)
    sdk_message = (
        "account: PermissionDeniedError: Error code: 403 - Project proj_CANARY does not have access"
    )
    private = {
        "provider": "org-canary",
        "service_tier": "proj_canary",
        "generation_id": "msg_user_canary",
    }
    await conn.execute("UPDATE inference_calls SET usage = usage || %s", (Jsonb(private),))
    await conn.execute("UPDATE runs SET error = %s", (sdk_message,))
    assert "CANARY" not in stored(sdk_message)
    reused = await gateway(MODELS, client, journal=journal).ask("writer", REQUEST)
    assert reused.usage.reused and reused.usage.source_call_id == row["id"]
    assert "canary" not in reused.usage.model_dump_json()
    assert reused.usage.original_cost == original.usage.cost
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    [updated] = await calls(conn)
    assert "canary" not in str(updated["usage"])
    assert updated["usage"]["cost"] == original.usage.cost
    assert updated["usage"]["model"] == original.usage.model
    for r in await (await conn.execute("SELECT error FROM runs")).fetchall():
        assert (
            r["error"].startswith("account:") and "403" in r["error"] and "CANARY" not in r["error"]
        )


async def test_model_note_prose_survives_and_encoded_signed_links_do_not(conn: Session):
    await conn.execute("INSERT INTO papers(id,title,abstract) VALUES (%s,'paper','test')", (P.id,))
    url = "https://host.example/to?url=https%3A%2F%2Fstore.example%2Ffile%3Fsig%3D" + SECRET
    note = NOTE | {"note": "The gated dataset needs an access token: not checked.", "url": url}
    private = NOTE | {
        "note": f"Could not download https://host/a'b?sig={SECRET} or {url}. Checked {PUBLIC}"
    }
    relative = NOTE | {"note": f"See //cdn.example/file?sig={SECRET} or ../file?key={SECRET} now."}
    credentials = NOTE | {"note": f"Access via //user:{SECRET}@cdn.example/file was denied."}
    labelled = NOTE | {
        "note": f"Could not verify [OpenWebText](https://cdn.example/f?sig={SECRET}) for overlap."
    }
    cookie = NOTE | {
        "note": f"Received Cookie: session={SECRET}; next=123. Ordinary cookies were disabled."
    }
    headers = [
        "next=/download?sig=first",
        "next=first!",
        'next="first!"; second=/download?sig=first.',
        "next=first?; second=last)",
    ]
    mixed = [
        NOTE | {"note": f"Received Cookie: {pairs}; session={SECRET}. No access."}
        for pairs in headers
    ]
    original = {"process_notes": [note, private, relative, credentials, labelled, cookie, *mixed]}
    await in_write(
        conn,
        integrations.put_card,
        P.id,
        original,
        "writer",
        {},
        revision=1,
        version=1,
        source="latex",
        pass_id=None,
    )
    new = (await (await conn.execute("SELECT card FROM deep_cards")).fetchone())["card"]
    await conn.execute("UPDATE deep_cards SET card = %s", (Jsonb(original),))
    old = await in_read(conn, integrations.card, P.id)
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    after = (await (await conn.execute("SELECT card FROM deep_cards")).fetchone())["card"]
    assert old and old["card"] == new == after
    assert SECRET not in str(after)
    assert after["process_notes"][0]["note"] == note["note"]
    assert "url" not in after["process_notes"][0]
    assert after["process_notes"][1]["note"] == (
        "Could not download [private detail withheld] or [private detail withheld]. "
        f"Checked {PUBLIC}"
    )
    assert after["process_notes"][2]["note"] == (
        "See [private detail withheld] or [private detail withheld] now."
    )
    assert after["process_notes"][3]["note"] == "Access via [private detail withheld] was denied."
    assert after["process_notes"][4]["note"] == (
        "Could not verify [OpenWebText]([private detail withheld]) for overlap."
    )
    assert after["process_notes"][5]["note"] == (
        "Received [private detail withheld]. Ordinary cookies were disabled."
    )
    assert [entry["note"] for entry in after["process_notes"][6:]] == [
        "Received [private detail withheld]. No access."
    ] * len(mixed)


async def test_old_opaque_provider_errors_are_removed_without_a_label(conn: Session):
    run = await started(conn, "nightly")
    detail = f"Request failed for tenant {SECRET}"
    error = "provider: response failed: " + str({"code": "server_error", "message": detail})
    raw = json.dumps({"message": detail, "metadata": {"reasons": ["blocked"]}})
    await conn.execute(
        "INSERT INTO inference_calls(run_id,operation,usage,error,reply) VALUES "
        "(%s,'check','{}',%s,NULL), (%s,'check','{}','refused: moderation',%s)",
        (run, error, run, raw),
    )
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    failure, refusal = await calls(conn)
    assert SECRET not in str(failure) and SECRET not in str(refusal)
    assert failure["error"] == stored(error) and failure["error"].startswith("provider:")
    assert refusal["error"] == "refused: moderation"


@pytest.mark.parametrize(
    "private",
    [
        "Authorization: Bearer " + SECRET,
        "Cookie: session=" + SECRET,
        'Set-Cookie: session="' + SECRET + '"; Path=/; HttpOnly',
        "https://host/to?next=%2Ffile%3Faccess_token%3D" + SECRET,
    ],
)
async def test_private_note_spans_keep_the_rest_of_the_sentence(conn: Session, private):
    await conn.execute("INSERT INTO papers(id,title,abstract) VALUES (%s,'paper','test')", (P.id,))
    note = NOTE | {"note": f"The example supplied {private}. The dataset remains unchecked."}
    await conn.execute(
        "INSERT INTO deep_cards(paper_id,card) VALUES (%s,%s)",
        (P.id, Jsonb({"process_notes": [note]})),
    )
    old = await in_read(conn, integrations.card, P.id)
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    after = (await (await conn.execute("SELECT card FROM deep_cards")).fetchone())["card"]
    assert old and old["card"] == after
    assert SECRET not in str(after)
    assert after["process_notes"][0]["note"].endswith(". The dataset remains unchecked.")


@pytest.mark.parametrize("prefix", ["", "provider: HTTP 403 ", "account: ", "writer refused 403 "])
async def test_provider_cannot_repeat_a_secret_before_the_private_field(conn: Session, prefix):
    fields = (
        "account_id",
        "api_key",
        "access_token",
        "token",
        "password",
        "secret",
        "cookie",
        "Authorization",
    )
    errors = [f"{prefix}Service rejected {SECRET} ({key}: {SECRET})" for key in fields]
    errors.append(f"{prefix}Service rejected {SECRET} https://host/download?sig={SECRET}")
    for error in errors:
        await conn.execute("INSERT INTO runs(kind,error) VALUES ('test',%s)", (error,))
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    rows = await (
        await conn.execute("SELECT error FROM runs WHERE kind='test' ORDER BY id")
    ).fetchall()
    for row, error in zip(rows, errors, strict=True):
        assert row["error"] == stored(error) == prefix + "[private detail withheld]"

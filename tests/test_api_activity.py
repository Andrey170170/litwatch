"""The owner's Jobs views over the Work gate and the existing queue of owner jobs."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from litwatch.api import create_app
from litwatch.config import Config, Schedule
from litwatch.core import work
from litwatch.gates.work import WorkGate
from litwatch.store import jobs, work_history
from litwatch.store import work as queue
from tests import settling
from tests.conftest import TREE, AppClient, gate_on
from tests.sessions import Session, in_read, in_write
from tests.working import items_of, take


@pytest.fixture
async def activity(conn: Session, request: pytest.FixtureRequest):
    await settling.save_tree(conn, TREE)
    config = Config(schedule=Schedule(timezone=getattr(request, "param", "America/Denver")))
    app = create_app("unused", "owner", config, db=gate_on(conn), read_token="reader")
    async with AppClient(
        app,
        base_url="http://test",
        headers={"Authorization": "Bearer owner"},
    ) as client:
        yield client


async def test_decisions_without_work_and_grouped_failures(activity, conn: Session, db):
    offer = await in_write(conn, jobs.create, "replay", {}, 7, "offered", ceiling=4)
    night = await in_write(conn, queue.submit, work.NIGHTLY, "private", turns=True)
    step = await in_write(conn, queue.submit, work.step("analyse"), "step", parent=night.id)
    await conn.execute(
        "UPDATE work_items SET consecutive_failures=3, failure_since=now() WHERE id=%s", (step.id,)
    )
    warnings = await in_read(conn, work_history.incidents)
    assert [w.work_id for w in warnings] == [step.id]
    assert (await activity.get("/api/activity/attention")).json() == 2
    page = (await activity.get("/api/activity", params={"view": "attention", "limit": 1})).json()
    rest = (
        await activity.get(
            "/api/activity", params={"view": "attention", "cursor": page["next_cursor"]}
        )
    ).json()
    assert rest["next_cursor"] is None
    found = {g["key"]: g for g in page["groups"] + rest["groups"]}
    assert set(found) == {f"job:{offer}", f"night:{night.id}"}
    assert found[f"night:{night.id}"]["incident"]["work_id"] == step.id
    assert found[f"job:{offer}"]["job"]["actions"] == ["run", "tonight", "discard"]
    assert found[f"job:{offer}"]["total"] == 0
    assert (await activity.get("/api/activity", params={"view": "jobs"})).json()["groups"] == [
        found[f"job:{offer}"]
    ]
    await conn.execute("UPDATE work_items SET progress_at=now() WHERE id=%s", (step.id,))
    assert (await activity.get("/api/activity/attention")).json() == 1
    group = (await activity.get(f"/api/activity/groups/night:{night.id}")).json()
    assert group["group"]["recovered"] and not group["group"]["incident"]
    assert [s["name"] for s in group["night"]["steps"]] == list(work.STEPS)
    assert group["night"]["steps"][2]["item"]["work_id"] == step.id


async def test_local_day_by_kind_and_delivery_target(activity, conn: Session, db):
    gate = WorkGate(db)
    ids = []
    for name, hour in [("archive", 1), ("archive", 4), ("notion", 4), ("archive", 7)]:
        item = await in_write(conn, queue.submit, work.DELIVERY, name)
        claim = await take(gate, ["deliver"])
        assert claim
        await in_write(
            conn, queue.end, claim, work.Outcome.FAILED if hour == 1 else work.Outcome.DONE
        )
        await conn.execute(
            "UPDATE work_items SET submitted_at=%s WHERE id=%s",
            (datetime(2026, 12, 1, hour, tzinfo=UTC), item.id),
        )
        ids.append(item.id)
    groups = (await activity.get("/api/activity", params={"view": "background"})).json()["groups"]
    assert all(g["zone"] == "America/Denver" for g in groups)
    assert sorted((g["day"], g["integration"], g["total"]) for g in groups) == [
        ("2026-11-30", "archive", 2),
        ("2026-11-30", "notion", 1),
        ("2026-12-01", "archive", 1),
    ]
    assert (await activity.get("/api/activity/attention")).json() == 0
    key = next(g["key"] for g in groups if g["failed"])
    path = f"/api/activity/groups/{key}"
    page = (await activity.get(path, params={"limit": 1})).json()
    assert page["items"][0]["work_id"] == ids[1]
    second = (await activity.get(path, params={"cursor": page["next_cursor"]})).json()
    assert [i["work_id"] for i in second["items"]] == [ids[0]]
    assert (await activity.get(path, params={"failed": True})).json()["items"] == second["items"]
    assert (await activity.get("/api/activity", params={"cursor": "malformed"})).status_code == 422
    # A warning on an old item includes the healthy turns on its original local day.
    older = await in_write(conn, queue.submit, work.DELIVERY, "archive")
    await conn.execute(
        "UPDATE work_items SET submitted_at='2026-12-01 03:00+00',"
        "consecutive_failures=3,failure_since=now() WHERE id=%s",
        (older.id,),
    )
    (warned,) = (await activity.get("/api/activity?view=attention")).json()["groups"]
    assert warned["key"] == key and warned["total"] == 3


@pytest.mark.parametrize("activity", ["America/Havana"], indirect=True)
async def test_attention_includes_the_first_of_two_local_midnights(activity, conn: Session):
    item = await in_write(conn, queue.submit, work.DELIVERY, "archive")
    # Havana rolls back from 01:00 to 00:00. This is the first 00:30.
    await conn.execute(
        "UPDATE work_items SET submitted_at='2026-11-01 04:30+00',"
        "consecutive_failures=3,failure_since=now() WHERE id=%s",
        (item.id,),
    )
    assert (await activity.get("/api/activity/attention")).json() == 1
    key = "day:2026-11-01:deliver:archive"
    page = (await activity.get("/api/activity?view=attention")).json()
    assert [g["key"] for g in page["groups"]] == [key]
    detail = (await activity.get(f"/api/activity/groups/{key}")).json()
    assert [i["work_id"] for i in detail["items"]] == [item.id]


async def test_night_separates_omissions_withheld_and_upcoming(activity, conn: Session):
    scope = {
        "inputs": {"fetch": False, "digests": True},
        "withheld": ["analyse failed for 4 of 5 papers (80%)"],
        "cutoff": "2026-12-08T11:00:00+00:00",
    }
    night = await in_write(
        conn, queue.submit, work.NIGHTLY_COMMAND, "private", turns=True, scope=scope
    )
    result = (await activity.get(f"/api/activity/groups/night:{night.id}")).json()["night"]
    assert result["steps"][0]["status"] == "omitted"
    assert result["steps"][1]["status"] == "upcoming"
    assert result["steps"][-1]["status"] == "withheld"
    assert result["steps"][-1]["reason"] == "analyse failed for 4 of 5 papers (80%)"
    assert result["cutoff"].startswith("2026-12-08T11:00")


async def test_owner_only_item_history_and_stale_cancel(activity, conn: Session, db):
    command = await in_write(
        conn,
        queue.submit,
        work.command("ping"),
        "unpublished-key",
        scope={"message": "raw payload"},
    )
    path = f"/api/activity/items/{command.id}"
    read = {"Authorization": "Bearer reader"}
    for method, route in [
        ("GET", "/api/activity"),
        ("GET", "/api/activity/attention"),
        ("GET", path),
        ("POST", path + "/cancel"),
    ]:
        assert (await activity.request(method, route, headers=read)).status_code == 403
    inspected = await activity.get(path)
    assert inspected.json()["can_cancel"]
    assert "unpublished-key" not in inspected.text and "raw payload" not in inspected.text
    claim = await take(WorkGate(db), [command.kind])
    assert claim
    await in_write(conn, queue.end, claim, work.Outcome.DONE, cost=Decimal(0))
    assert (await activity.post(path + "/cancel")).status_code == 409
    assert (await activity.get(path)).json()["cost"] == 0
    schedule = await in_write(conn, queue.submit, work.SCHEDULE, "not a command")
    assert (await activity.post(f"/api/activity/items/{schedule.id}/cancel")).status_code == 409
    other = await in_write(conn, queue.submit, work.command("ping"), "other")
    await conn.execute(
        "UPDATE work_items SET submitted_at=now()-interval '20 minutes' WHERE id=%s", (other.id,)
    )
    assert (await activity.post(f"/api/activity/items/{other.id}/cancel")).status_code == 202
    ended = (await activity.get(f"/api/activity/items/{other.id}")).json()["history"]
    assert ended["queue_seconds"] >= 1200
    assert ended["outcome"] == "failed"


async def test_history_pages_reconcile_spend_and_never_expose_capture_bodies(
    activity, conn: Session, db
):
    first = await in_write(conn, queue.submit, work.TEXT_REQUEST, "101")
    gate = WorkGate(db)
    for n in range(3):
        claim = await take(gate, ["fulltext"])
        assert claim and claim.id == first.id
        if n < 2:
            await in_write(conn, queue.again, claim, reason="pool_timeout", failed=True)
        else:
            await in_write(conn, queue.end, claim, work.Outcome.DONE)
    other = await in_write(conn, queue.submit, work.TEXT_REQUEST, "102")
    (run,) = await (
        await conn.execute(
            "INSERT INTO runs(kind,work_id) VALUES('fulltext',%s) RETURNING id", (first.id,)
        )
    ).fetchall()
    await conn.execute(
        """
        INSERT INTO inference_calls(run_id,work_id,operation,usage,responded_at,output) VALUES
        (%(run)s,%(first)s,'brief','{"cost":0.25}',now(),'"raw model text"'),
        (%(run)s,NULL,'brief','{"cost":0.5}',now(),NULL),
        (%(run)s,%(other)s,'brief','{}',now(),NULL)
        """,
        {"run": run["id"], "first": first.id, "other": other.id},
    )
    await conn.execute(
        """
        INSERT INTO gate_events(at,gate,operation,outcome,duration_ms,work_id,detail,expires_at)
        SELECT now(),'database','work: renew','ok',i,%s,'{"lock_ms":1}',now()+interval '1 day'
        FROM generate_series(1,3) AS i
        """,
        (first.id,),
    )
    path = f"/api/activity/items/{first.id}"
    result = await activity.get(path, params={"limit": 2})
    assert "raw model text" not in result.text
    top = result.json()
    assert (
        top["cost"] == 0.75
        and (await activity.get(f"/api/activity/items/{other.id}")).json()["cost"] is None
    )
    group = (await activity.get(f"/api/activity/groups/{top['group_key']}")).json()["group"]
    assert group["cost"] == 0.75 and group["unknown_charges"] == 1
    assert [a["attempt"] for a in top["history"]["details"]] == [2, 3]
    assert [e["duration_ms"] for e in top["events"]] == [3, 2]
    # A debug record can expire while older failures are still retained.
    await conn.execute("DELETE FROM gate_events WHERE id=%s", (top["events"][-1]["id"],))
    older = (
        await activity.get(
            path,
            params={
                "limit": 2,
                "before_attempt": top["next_attempt"],
                "before_event": top["next_event"],
            },
        )
    ).json()
    assert [a["attempt"] for a in older["history"]["details"]] == [1]
    assert [e["duration_ms"] for e in older["events"]] == [1]
    assert older["next_attempt"] is None and older["next_event"] is None


async def test_multiple_items_observed_for_one_pass_survive_queue_changes(activity, conn: Session):
    night = await in_write(
        conn,
        queue.submit,
        work.NIGHTLY,
        "private",
        turns=True,
        scope={
            "cutoff": "2026-12-04T08:00:00+00:00",
            "wait_began": "2026-12-04T07:00:00+00:00",
            "digest_wait": {"left": 2, "next_check": "2026-12-04T07:02:00+00:00"},
        },
    )
    await conn.execute(
        """
        INSERT INTO night_passes(night_id,pass_id,work_id,dispatched,waited,blocked,drained)
        VALUES (%s,7,55,true,false,false,false),(%s,7,56,false,true,true,false)
        """,
        (night.id, night.id),
    )
    key = f"night:{night.id}"
    detail = (await activity.get(f"/api/activity/groups/{key}")).json()["night"]
    assert detail["active"] and detail["left"] == 2 and detail["pass_count"] == 1
    await in_write(conn, queue.merge_scope, night.id, {"waited": {"seconds": 120, "left": 0}})
    child = await in_write(conn, queue.submit, work.step("digests"), "digests", parent=night.id)
    for item in (night, child):
        wait = (await activity.get(f"/api/activity/items/{item.id}")).json()["digest_wait"]
        assert wait["waited_seconds"] == 120 and wait["left"] == 0
        assert not wait["active"] and wait["next_check"] is None and wait["pass_count"] == 1
    path = f"/api/activity/nights/{night.id}/passes"
    first = (await activity.get(path, params={"limit": 1})).json()
    second = (await activity.get(path, params={"cursor": first["next_cursor"]})).json()
    assert [(r["pass_id"], r["work_id"]) for r in first["passes"] + second["passes"]] == [
        (7, 55),
        (7, 56),
    ]
    assert second["next_cursor"] is None
    assert first["passes"][0]["pass_state"] is None
    assert first["passes"][0]["work_status"] is None


async def test_activity_detail_uses_item_and_pass_indexes(db, monkeypatch):
    from litwatch.gates.database import ReadUnit
    from litwatch.store import activity as store
    from litwatch.store import digests

    original = ReadUnit.execute
    plans = []

    async def explain(self, query, params=None):
        rows = await (await original(self, "EXPLAIN (COSTS OFF) " + query, params)).fetchall()
        plans.extend(r["QUERY PLAN"] for r in rows)
        return await original(self, query, params)

    async with db.read("test: plan Jobs reads") as unit:
        await unit.execute("SET LOCAL enable_seqscan=off")
        with monkeypatch.context() as patch:
            patch.setattr(ReadUnit, "execute", explain)
            await store.spend(unit, [1])
            await store.passes(unit, 1, (0, 0), 10)
            await store.groups(unit, UTC, {}, key="day:2026-12-08:fulltext")
            await store.items(unit, UTC, {}, key="day:2026-12-08:fulltext")
            await digests.waiting_pass_links(unit, ["2611.00001"])
    plan = "\n".join(plans)
    for index in (
        "inference_calls_work",
        "work_items_submitted",
        "night_passes_night_id",
        "work_items_key",
    ):
        assert index in plan, plan


async def test_open_clocks_include_the_current_unfinished_interval(activity, conn: Session, db):
    item = await in_write(conn, queue.submit, work.RECHECK, "private")
    await conn.execute(
        "UPDATE work_items SET submitted_at=now()-interval '7 minutes' WHERE id=%s", (item.id,)
    )
    path = f"/api/activity/items/{item.id}"
    pending = (await activity.get(path)).json()["history"]
    assert pending["queue_seconds"] >= 420
    claim = await take(WorkGate(db), [item.kind])
    assert claim
    await conn.execute(
        "UPDATE work_items SET started_at=now()-interval '16 minutes', "
        "active_since=now()-interval '16 minutes' WHERE id=%s",
        (item.id,),
    )
    running = (await activity.get(path)).json()
    assert running["history"]["running_seconds"] >= 960
    assert running["incident"]["code"] == "stalled"
    assert (await activity.get("/api/activity/attention")).json() == 1
    await conn.execute("UPDATE work_items SET progress_at=now() WHERE id=%s", (item.id,))
    restored = (await activity.get(path)).json()
    assert restored["incident"] is None and restored["history"]["recovered_at"]
    assert (await activity.get("/api/activity/attention")).json() == 0


async def test_discarded_chunk_keeps_its_job_and_failed_history_is_quiet(activity, conn: Session):
    job = await in_write(conn, jobs.create, "replay", {}, 1, "stopped", ceiling=2)
    await in_write(conn, jobs.create, "rerun", {"class": "retired"}, 1, "failed")
    # A failed re-run is terminal. Its optional retry still belongs in My jobs.
    retry = await in_write(conn, jobs.create, "rerun", {"topic": "agents"}, 1, "failed")
    page = (await activity.get("/api/activity?view=jobs")).json()
    row = next(g["job"] for g in page["groups"] if g["key"] == f"job:{retry}")
    assert row["state"] == "failed" and row["actions"] == ["again"]
    assert (await activity.get("/api/activity/attention")).json() == 1
    await conn.execute(
        "INSERT INTO work_items(kind,key,state,outcome,ended_at,work_class) "
        "VALUES ('job',%s,'ended','done',now(),'job')",
        (str(job),),
    )
    await conn.execute("UPDATE jobs SET state='discarded' WHERE id=%s", (job,))
    group = (await activity.get(f"/api/activity/groups/job:{job}")).json()
    assert group["group"]["job"]["state"] == "discarded" and group["group"]["job"]["actions"] == []
    assert len(group["items"]) == 1
    assert (await activity.get("/api/activity/attention")).json() == 0
    assert not (await activity.get("/api/jobs")).json()["done"]


async def test_night_date_and_cost_follow_the_run_and_failed_result(activity, conn: Session):
    night = await in_write(
        conn,
        queue.submit,
        work.NIGHTLY,
        "future",
        turns=True,
        not_before=datetime(2027, 1, 12, 10, tzinfo=UTC),
    )
    path = f"/api/activity/groups/night:{night.id}"
    assert (await activity.get(path)).json()["group"]["day"] == "2027-01-12"
    run = await (
        await conn.execute(
            "INSERT INTO runs(kind,work_id,started_at) "
            "VALUES ('nightly',%s,'2026-12-08T11:00Z') RETURNING id",
            (night.id,),
        )
    ).fetchone()
    assert run
    await conn.execute("UPDATE work_items SET run_id=%s WHERE id=%s", (run["id"], night.id))
    await conn.execute(
        """INSERT INTO inference_calls(run_id,operation,usage,responded_at) VALUES
        (%s,'analyse','{"cost":0.5}',now()),(%s,'analyse','{}',now())""",
        (run["id"], run["id"]),
    )
    group = (await activity.get(path)).json()["group"]
    assert group["day"] == "2026-12-08" and group["cost"] == 0.5 and group["unknown_charges"] == 1
    await conn.execute(
        "UPDATE runs SET finished_at=now(),error='no digests written' WHERE id=%s", (run["id"],)
    )
    await conn.execute(
        "UPDATE work_items SET state='ended',outcome='done',ended_at=now() WHERE id=%s", (night.id,)
    )
    assert (await activity.get(path)).json()["group"]["failed"] == 1
    item = (await activity.get(f"/api/activity/items/{night.id}")).json()
    assert item["history"]["outcome"] == "done" and item["error"] == "no digests written"


async def failed_brief(conn: Session, db):
    from litwatch.fulltext.worker import TextPassWorker
    from litwatch.gates.context import Work, working
    from litwatch.store import papers
    from tests import briefs, seed
    from tests.conftest import INTERP
    from tests.fakes_http import FakeArchive

    await in_write(conn, papers.upsert, [briefs.P])
    await seed.classify(conn, briefs.P, INTERP.slug)
    await briefs.graded(conn, "central")
    await conn.execute("UPDATE fulltext_passes SET failed_runs=2 WHERE kind='brief'")
    item = await take(WorkGate(db), ["fulltext"])
    assert item
    fake = FakeArchive()
    fake.texts[briefs.P.id] = (briefs.P.version, "Full text.")
    writer = briefs.Writer()
    writer.answers = ["malformed"] * 12
    with working(Work(item)):
        worker = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), writer.gate(briefs.CONFIG))
        assert await worker(item) is None
    return item, fake


@pytest.mark.parametrize("retry", [False, True])
async def test_only_a_new_brief_resolves_the_failure_after_takeback(
    activity, conn: Session, db, retry
):
    from litwatch.fulltext.worker import TextPassWorker
    from litwatch.gates.context import Work, working
    from litwatch.store import telemetry
    from tests import briefs

    item, fake = await failed_brief(conn, db)
    path = f"/api/activity/items/{item.id}"
    error = (await activity.get(path)).json()["error"]
    assert error
    if retry:
        assert (await activity.post(f"/api/settings/fulltext/{item.key}/now")).status_code == 204
    await conn.execute(
        "UPDATE work_items SET lease_until=now()-interval '1 minute' WHERE id=%s", (item.id,)
    )
    await in_write(conn, queue.take_back, ["fulltext"])
    again = await take(WorkGate(db), ["fulltext"])
    assert again and again.id == item.id
    with working(Work(again)):
        worker = TextPassWorker(
            db, briefs.CONFIG, briefs.archive(fake), briefs.Writer().gate(briefs.CONFIG)
        )
        assert await worker(again) is None
    assert await in_write(conn, queue.end, again, work.Outcome.DONE)
    (row,) = await briefs.passes(conn)
    assert row["state"] == ("done" if retry else "failed")

    async def result():
        detail = (await activity.get(path)).json()
        assert detail["error"] == (None if retry else error)
        assert bool(detail["history"]["recovered_at"]) == retry
        group = (
            await activity.get(f"/api/activity/groups/{detail['group_key']}?failed=true")
        ).json()
        assert len(group["items"]) == int(not retry)
        return detail["history"]

    history = await result()
    assert [(a["outcome"], a["service_error"]) for a in history["details"]] == [
        ("interrupted", error),
        ("done", None),
    ]
    await conn.execute(
        "UPDATE work_attempts SET ended_at=now()-interval '31 days' WHERE work_id=%s", (item.id,)
    )
    await in_write(conn, telemetry.summarize_work)
    assert await in_write(conn, work_history.expire) == 2
    after = await result()
    assert after["expired"] == 2 and after["details"] == []
    assert after["progress"]["service_failures"] == 1


async def test_a_failed_brief_is_in_failed_history_after_the_pass_changes(
    activity, conn: Session, db
):
    item, _ = await failed_brief(conn, db)
    assert await in_write(conn, queue.end, item, work.Outcome.DONE)
    await conn.execute("UPDATE fulltext_passes SET last_error=NULL WHERE id=%s", (int(item.key),))
    detail = (await activity.get(f"/api/activity/items/{item.id}")).json()
    assert detail["error"] and detail["history"]["outcome"] == "done"
    group = (await activity.get(f"/api/activity/groups/{detail['group_key']}?failed=true")).json()
    assert group["group"]["failed"] == 1 and group["items"][0]["outcome"] == "failed"
    from litwatch.store import night_passes

    parent = await in_write(conn, queue.submit, work.NIGHTLY, "passes", turns=True)
    await in_write(conn, night_passes.record, parent.id, [(int(item.key), item.id)], "blocked")
    linked = f"/api/activity/nights/{parent.id}/passes"
    (seen,) = (await activity.get(linked)).json()["passes"]
    assert (seen["work_status"], seen["pass_state"]) == ("failed", "failed")
    await conn.execute("UPDATE fulltext_passes SET state='ready' WHERE id=%s", (int(item.key),))
    (seen,) = (await activity.get(linked)).json()["passes"]
    assert (seen["work_status"], seen["pass_state"]) == ("failed", "ready")


async def test_deep_command_has_no_invented_price_in_its_group(activity, conn: Session, db):
    item = await in_write(conn, queue.submit, work.command("deep"), "paid")
    claim = await take(WorkGate(db), [item.kind])
    assert claim and await in_write(conn, queue.end, claim, work.Outcome.DONE)
    detail = (await activity.get(f"/api/activity/items/{item.id}")).json()
    group = (await activity.get(f"/api/activity/groups/{detail['group_key']}")).json()
    assert group["group"]["cost"] is group["items"][0]["cost"] is detail["cost"] is None


async def test_legacy_night_groups_every_run_but_uses_the_last_outcome(activity, conn: Session):
    night = await in_write(conn, queue.submit, work.NIGHTLY, "before steps")
    await conn.execute(
        "UPDATE work_items SET state='ended',outcome='done',ended_at=now() WHERE id=%s",
        (night.id,),
    )
    path = f"/api/activity/groups/night:{night.id}"
    item = f"/api/activity/items/{night.id}"
    for cost, error in [(0.25, "checkout timed out"), (0.50, None)]:
        run = await (
            await conn.execute(
                "INSERT INTO runs(kind,work_id,finished_at,cost,error) "
                "VALUES('nightly',%s,now(),%s,%s) RETURNING id",
                (night.id, cost, error),
            )
        ).fetchone()
        assert run
        await conn.execute(
            "INSERT INTO inference_calls(run_id,operation,usage,responded_at) "
            "VALUES(%s,'analyse',jsonb_build_object('cost',%s::numeric),now())",
            (run["id"], cost),
        )
        group = (await activity.get(path)).json()["group"]
        detail = (await activity.get(item)).json()
        assert group["total"] == 1 and group["failed"] == int(bool(error))
        assert detail["error"] == error
        assert group["cost"] == detail["cost"] == (0.25 if error else 0.75)
    assert len(detail["history"]["run_ids"]) == 2


async def test_partial_spend_across_owner_runs_keeps_unknown_charges(activity, conn: Session):
    job = await in_write(conn, jobs.create, "replay", {}, 1, "stopped", ceiling=5)
    for usage in ['{"cost":0.25}', "{}"]:
        await conn.execute(
            """
            WITH opened AS (INSERT INTO runs(kind,job_id) VALUES ('eval',%s) RETURNING id)
            INSERT INTO inference_calls(run_id,operation,usage,responded_at)
            SELECT id,'grade',%s,now() FROM opened
            """,
            (job, usage),
        )
    group = (await activity.get(f"/api/activity/groups/job:{job}")).json()["group"]
    assert group["job"]["ceiling"] == 5
    assert group["cost"] == 0.25 and group["unknown_charges"] == 1


async def test_dismissed_card_keeps_its_history_and_loses_its_actions(activity, conn: Session):
    from litwatch.store import fulltext, papers
    from tests import briefs

    await in_write(conn, papers.upsert, [briefs.P])
    pass_id = await in_write(conn, fulltext.request_card, briefs.P.id, 1)
    await conn.execute(
        "UPDATE fulltext_passes SET state='failed',failed_runs=3,tried_at=now() WHERE id=%s",
        (pass_id,),
    )
    await conn.execute(
        "UPDATE work_items SET state='ended',outcome='done',ended_at=now() WHERE kind='deep'"
    )
    path = f"/api/activity/groups/card:{pass_id}"
    first = (await activity.get(path)).json()
    assert first["group"]["job"]["actions"] == ["again"]
    await conn.execute("UPDATE papers SET dismissed_at=now() WHERE id=%s", (briefs.P.id,))
    after = await activity.get(path)
    assert after.status_code == 200
    assert after.json()["items"] == first["items"]
    group = after.json()["group"]
    assert group["job"]["state"] == "discarded" and not group["job"]["actions"]
    assert not group["needs_you"]
    assert not (await activity.get("/api/jobs")).json()["failed"]


async def test_database_retry_takes_precedence_over_a_digest_wait(activity, conn: Session, db):
    from datetime import timedelta

    night = await in_write(
        conn,
        queue.submit,
        work.NIGHTLY,
        "wait",
        turns=True,
        scope={
            "wait_began": "2026-12-14T03:00:00Z",
            "digest_wait": {
                "checked_at": "2026-12-14T03:01:00Z",
                "next_check": "2026-12-14T03:02:00Z",
                "left": 2,
            },
        },
    )
    claim = await take(WorkGate(db), [night.kind])
    assert claim and await in_write(
        conn, queue.again, claim, after=timedelta(minutes=1), reason="pool_timeout", failed=True
    )
    item = (await activity.get(f"/api/activity/items/{night.id}")).json()
    assert item["history"]["wait_reason"] == "pool_timeout"
    wait = item["digest_wait"]
    assert wait["left"] == 2 and wait["next_check"] is None
    assert wait["checked_at"].startswith("2026-12-14T03:01")


async def test_link_finds_keep_the_priced_subtotal(activity, conn: Session, db):
    for key, cost, result in [
        ("priced", Decimal("0.25"), {"links": 3, "usage": {"list_cost": 0.25}}),
        ("unknown", None, {"links": 0, "usage": None}),
        ("skipped", None, {"skipped": "already answered"}),
    ]:
        item = await in_write(conn, queue.submit, work.FIND, key)
        claim = await take(WorkGate(db), [item.kind])
        assert claim and await in_write(
            conn, queue.end, claim, work.Outcome.DONE, cost=cost, result=result
        )
    # Deep refused the submission before starting a job. Its price is known.
    rejected = await in_write(conn, queue.submit, work.FIND, "rejected")
    claim = await take(WorkGate(db), [rejected.kind])
    assert claim and await in_write(
        conn,
        queue.end,
        claim,
        work.Outcome.FAILED,
        error="FindError: the deep service refused the find: 422",
    )
    detail = (await activity.get(f"/api/activity/items/{rejected.id}")).json()
    assert detail["cost"] == 0 and detail["unknown_charges"] == 0
    rows = (await activity.get("/api/activity?view=background")).json()["groups"]
    group = next(g for g in rows if g["kind"] == "links")
    assert (group["cost"], group["unknown_charges"]) == (0.25, 1)


@pytest.mark.parametrize("refused", [True, False])
async def test_skipping_a_retried_find_cannot_price_an_earlier_send(
    activity, conn: Session, db, refused
):
    item = await in_write(conn, queue.submit, work.FIND, "earlier send")
    first = await take(WorkGate(db), [item.kind])
    assert first and await in_write(conn, queue.again, first, reason="provider", failed=True)
    second = await take(WorkGate(db), [item.kind])
    assert second and second.id == item.id
    if refused:
        assert await in_write(
            conn,
            queue.end,
            second,
            work.Outcome.FAILED,
            error="FindError: the deep service refused the find: 422",
        )
    else:
        assert await in_write(
            conn, queue.end, second, work.Outcome.DONE, result={"skipped": "dismissed"}
        )
    detail = (await activity.get(f"/api/activity/items/{item.id}")).json()
    group = (await activity.get(f"/api/activity/groups/{detail['group_key']}")).json()
    assert detail["cost"] is None and group["items"][0]["cost"] is None
    assert group["group"]["cost"] is None and group["group"]["unknown_charges"] == 1


async def test_only_a_pass_waiting_on_the_owner_links_to_needs_you(activity, conn: Session, db):
    item, _ = await failed_brief(conn, db)
    path = f"/api/activity/items/{item.id}"
    for state, failures, expected in (
        ("failed", 1, False),
        ("failed", 3, True),
        ("awaiting_text", 0, True),
        ("done", 0, False),
    ):
        await conn.execute(
            "UPDATE fulltext_passes SET failed_runs=%s,state=%s,queued_at=now()-interval '8 days', "
            "acknowledged_at=now() WHERE id=%s",
            (failures, state, int(item.key)),
        )
        assert (await activity.get(path)).json()["needs_you"] is expected


@pytest.mark.parametrize("running", [False, True])
async def test_inline_brief_execution_is_distinct_from_its_queued_pass(
    activity, conn: Session, db, running
):
    from litwatch import fulltext
    from litwatch.gates.context import Work, working
    from litwatch.store import night_passes, papers
    from tests import briefs, seed
    from tests.conftest import INTERP
    from tests.fakes_http import FakeArchive

    await in_write(conn, papers.upsert, [briefs.P])
    await seed.classify(conn, briefs.P, INTERP.slug)
    await briefs.graded(conn, "central")
    (row,) = await briefs.passes(conn)
    (pending,) = await items_of(conn, "fulltext", str(row["id"]))
    queued = pending["id"]
    parent = await in_write(conn, queue.submit, work.NIGHTLY, "passes", turns=True)
    await in_write(conn, night_passes.record, parent.id, [(row["id"], queued)], "dispatch")
    cmd = await in_write(conn, queue.submit, work.command("fulltext"), "inline")
    claim = await take(WorkGate(db), [cmd.kind])
    assert claim
    fake = FakeArchive()
    fake.texts[briefs.P.id] = (briefs.P.version, "Full text.")
    writer = briefs.Writer()
    writer.answers = ["malformed"] * 12
    busy = await take(WorkGate(db), ["fulltext"]) if running else None
    if running:
        assert busy and busy.id == queued
    with working(Work(claim)):
        counts = await fulltext.work(
            db, briefs.CONFIG, briefs.archive(fake), models=writer.gate(briefs.CONFIG)
        )
    assert counts["fulltext_failed"] == 1
    assert await in_write(conn, queue.end, claim, work.Outcome.DONE)
    if busy:
        assert await in_write(conn, queue.again, busy, reason="hold")
        resumed = await take(WorkGate(db), ["fulltext"])
        assert resumed and resumed.id == queued
        assert await in_write(conn, queue.end, resumed, work.Outcome.DONE)
    await conn.execute(
        "UPDATE fulltext_passes SET state='ready', last_error=NULL WHERE id=%s", (row["id"],)
    )
    (seen,) = (await activity.get(f"/api/activity/nights/{parent.id}/passes")).json()["passes"]
    assert seen["work_status"] == "failed"
    detail = (await activity.get(f"/api/activity/items/{queued}")).json()
    assert detail["executed_by"] == cmd.id
    assert detail["history"]["attempts"] == (2 if running else 0)
    actual = (await activity.get(f"/api/activity/items/{cmd.id}")).json()
    assert actual["history"]["details"][0]["service_error"]
    assert actual["error"] is None
    group = (await activity.get(f"/api/activity/groups/{actual['group_key']}?failed=true")).json()
    assert group["group"]["failed"] == 1
    assert [(i["work_id"], i["outcome"]) for i in group["items"]] == [(cmd.id, "done")]

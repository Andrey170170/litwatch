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
from tests.working import take


@pytest.fixture
async def activity(conn: Session):
    await settling.save_tree(conn, TREE)
    config = Config(schedule=Schedule(timezone="America/Denver"))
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
    assert "analyse" in result["steps"][-1]["reason"].lower()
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
    assert (await activity.post(f"/api/activity/items/{other.id}/cancel")).status_code == 202
    assert (await activity.get(f"/api/activity/items/{other.id}")).json()["history"][
        "outcome"
    ] == "failed"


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
    assert [a["attempt"] for a in top["history"]["details"]] == [2, 3]
    assert [e["duration_ms"] for e in top["events"]] == [3, 2]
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
    assert detail["left"] == 2 and detail["pass_count"] == 1
    path = f"/api/activity/nights/{night.id}/passes"
    first = (await activity.get(path, params={"limit": 1})).json()
    second = (await activity.get(path, params={"cursor": first["next_cursor"]})).json()
    assert [(r["pass_id"], r["work_id"]) for r in first["passes"] + second["passes"]] == [
        (7, 55),
        (7, 56),
    ]
    assert second["next_cursor"] is None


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

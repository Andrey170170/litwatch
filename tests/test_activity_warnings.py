"""A blocked integration needs attention on its first failed delivery."""

import pytest

from litwatch import events
from litwatch.api import create_app
from litwatch.core.work import DELIVERY
from litwatch.gates.database import ReadUnit
from litwatch.store import activity, outbox, work
from tests.conftest import AppClient, deliver, gate_on, start
from tests.sessions import Session, in_write
from tests.test_dispatch import Recorder


@pytest.fixture
async def blocked_delivery(conn: Session, db) -> tuple[Recorder, int]:
    integration = Recorder("notion")
    await start(db, integration)
    item = await in_write(conn, work.submit, DELIVERY, integration.name)
    integration.fail_all = True
    await in_write(conn, outbox.emit, events.PAPER_SAVED, "2610.00001")
    assert await deliver(db, integration) == 0
    return integration, item.id


async def test_configured_delivery_blocker_needs_attention(conn: Session, blocked_delivery):
    integration, work_id = blocked_delivery
    app = create_app("unused", "owner", db=gate_on(conn), integrations=[Recorder("archive")])
    async with AppClient(
        app, base_url="http://test", headers={"Authorization": "Bearer owner"}
    ) as client:
        badge = "/api/activity/attention"
        attention = "/api/activity?view=attention"
        assert (await client.get(badge)).raise_for_status().json() == 0
        assert (await client.get(attention)).raise_for_status().json()["groups"] == []

        app.state.integrations.append(integration)
        assert (await client.get(badge)).raise_for_status().json() == 1
        (group,) = (await client.get(attention)).raise_for_status().json()["groups"]
        assert group["integration"] == integration.name
        assert group["incident"]["work_id"] == work_id
        assert group["incident"]["code"] == "blocked"


async def test_delivery_blocker_lookup_uses_indexes(db, blocked_delivery, monkeypatch):
    integration, work_id = blocked_delivery
    original = ReadUnit.execute
    plans = []

    async def explain(self, query, params=None):
        if "JOIN integration_cursors" in query:
            rows = await (await original(self, "EXPLAIN (COSTS OFF) " + query, params)).fetchall()
            plans.append("\n".join(row["QUERY PLAN"] for row in rows))
        return await original(self, query, params)

    async with db.read("test: plan delivery blocker lookup") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        with monkeypatch.context() as patch:
            patch.setattr(ReadUnit, "execute", explain)
            warnings = await activity.warnings(unit, [integration.name])
    assert warnings[work_id].code == "blocked"
    (plan,) = plans
    assert "integration_cursors_pkey" in plan, plan
    assert "work_items_key" in plan, plan
    assert "Seq Scan" not in plan, plan

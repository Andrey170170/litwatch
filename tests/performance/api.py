"""A4 V9. Measure the reading API on a fixed collection in a disposable test schema."""

import json
from math import ceil
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace

import pytest

from litwatch.api import create_app
from litwatch.api.recorder import Recorder
from litwatch.gates.context import Attribution, attribution
from litwatch.gates.database import ReadUnit
from litwatch.quality import replay
from litwatch.store import outbox
from tests import settling
from tests.conftest import TREE, AppClient, gate_on
from tests.sessions import Session, in_write

# 29 previous nights (47,500 papers) and the 2,500-paper Monday night in nightly.py.
# Bulk load just the projections read by the API. No model calls or live services.
COLLECTION = """
CREATE TEMP TABLE listing AS
SELECT i, CASE WHEN i <= 2500 THEN '2611.' || lpad(i::text, 5, '0')
               ELSE '2610.' || lpad((i-2500)::text, 5, '0') END AS id,
       date '2026-11-30' - CASE WHEN i <= 2500 THEN 0
           ELSE 1 + (i-2501) * 29 / 47500 END AS day,
       CASE WHEN i <= 2500 THEN 'agents'
            WHEN i % 10 = 0 THEN 'cot-faithfulness'
            WHEN i % 3 = 0 THEN 'interpretability' ELSE 'agents' END AS topic
FROM generate_series(1,50000) AS i;
INSERT INTO papers(id,title,abstract,authors,categories,primary_category,published,announced)
SELECT id, CASE WHEN topic='agents' THEN 'Tool use in language agents'
                WHEN topic='interpretability' THEN 'Sparse features'
                ELSE 'Faithful reasoning traces' END || ', experiment ' || i,
       CASE WHEN i % 100 = 0 THEN 'Dictionary learning. ' ELSE '' END ||
       'We measure how memory changes a language agent''s choice of tools.',
       '["Example Author"]', ARRAY['cs.CL'], 'cs.CL', day::timestamp AT TIME ZONE 'UTC', day
FROM listing;
INSERT INTO classifications(paper_id,paper_revision,taxonomy_revision,primary_class,
                            model,classified_at)
SELECT id,1,'fixture',topic,'fixture',(day+time '00:10') AT TIME ZONE 'UTC' FROM listing;
INSERT INTO memberships(paper_id,class,source,class_version,paper_revision)
SELECT id, topic, 'classifier', version, 1 FROM listing JOIN classes ON slug = topic;
INSERT INTO effective_grades(paper_id,topic,fit,grade,rarity)
SELECT id, topic, 'related', 'relevant', 'rare' FROM listing;
INSERT INTO rarities(paper_id,level,best_topic,weight)
SELECT id, 'rare', topic, 'solid' FROM listing;
INSERT INTO gists(paper_id,paper_revision,text,source,model)
SELECT id,1,'Fixed response for experiment ' || i,'abstract','fixture' FROM listing;
INSERT INTO analyses(paper_id,paper_revision,primary_class,gist,weight,weight_reason,
                     contribution,releases_code,releases_weights,model)
SELECT id,1,topic,'Fixed response for experiment ' || i,'solid','Measured.',
       'method',false,false,'fixture' FROM listing;
INSERT INTO verdicts(paper_id,topic,topic_version,paper_revision,fit,reason,opinions,recorded_at)
SELECT id, topic, version, 1, 'related', 'In scope.', '{}', (day+time '00:30') AT TIME ZONE 'UTC'
FROM listing JOIN topics ON class=topic;
-- Keep the draw inside Quality's rolling 90-day window.
INSERT INTO calibration_sessions(seed) VALUES (42);
INSERT INTO calibration_items(session_id,position,paper_id,topic,why,verdict_id,answer,answered_at)
SELECT s.id, row_number() OVER (ORDER BY v.paper_id), v.paper_id, v.topic, 'above', v.id,
       'related', s.drawn_at
FROM calibration_sessions s CROSS JOIN verdicts v
WHERE v.topic='cot-faithfulness' ORDER BY v.paper_id LIMIT 10;
INSERT INTO runs(kind,started_at,finished_at,fetched,inserted)
SELECT 'nightly',day::timestamp AT TIME ZONE 'UTC', (day+time '01:00') AT TIME ZONE 'UTC',
       count(*), count(*) FROM listing GROUP BY day ORDER BY day;
INSERT INTO jobs(kind,scope,state,papers,done)
SELECT 'process',jsonb_build_object('papers',jsonb_build_array(id)),'done',1,1
FROM listing WHERE i <= 30;
INSERT INTO work_items(id,kind,key,state,outcome,ended_at,work_class,submitted_at)
VALUES (10000,'nightly','fixture','ended','done',now(),'nightly',now());
INSERT INTO work_items(id,kind,key,state,outcome,ended_at,work_class,submitted_at,parent_id)
SELECT 10000+i, 'nightly:'||step, '100:'||step,'ended','done',now(),'nightly:'||step,now(),10000
FROM unnest(ARRAY['intake','classify','analyse','grade','passes','digests'])
WITH ORDINALITY AS steps(step,i);
INSERT INTO work_items(kind,key,state,outcome,ended_at,work_class,submitted_at)
SELECT 'fulltext', i::text,'ended','done',now(),'fulltext/automatic', now()
FROM generate_series(1000,3499) AS i;
INSERT INTO night_passes(night_id,pass_id,work_id,dispatched,waited,blocked,drained)
SELECT 10000,key::bigint,id,true,false,false,false FROM work_items WHERE kind='fulltext';
INSERT INTO digests(topic,period,day,state,gist,text,counts,run_id,best_rarity)
SELECT 'cot-faithfulness','day',(started_at AT TIME ZONE 'UTC')::date,
       'written','Latest results.','Three papers.',
       '{"papers":3,"picks":3,"related":3}',id,'rare'
FROM runs WHERE started_at < '2026-11-30 00:00:00+00';
INSERT INTO digest_papers(digest_id,paper_id,role,position,paper_revision,title,
                          fit,grade,rarity,graded_on)
SELECT d.id, p.id, 'pick', row_number() OVER (PARTITION BY d.id ORDER BY p.id),
       1, p.title, 'related','relevant','rare', d.topic
FROM digests d CROSS JOIN LATERAL (
    SELECT l.id FROM listing l WHERE l.topic=d.topic AND l.day=d.day ORDER BY l.id LIMIT 3
) chosen JOIN papers p ON p.id=chosen.id;
"""

# Route, path through the returned JSON, expected value or number of entries.
FLOWS = {
    "/digests/days/2026-11-27": (("digests", 0, "papers"), 3),
    "/topics": ((0, "topics", 0, "papers"), 4750),
    "/papers": (("total",), 50000),
    "/papers/2611.00001": (("id",), "2611.00001"),
    "/jobs": (("done",), 20),
    "/activity": (("groups",), 25),
    "/activity/attention": ((), 0),
    "/activity/pressure": (("waiters",), 0),
    "/activity/groups/night:10000": (("night", "steps"), 6),
    "/activity/nights/10000/passes": (("passes",), 25),
    "/activity/items/10000": (("history", "work_id"), 10000),
    "/settings/schedule": (("jobs", 0, "kind"), "nightly"),
    "/summary": (("status", "papers"), 2500),
    "/settings/quality": (("calibration", 0, "precision_n"), 10),
    "/settings/runs": ((), 30),
    "/settings/calibrate": ((0, "answered"), 10),
    "/jobs/replays/offer": (("papers",), 100),
    "/papers?q=dictionary": (("total",), 500),
    "/papers?q=sparse+features": (("total",), 14250),
}

# Unit statements per request, including the replay offer's locks. Schedule reads config only.
BUDGETS = {
    "/digests/days/2026-11-27": 9,
    "/topics": 6,
    "/papers": 5,
    "/papers/2611.00001": 22,
    "/jobs": 3,
    "/activity": 5,
    "/activity/attention": 2,
    "/activity/pressure": 0,
    "/activity/groups/night:10000": 5,
    "/activity/nights/10000/passes": 2,
    "/activity/items/10000": 7,
    "/settings/schedule": 0,
    "/summary": 17,
    "/settings/quality": 15,
    "/settings/runs": 1,
    "/settings/calibrate": 1,
    "/jobs/replays/offer": 18,
    "/papers?q=dictionary": 5,
    "/papers?q=sparse+features": 5,
}
# In addition to incidents, these reads look up open deliveries with blocked cursors.
CONFIGURED_BUDGETS = {
    route: BUDGETS[route] + 1
    for route in (
        "/activity",
        "/activity/attention",
        "/activity/groups/night:10000",
        "/activity/items/10000",
    )
}
SAMPLES = 20


@pytest.mark.parametrize("configured", [False, True], ids=["unconfigured", "configured"])
async def test_api(
    conn: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, configured: bool
):
    budgets = CONFIGURED_BUDGETS if configured else BUDGETS
    assert FLOWS.keys() == BUDGETS.keys()
    # The offer reads both label files. Use fixed Focus papers from the collection.
    (tmp_path / "fit.csv").write_text(
        "paper_id,topic,fit,cohort\n"
        + "".join(f"2610.{i:05d},cot-faithfulness,related,owner\n" for i in range(10, 1001, 10))
    )
    (tmp_path / "regression.csv").write_text("paper_id,topic,tier,source\n")
    monkeypatch.setattr(replay, "LABELS", tmp_path)
    await settling.save_tree(conn, TREE)
    await conn.execute(COLLECTION)
    integration = SimpleNamespace(name="notion", description="Benchmark integration")
    if configured:
        await in_write(conn, outbox.cursor, integration.name)
    for table in (
        "papers",
        "classifications",
        "memberships",
        "effective_grades",
        "rarities",
        "gists",
        "analyses",
        "verdicts",
    ):
        await conn.execute(f"ANALYZE {table}")

    statements = 0
    original = ReadUnit.execute

    async def counted(self, *args, **kwargs):
        nonlocal statements
        if attribution() != Attribution.system("telemetry"):
            statements += 1
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ReadUnit, "execute", counted)

    async def sample(client: AppClient, route: str) -> tuple[float, int]:
        nonlocal statements
        statements = 0
        start = perf_counter()
        response = await client.get("/api" + route)
        elapsed = (perf_counter() - start) * 1000
        response.raise_for_status()
        path, expected = FLOWS[route]
        value = response.json()
        for key in path:
            value = value[key]
        assert (len(value) if isinstance(value, list) else value) == expected, route
        return elapsed, statements

    measured = {}
    for route in budgets:
        observations: dict[str, list[tuple[float, int]]] = {"cold": [], "warm": []}
        for _ in range(SAMPLES):
            # Cold is the first request on a new app/pool, not a Postgres or OS cache flush.
            app = create_app(
                conn.test_dsn,
                "bench",
                db=gate_on(conn),
                integrations=[integration] if configured else None,
            )
            app.state.recorder = Recorder(app.state.db)
            async with (
                AppClient(
                    app, base_url="http://test", headers={"authorization": "Bearer bench"}
                ) as client,
                app.state.recorder.running(),
            ):
                for samples in observations.values():
                    samples.append(await sample(client, route))
        for phase, samples in observations.items():
            times, counts = zip(*samples, strict=True)
            assert min(counts) == max(counts), route
            assert counts[0] > 0 or budgets[route] == 0, route
            result = {
                "route": route,
                "phase": phase,
                "configured": configured,
                "queries": max(counts),
                "median_ms": round(median(times), 2),
                "p95_ms": round(sorted(times)[ceil(0.95 * len(times)) - 1], 2),
            }
            print("\n" + json.dumps(result), flush=True)
            measured[route] = max(max(counts), measured.get(route, 0))
    recorded = await (
        await conn.execute("SELECT sum(n) AS requests FROM gate_hourly WHERE gate='api'")
    ).fetchone()
    assert recorded and recorded["requests"] == len(budgets) * SAMPLES * 2
    assert measured.keys() == budgets.keys()
    for route, count in measured.items():
        assert count <= budgets[route], route

"""A4 V10. One healthy batching night on a fresh disposable TEST_DATABASE_URL schema.

Run with .venv/bin/python -m pytest -s tests/performance/nightly.py. Set NIGHTLY_PAPERS
to a smaller number for a smoke run. Compare the JSON lines from separate invocations.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from time import perf_counter

import pytest

from litwatch.config import Config, Intake
from litwatch.core import Paper
from litwatch.core.work import NIGHTLY_COMMAND, STEPS, ItemState, Outcome, step_of
from litwatch.gates.database import DatabaseGate
from litwatch.intake import atom, oai
from litwatch.jobs import nightly
from litwatch.llm import ModelGate
from litwatch.store import runs, work
from litwatch.store.calls import CallJournal
from tests import settling, working
from tests.conftest import TREE, paper
from tests.fakes import BatchingProvider, ScriptedProvider
from tests.feeds import feed
from tests.scripted import CONFIG, Scripted, decision
from tests.sessions import Session, in_read


def night_papers(size: int = 2500) -> list[Paper]:
    """One Monday listing. Distinct titles keep requests out of each other's flights and cache."""
    return [
        paper(
            f"2611.{i:05d}",
            title=f"Tool use in language agents, experiment {i}",
            abstract="We measure how memory changes a language agent's choice of tools.",
            published="2026-11-27T00:00:00Z",
        )
        for i in range(1, size + 1)
    ]


async def _bytes(conn: Session) -> int:
    """Allocated space in this test's schema, counting indexes and TOAST once via each table."""
    row = await (
        await conn.execute(
            "SELECT sum(pg_total_relation_size(oid)) AS bytes FROM pg_class "
            "WHERE relnamespace = current_schema()::regnamespace AND relkind IN ('r', 'm')"
        )
    ).fetchone()
    return int(row["bytes"])


async def _verify(conn: Session, item_id: int, papers: list[Paper]) -> None:
    size = len(papers)
    parent = await working.item(conn, item_id)
    assert parent.outcome == Outcome.DONE and parent.run_id is not None
    steps = await in_read(conn, work.children, item_id)
    assert [step_of(s.kind) for s in steps] == list(STEPS)
    assert all(s.outcome == Outcome.DONE for s in steps)
    run = await in_read(conn, runs.get, parent.run_id)
    assert run and run["finished_at"] and run["error"] is None
    assert run["fetched"] == run["inserted"] == size
    assert await in_read(conn, runs.judged_shares, parent.run_id) == dict.fromkeys(
        ("classify", "analyse", "grade"), (size, 0)
    )
    # Field topics have no daily writer. This fresh schema has no previous week to recap.
    assert run["counts"]["digests_nothing_new"] == 5
    judged = await (
        await conn.execute(
            "SELECT paper_id FROM classifications JOIN analyses USING (paper_id) "
            "JOIN verdicts USING (paper_id) WHERE classifications.primary_class = 'agents' "
            "AND topic = 'agents' AND fit = 'related' ORDER BY paper_id"
        )
    ).fetchall()
    assert [row["paper_id"] for row in judged] == [p.id for p in papers]
    calls = await (
        await conn.execute(
            "SELECT operation, count(*) AS sent, count(DISTINCT paper_id) FILTER "
            "(WHERE output IS NOT NULL AND error IS NULL AND run_id = %s) AS accepted, "
            "count(batch_id) AS batched FROM inference_calls GROUP BY operation",
            (parent.run_id,),
        )
    ).fetchall()
    assert {c["operation"]: (c["sent"], c["accepted"], c["batched"]) for c in calls} == {
        "classify": (size, size, 0),
        "analyse": (size, size, size),
        "field_grade": (size, size, size),
    }


async def test_nightly(conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch):
    size = int(os.environ.get("NIGHTLY_PAPERS", "2500"))
    assert 1 <= size <= 2500
    papers = night_papers(size)
    await settling.save_tree(conn, TREE)
    config = Config(models=CONFIG.models, intake=Intake(categories=("cs.CL",)))
    now = datetime.now(UTC)
    monkeypatch.setattr(atom, "fetch_category", lambda *_: atom.parse_feed(feed()))
    monkeypatch.setattr(oai, "fetch_category", lambda *a, **kw: oai.OaiBatch(papers, now))
    monkeypatch.setattr(working, "WAIT", 1800)
    scope = nightly.scope()
    scope.update(
        today="2026-11-30", night=[now.isoformat(), (now + timedelta(hours=1)).isoformat()]
    )

    scripted = Scripted()
    scripted.decisions = dict.fromkeys((p.title for p in papers), decision("agents", agents=0.9))
    batch = BatchingProvider("anthropic", scripted.respond)
    providers = {
        "openrouter": ScriptedProvider("openrouter", scripted.respond),
        "anthropic": batch,
    }
    # Flush as each step fills its batch. A short quiet timer can split it under load.
    models = ModelGate(
        config.models, providers, CallJournal(db), batch_options={"max_requests": size}
    )
    before = await _bytes(conn)
    async with models, working.served(db, config, models=models):
        start = perf_counter()
        async with db.write("litwatch nightly") as unit:
            item = await work.submit(unit, NIGHTLY_COMMAND, "v10", scope=scope, turns=True)
        await working.until(working.state_is(conn, item.id, ItemState.ENDED), "the nightly ends")
    elapsed = perf_counter() - start  # include the service's final drain
    retained = await _bytes(conn) - before
    assert [len(keys) for keys in batch.submitted] == [size, size]
    await _verify(conn, item.id, papers)
    gates = await (await conn.execute("SELECT DISTINCT gate FROM gate_hourly")).fetchall()
    assert {"work", "database"} <= {row["gate"] for row in gates}
    sessions = await (
        await conn.execute(
            "SELECT dropped, interrupted, ended_at IS NOT NULL AS drained FROM telemetry_sessions"
        )
    ).fetchall()
    assert sessions == [{"dropped": 0, "interrupted": False, "drained": True}]
    result = {
        "benchmark": "nightly",
        "papers": size,
        "elapsed_seconds": elapsed,
        "retained_bytes": retained,
        "retained_mib_per_1000": retained * 1000 / (size * 2**20),
    }
    print("\n" + json.dumps(result))

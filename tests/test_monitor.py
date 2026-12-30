"""The monitoring side: `/metrics` and `/status` read the run records, a run whose process died
reads as failed, and a nightly that did not happen reads as late. The status document says when
litwatch cannot do its job (data.md, the status document): many papers stopped at once, a
provider failed for its account or for the night; one stuck paper is the app's alone."""

from datetime import UTC, datetime, time, timedelta

import pytest
from prometheus_client.parser import text_string_to_metric_families
from pydantic import BaseModel, ValidationError

from litwatch.api import create_app
from litwatch.api.monitor import Facts, Job, Night, components, create_monitor, due_night, metrics
from litwatch.config import Config, Models, RoleConfig, Schedule, load
from litwatch.core import FAILED_RUNS
from litwatch.core.work import Incident
from litwatch.llm import CallError, Gateway, ProviderError, Reply, Request, Stop, Usage
from litwatch.llm.gateway import KEYS
from litwatch.store import failures, reading, runs
from litwatch.store import fulltext as fulltext_store
from litwatch.store import papers as papers_store
from litwatch.store.calls import CallJournal
from tests import settling
from tests.conftest import FAITH, INTERP, TREE, AppClient, lease_lapses, paper, started
from tests.deep_service import make
from tests.fakes import ScriptedProvider, door
from tests.fakes_http import FakeDeep
from tests.sessions import Session, in_read, in_write

STOPPED = {
    "awaiting_classification": 0,
    "analysis_failed": 0,
    "ungraded": 0,
    "fulltext_failed": 0,
    "digests_failed": 0,
}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    """Both providers' keys set, as on a working install; a test unsets one to see it missing."""
    for variable in KEYS.values():
        monkeypatch.setenv(variable, "k3y")
        monkeypatch.delenv(f"{variable}_FILE", raising=False)


@pytest.fixture
def monitoring_app(conn: Session):
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    return create_app(dsn, "t0ken")


@pytest.fixture
async def monitor(monitoring_app):
    async with AppClient(
        create_monitor(monitoring_app), of=monitoring_app, base_url="http://m"
    ) as c:
        yield c


def parsed(text: str) -> dict[tuple[str, tuple], float]:
    """The exposition as Prometheus reads it; the parser raises on what it would reject."""
    return {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for family in text_string_to_metric_families(text)
        for s in family.samples
    }


def sample(text: str, name: str, job: str = "litwatch/nightly") -> float | None:
    return parsed(text).get((name, (("job_id", job),)))


def component(document: dict, id_: str) -> dict:
    return next(c for c in document["components"] if c["id"] == id_)


@pytest.mark.parametrize(
    ("state", "reported"),
    [("error", "error"), ("private-canary", "not reported")],
)
async def test_deep_sign_in_withholds_oauth_errors(conn: Session, state, reported):
    deep = FakeDeep({})
    deep.auth = {"state": state, "detail": "OAuth refresh failed for private-canary"}
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    app = create_app(dsn, "t0ken", integrations=[make(deep)])
    async with AppClient(create_monitor(app), of=app, base_url="http://m") as http:
        status = await http.get("/status")
        text = (await http.get("/metrics")).text
    assert "private-canary" not in status.text + text
    signin = component(status.json(), "deep")
    assert signin["status"] == "degraded"
    assert signin["reason"] == f"sign-in {reported}; expected ok"
    assert parsed(text)[("litwatch_up", (("dependency", "deep"),))] == 1


async def test_a_finished_nightly_is_measured_from_its_record(conn: Session, monitor):
    run_id = await started(conn, "nightly")
    await in_write(conn, runs.finish, run_id, counts={"classified": 42})

    text = (await monitor.get("/metrics")).text
    assert sample(text, "homelab_job_last_items") == 42
    # An empty queue reads 0, not no data.
    brief_ready = ("litwatch_fulltext_passes", (("kind", "brief"), ("state", "ready")))
    assert parsed(text)[brief_ready] == 0
    assert sample(text, "homelab_job_running") == 0
    assert sample(text, "homelab_job_last_success_timestamp_seconds") >= sample(
        text, "homelab_job_last_run_timestamp_seconds"
    )
    assert sample(text, "homelab_job_last_run_timestamp_seconds", "litwatch/publications") is None
    began = (await in_read(conn, runs.latest, "nightly"))["started_at"].timestamp()
    assert sample(text, "homelab_job_last_run_timestamp_seconds") == pytest.approx(began, abs=1e-3)
    status = (await monitor.get("/status")).json()
    assert status["schema"] == "homelab.status/v1"
    assert component(status, "nightly")["status"] == "healthy"


async def test_a_nightly_whose_process_died_reads_failed_not_running(conn: Session, monitor):
    # A process that opens its run and is killed: its work item's lease lapses, the record
    # stays open.
    run_id = await started(conn, "nightly", alive=True)
    text = (await monitor.get("/metrics")).text
    assert sample(text, "homelab_job_running") == 1
    assert component((await monitor.get("/status")).json(), "nightly")["status"] == "healthy"

    await lease_lapses(conn, run_id)
    text = (await monitor.get("/metrics")).text
    assert sample(text, "homelab_job_running") == 0
    assert sample(text, "homelab_job_last_run_timestamp_seconds") is not None
    assert sample(text, "homelab_job_last_success_timestamp_seconds") == 0
    nightly = component((await monitor.get("/status")).json(), "nightly")
    assert nightly["status"] == "failed"
    assert "ended without closing it" in nightly["reason"]


async def test_a_run_that_raised_reads_failed_with_its_error(conn: Session, monitor):
    run_id = await started(conn, "nightly")
    await in_write(conn, runs.finish, run_id, error="RuntimeError: boom")
    # Before the first success, last success is 0, so a first failure alerts as one.
    text = (await monitor.get("/metrics")).text
    assert sample(text, "homelab_job_last_success_timestamp_seconds") == 0
    nightly = component((await monitor.get("/status")).json(), "nightly")
    assert nightly["status"] == "failed"
    assert "boom" in nightly["reason"] and "expected" in nightly["reason"]


async def test_what_the_owner_acknowledged_still_reaches_the_status_document(
    conn: Session, monitor
):
    # Acknowledge on Needs you clears the app's run status only (DESIGN.md, Needs you).
    await settling.save_tree(conn, TREE)
    await conn.execute(
        "INSERT INTO digests (topic, period, day, state, acknowledged_at) "
        "VALUES (%s, 'day', '2026-10-18', 'failed', now())",
        (FAITH.slug,),
    )
    assert (await in_read(conn, reading.status))["digests_failed"] == 0
    assert parsed((await monitor.get("/metrics")).text)[("litwatch_digests_failed", ())] == 1
    assert component((await monitor.get("/status")).json(), "digests")["status"] == "degraded"


SCHEDULED = Config(schedule=Schedule(enabled=True, timezone="America/Denver"))


def facts(now: datetime, success_started: datetime | None, running: bool = False) -> Facts:
    ok = (
        {"started_at": success_started, "finished_at": success_started} if success_started else None
    )
    state = "running" if running else "quiet" if ok else "none"
    return Facts(
        now=now,
        jobs={"nightly": Job(ok, ok, running), "publications": Job(None, None, False)},
        status={"state": state, **STOPPED},
        passes={},
        cursors={},
        spend=[],
    )


def test_the_results_of_a_night_are_due_at_nine():
    # 02:00 nightly, 07:30 deadline, Denver (UTC-6 in October): due at 09:00, 15:00 UTC.
    fired, due = due_night(SCHEDULED, datetime(2026, 10, 20, 16, 0, tzinfo=UTC))
    assert (fired.astimezone(UTC), due.astimezone(UTC)) == (
        datetime(2026, 10, 20, 8, 0, tzinfo=UTC),
        datetime(2026, 10, 20, 15, 0, tzinfo=UTC),
    )
    # Before 09:00 the night before's is the one due.
    fired, _ = due_night(SCHEDULED, datetime(2026, 10, 20, 14, 0, tzinfo=UTC))
    assert fired.astimezone(UTC) == datetime(2026, 10, 19, 8, 0, tzinfo=UTC)
    assert due_night(Config(), datetime(2026, 10, 20, 16, 0, tzinfo=UTC)) is None


def test_a_missed_night_reads_degraded_and_a_done_one_healthy():
    now = datetime(2026, 10, 20, 16, 0, tzinfo=UTC)
    tonight = datetime(2026, 10, 20, 8, 0, 5, tzinfo=UTC)
    last_night = datetime(2026, 10, 19, 8, 0, 5, tzinfo=UTC)
    assert components(facts(now, tonight), SCHEDULED)[0]["status"] == "healthy"
    late = components(facts(now, last_night), SCHEDULED)[0]
    assert late["status"] == "degraded"
    assert "expected one by 2026-10-20T09:00:00-06:00" in late["reason"]
    # Still running past the time the owner reads: late all the same.
    running = components(facts(now, last_night, running=True), SCHEDULED)[0]
    assert running["status"] == "degraded"
    assert "still running" in running["reason"]
    # The scheduler off (the switch night): no night is expected.
    assert components(facts(now, last_night), Config())[0]["status"] == "healthy"


def test_every_unhealthy_component_says_why():
    f = facts(datetime(2026, 10, 20, 16, 0, tzinfo=UTC), None)
    f.status |= {"digests_failed": 1}
    f.night = Night(7, 100, {"analysis": 6}, {"openrouter": {"failed": 3, "replied": 0}})
    f.probes = {"archive": "ConnectError: refused", "deep": None}
    f.signin = {"state": "ok"}
    found = {c["id"]: c for c in components(f, SCHEDULED)}
    assert {i: c["status"] for i, c in found.items()} == {
        "nightly": "degraded",
        "work": "healthy",
        "nightly-work": "healthy",
        "pipeline": "degraded",
        "digests": "degraded",
        "provider-anthropic": "healthy",
        "provider-openrouter": "degraded",
        "archive": "failed",
        "deep": "healthy",
        "budget": "healthy",
    }
    assert all(c.get("reason") for c in found.values() if c["status"] != "healthy")
    assert "6 at analysis" in found["pipeline"]["reason"]
    assert "expected an answer within 3 s" in found["archive"]["reason"]
    assert parsed(metrics(f))[("litwatch_up", (("dependency", "archive"),))] == 0


def test_a_spring_forward_morning_finds_the_night_before():
    # 2027-03-14: 02:00 does not exist in Denver; at 08:00 local (14:00 UTC) the 13th's is due.
    fired, _ = due_night(SCHEDULED, datetime(2027, 3, 14, 14, 0, tzinfo=UTC))
    assert fired.astimezone(UTC) == datetime(2027, 3, 13, 9, 0, tzinfo=UTC)


def test_the_deadline_moves_due():
    late_deadline = Config(schedule=Schedule(enabled=True, timezone="UTC", deadline=time(9, 0)))
    _, due = due_night(late_deadline, datetime(2026, 10, 20, 12, 0, tzinfo=UTC))
    assert due == datetime(2026, 10, 20, 10, 30, tzinfo=UTC)


def test_label_values_are_escaped():
    f = facts(datetime(2026, 10, 20, 16, 0, tzinfo=UTC), None)
    f.passes = {("pdf", 'say "hi"\\n'): 1}
    labels = (("kind", "pdf"), ("state", 'say "hi"\\n'))
    assert parsed(metrics(f))[("litwatch_fulltext_passes", labels)] == 1


def test_more_papers_stopped_at_one_step_than_two_percent_of_the_night_turn_pipeline():
    f = facts(datetime(2026, 10, 20, 16, 0, tzinfo=UTC), None)

    def pipeline(stopped: dict[str, int], classified: int) -> dict:
        f.night = Night(7, classified, stopped, {})
        return next(c for c in components(f, Config()) if c["id"] == "pipeline")

    # 530 classified: up to 10.6 at one step is a bad night for those papers, not for litwatch.
    assert pipeline({"analysis": 10, "grading": 10, "fulltext": 10}, 530)["status"] == "healthy"
    many = pipeline({"analysis": 3, "fulltext": 11}, 530)
    assert many["status"] == "degraded"
    assert many["reason"] == (
        "papers stopped in nightly 7, which classified 530: 11 at the Brief and Weight passes; "
        "expected at most 10.6 at a step"
    )
    # A quiet night still allows five.
    assert pipeline({"classification": 5}, 20)["status"] == "healthy"
    assert pipeline({"classification": 6}, 20)["status"] == "degraded"


PAPERS = [paper(f"2610.{n:05d}") for n in range(1, 9)]


async def stop(conn: Session, p, step: str = "grading", topic: str = FAITH.slug) -> None:
    """Unusable answers `FAILED_RUNS` runs in a row: the step waits for the owner."""
    for _ in range(FAILED_RUNS):
        await in_write(conn, failures.failed, p, step, "unusable", counts=True, topic=topic)


async def night(conn: Session, classified: int = 100) -> int:
    """A nightly that started an hour ago and ends now."""
    row = await (
        await conn.execute(
            "INSERT INTO runs (kind, started_at, finished_at, counts) "
            "VALUES ('nightly', now() - interval '1 hour', now(), %s) RETURNING id",
            (f'{{"classified": {classified}}}',),
        )
    ).fetchone()
    return row["id"]


async def test_a_single_stuck_paper_leaves_pipeline_healthy(conn: Session, monitor):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, PAPERS)
    await stop(conn, PAPERS[0])
    await night(conn)
    assert component((await monitor.get("/status")).json(), "pipeline")["status"] == "healthy"
    # It waits on Needs you, and the metrics still count it.
    grading = ("litwatch_stuck_papers", (("step", "grading"),))
    assert parsed((await monitor.get("/metrics")).text)[grading] == 1


async def test_many_papers_stopped_at_one_step_in_the_night_turn_pipeline_degraded(
    conn: Session, monitor
):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, PAPERS)
    for p in PAPERS[:5]:  # five papers, each on two topics: five
        await stop(conn, p)
        await stop(conn, p, topic=INTERP.slug)
    await stop(conn, PAPERS[5])  # stopped the night before
    await conn.execute(
        "UPDATE step_failures SET failed_at = now() - interval '1 day' WHERE paper_id = %s",
        (PAPERS[5].id,),
    )
    await in_write(
        conn, failures.failed, PAPERS[6], "grading", "unusable", counts=True, topic=FAITH.slug
    )
    run = await night(conn)  # one failed run is not stopped
    assert component((await monitor.get("/status")).json(), "pipeline")["status"] == "healthy"

    await stop(conn, PAPERS[7])
    await conn.execute("UPDATE runs SET finished_at = now() WHERE id = %s", (run,))
    pipeline = component((await monitor.get("/status")).json(), "pipeline")
    assert pipeline["status"] == "degraded"
    assert pipeline["reason"] == (
        f"papers stopped in nightly {run}, which classified 100: 6 at grading; "
        "expected at most 5 at a step"
    )


async def test_brief_and_weight_passes_count_when_they_stop_and_deep_passes_do_not(
    conn: Session, monitor
):
    await in_write(conn, papers_store.upsert, PAPERS)
    kinds = [(p, "deep") for p in PAPERS[:6]] + [
        (p, ("brief", "weight")[i % 2]) for i, p in enumerate(PAPERS[:6])
    ]
    for p, kind in kinds:
        await conn.execute(
            "INSERT INTO fulltext_passes (paper_id, paper_revision, kind, reason, state, "
            "priority, failed_runs) VALUES (%s, 1, %s, 'r', 'ready', 1, %s)",
            (p.id, kind, FAILED_RUNS - 1),
        )
    # Every try claimed before the night started, each failing a third time in it.
    text = await in_write(conn, fulltext_store.claim, timedelta(hours=1), limit=20)
    deep = await in_write(conn, fulltext_store.claim, timedelta(hours=1), limit=20, deep=True)
    await conn.execute("UPDATE fulltext_passes SET tried_at = now() - interval '1 day'")
    assert (len(text), len(deep)) == (6, 6)  # `deep` has the Deep passes' service failures
    for t in deep + text[:5]:
        await in_write(conn, fulltext_store.failed, t, "no text to be had", counts=True)
    run = await night(conn)
    assert component((await monitor.get("/status")).json(), "pipeline")["status"] == "healthy"

    await in_write(conn, fulltext_store.failed, text[5], "no text to be had", counts=True)
    await conn.execute("UPDATE runs SET finished_at = now() WHERE id = %s", (run,))
    pipeline = component((await monitor.get("/status")).json(), "pipeline")
    assert "6 at the Brief and Weight passes" in pipeline["reason"]


class Yes(BaseModel):
    yes: bool


def question(about: str) -> Request:
    return Request(system="s", user=about, output=Yes)


def answer(role: RoleConfig, request: Request) -> str | Reply | ProviderError:
    usage = Usage(model=role.model, via=role.provider, cost=0.001)
    match request.user:
        case "revoked":
            return ProviderError("AuthenticationError (HTTP 401): invalid API key", account=True)
        case "down":
            return ProviderError("InternalServerError: 503", transient=True)
        case "slow":
            return ProviderError("APITimeoutError", timeout=True)
        case "refused":
            return Reply("", Stop.REFUSED, usage, refusal="bio")
    return '{"yes": true}'


def gateway(gate, run: int) -> Gateway:
    models = Models(
        analyse=RoleConfig(provider="anthropic", model="a"),
        brief=RoleConfig(provider="openrouter", model="lab/b"),
    )
    providers = {n: ScriptedProvider(n, answer) for n in ("anthropic", "openrouter")}
    return door(models, providers, CallJournal(gate, run), retry_delays=(0.0,))


@pytest.mark.parametrize(
    "error",
    [
        "account: user_id=private-canary",
        "account: PermissionDeniedError: Error code: 403 - Project proj_private-canary denied",
    ],
)
async def test_status_does_not_echo_an_account_error_written_by_an_older_image(
    conn: Session, monitor, error
):
    await conn.execute(
        "INSERT INTO provider_observations(provider,account_error,account_error_at) "
        "VALUES ('openrouter',%s,now())",
        (error,),
    )
    status = await monitor.get("/status")
    assert component(status.json(), "provider-openrouter")["status"] == "degraded"
    assert "private-canary" not in status.text
    assert "private-canary" not in (await monitor.get("/metrics")).text


async def test_an_account_error_fails_its_provider_until_its_next_reply(
    conn: Session, gate, monitor
):
    gw = gateway(gate, await started(conn, "nightly"))

    async def anthropic() -> dict:
        return component((await monitor.get("/status")).json(), "provider-anthropic")

    await gw.ask("analyse", question("fine"))
    with pytest.raises(CallError) as found:
        await gw.ask("analyse", question("revoked"))
    assert found.value.kind == "account"
    failed = await anthropic()
    assert failed["status"] == "degraded"
    assert failed["reason"].startswith(
        "account: AuthenticationError (HTTP 401): invalid API key at "
    )
    assert failed["reason"].endswith(", no reply since; expected a reply after it")
    # An answer from the journal is not the provider's reply; the other provider's is not either.
    await gw.ask("analyse", question("fine"))
    await gw.ask("brief", question("fine"))
    assert (await anthropic())["status"] == "degraded"
    # Any reply is, a refusal included.
    with pytest.raises(CallError):
        await gw.ask("analyse", question("refused"))
    assert (await anthropic())["status"] == "healthy"


async def test_a_night_with_failed_calls_and_no_reply_from_a_provider_fails_it(
    conn: Session, gate, monitor
):
    run = await started(conn, "nightly")
    gw = gateway(gate, run)
    await gw.ask("brief", question("fine"))  # before the night: reused in it
    gw.journal = CallJournal(gate, run := await started(conn, "nightly"))
    for about in ("down", "slow"):
        with pytest.raises(CallError):
            await gw.ask("brief", question(about))
    await gw.ask("brief", question("fine"))
    with pytest.raises(CallError):
        await gw.ask("analyse", question("down"))
    await gw.ask("analyse", question("fine"))

    def provider(document: dict, name: str) -> dict:
        return component(document, f"provider-{name}")

    # Still running: the night is not over.
    assert provider((await monitor.get("/status")).json(), "openrouter")["status"] == "healthy"
    await in_write(conn, runs.finish, run)
    document = (await monitor.get("/status")).json()
    assert provider(document, "anthropic")["status"] == "healthy"
    openrouter = provider(document, "openrouter")
    assert openrouter["status"] == "degraded"
    # Each send is a call of its own: "down", tried again, failed twice.
    assert openrouter["reason"] == (
        f"3 calls in nightly {run} failed and none had a reply; expected a reply"
    )
    # An evaluation's reply in the night is not the provider's to the night.
    evaluation = await started(conn, "eval")
    await conn.execute(
        "INSERT INTO inference_calls (run_id, operation, request_key, usage, responded_at) "
        "SELECT %s, 'brief', 'eval', %s, finished_at FROM runs WHERE id = %s",
        (evaluation, '{"model": "lab/b", "via": "openrouter"}', run),
    )
    assert provider((await monitor.get("/status")).json(), "openrouter")["status"] == "degraded"
    # A reply in the night that settled an older run's call (a dead run's batch) is the night's.
    (_,) = await (
        await conn.execute(
            "UPDATE inference_calls SET responded_at = r.finished_at "
            "FROM runs r WHERE r.id = %s AND inference_calls.run_id NOT IN (r.id, %s) "
            "AND usage->>'via' = 'openrouter' RETURNING inference_calls.id",
            (run, evaluation),
        )
    ).fetchall()
    assert provider((await monitor.get("/status")).json(), "openrouter")["status"] == "healthy"


async def test_a_provider_a_role_uses_without_its_key_is_degraded(monitor, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    document = (await monitor.get("/status")).json()
    assert component(document, "provider-anthropic")["status"] == "healthy"
    openrouter = component(document, "provider-openrouter")
    assert openrouter["status"] == "degraded"
    assert openrouter["reason"] == (
        "no key: neither OPENROUTER_API_KEY nor OPENROUTER_API_KEY_FILE is set; "
        "expected one, as a configured role uses it"
    )
    # A key given as a file counts.
    (tmp_path / "key").write_text("k3y\n")
    monkeypatch.setenv("OPENROUTER_API_KEY_FILE", str(tmp_path / "key"))
    document = (await monitor.get("/status")).json()
    assert component(document, "provider-openrouter")["status"] == "healthy"
    # One that cannot be read is a reason, not a failed status.
    monkeypatch.setenv("OPENROUTER_API_KEY_FILE", str(tmp_path / "gone"))
    openrouter = component((await monitor.get("/status")).json(), "provider-openrouter")
    assert openrouter["status"] == "degraded"
    assert openrouter["reason"].startswith(
        "no key: OPENROUTER_API_KEY_FILE cannot be read (No such file or directory)"
    )


def test_nightly_failure_stays_visible_among_older_archive_warnings():
    f = facts(datetime.now(UTC), None)
    f.incidents = [Incident(i, "fulltext", "archive", 1800) for i in range(10)]
    f.incidents.append(Incident(22, "nightly:analyse", "failures", 61))
    warnings = {x["id"]: x["reason"] for x in components(f, SCHEDULED) if "reason" in x}
    assert "10 warnings" in warnings["work"] and "7 more" in warnings["work"]
    assert "archive" in warnings["work"]
    assert "22 (nightly:analyse)" in warnings["nightly-work"]
    assert "failures" in warnings["nightly-work"]


def test_intake_pause_uses_an_offset_in_the_config_file(tmp_path):
    path = tmp_path / "litwatch.toml"
    path.write_text("[schedule]\nenabled = false\nintake_only_since = 2026-12-30T08:00:00-08:00\n")
    schedule = load(path).schedule
    since = datetime(2026, 12, 30, 16, tzinfo=UTC)
    assert schedule.intake_pause(since) == since
    assert schedule.intake_pause(since - timedelta(seconds=1)) is None

    path.write_text("[schedule]\nintake_only_since = 2026-12-30T08:00:00\n")
    with pytest.raises(ValidationError, match="needs a UTC offset"):
        load(path)


async def test_only_the_explicit_pause_ignores_completed_nightly_history(
    conn: Session, monitor, monitoring_app, monkeypatch
):
    since = datetime.now(UTC) - timedelta(hours=1)
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, PAPERS[:6])
    for p in PAPERS[:6]:
        await stop(conn, p)
    run_id = await started(conn, "nightly")
    await in_write(conn, runs.finish, run_id, error="old failure", counts={"classified": 42})
    await conn.execute(
        "UPDATE runs SET started_at = %s, finished_at = %s WHERE id = %s",
        (since - timedelta(hours=2), since - timedelta(minutes=1), run_id),
    )
    await conn.execute("UPDATE step_failures SET failed_at = %s", (since - timedelta(hours=1),))
    await conn.execute(
        "INSERT INTO inference_calls (run_id, operation, request_key, usage, error) "
        "VALUES (%s, 'brief', 'old', '{\"model\": \"m\", \"via\": \"openrouter\"}', 'timeout')",
        (run_id,),
    )

    async def assert_old_failure() -> None:
        document = (await monitor.get("/status")).json()
        assert component(document, "nightly")["status"] == "failed"
        assert component(document, "pipeline")["status"] == "degraded"
        assert component(document, "provider-openrouter")["status"] == "degraded"
        assert all(c["id"] != "intake" for c in document["components"])

    await assert_old_failure()
    monitoring_app.state.config = Config(schedule=Schedule(enabled=True, intake_only_since=since))
    await assert_old_failure()
    monitoring_app.state.config = Config(schedule=Schedule(intake_only_since=since))
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    document = (await monitor.get("/status")).json()
    for name in ("nightly", "pipeline", "provider-openrouter", "intake"):
        assert component(document, name)["status"] == "healthy"
    assert component(document, "provider-anthropic")["status"] == "degraded"
    assert sample((await monitor.get("/metrics")).text, "homelab_job_last_items") == 42
    assert (await in_read(conn, reading.status))["error"] == "old failure"

    await conn.execute(
        "INSERT INTO provider_observations (provider, account_error, account_error_at) "
        "VALUES ('openrouter', 'account: AuthenticationError', now())"
    )
    provider = component((await monitor.get("/status")).json(), "provider-openrouter")
    assert provider["status"] == "degraded" and "account" in provider["reason"]

    manual = await started(conn, "nightly", alive=True)
    await lease_lapses(conn, manual)
    nightly = component((await monitor.get("/status")).json(), "nightly")
    assert nightly["status"] == "failed" and "ended without closing it" in nightly["reason"]
    await in_write(conn, runs.finish, manual, error="manual failure")
    nightly = component((await monitor.get("/status")).json(), "nightly")
    assert nightly["status"] == "failed" and "manual failure" in nightly["reason"]


async def test_intake_health_reads_harvest_runs_from_the_pause(
    conn: Session, monitor, monitoring_app
):
    now = datetime.now(UTC)
    since = now - timedelta(days=2)
    monitoring_app.state.config = Config(schedule=Schedule(intake_only_since=since))

    async def begin(kind: str = "intake") -> int:
        run = await started(conn, "intake", alive=True)
        await conn.execute(
            "UPDATE work_items SET kind = %s WHERE id = (SELECT work_id FROM runs WHERE id = %s)",
            (f"command:{kind}", run),
        )
        return run

    async def record(kind: str, at: datetime, **fields) -> int:
        run = await begin(kind)
        await in_write(conn, runs.finish, run, **fields)
        await conn.execute(
            "UPDATE runs SET started_at = %s, finished_at = %s WHERE id = %s", (at, at, run)
        )
        return run

    async def intake() -> dict:
        return component((await monitor.get("/status")).json(), "intake")

    await record("intake", since - timedelta(minutes=1), intake={"status": "complete"})
    assert (await intake())["status"] == "degraded"
    first = await begin()
    assert "no harvest completed" in (await intake())["reason"]
    await conn.execute("UPDATE runs SET started_at = %s WHERE id = %s", (since, first))
    assert "still running" in (await intake())["reason"]
    await in_write(conn, runs.finish, first, intake={"status": "complete"})
    assert (await intake())["status"] == "healthy"
    await conn.execute(
        "UPDATE runs SET finished_at = %s WHERE id = %s", (now - timedelta(hours=37), first)
    )
    stale = await intake()
    assert stale["status"] == "degraded" and "36 hours" in stale["reason"]

    retry = await begin()
    assert (await intake())["status"] == "degraded"
    await in_write(conn, runs.finish, retry, intake={"status": "partial"})
    partial = await intake()
    assert partial["status"] == "degraded" and "incomplete" in partial["reason"]
    retry = await begin()
    assert "incomplete" in (await intake())["reason"]
    await in_write(conn, runs.finish, retry, error="harvest failed")
    await conn.execute(
        "UPDATE runs SET started_at = %s, finished_at = %s WHERE id = %s",
        (now - timedelta(hours=38), now - timedelta(hours=37), retry),
    )
    await record("intake-catalog", now, error="catalog failed")
    await record("intake-archive", now, intake={"status": "complete", "source": "archive"})
    await in_write(conn, runs.finish, await started(conn, "intake"), intake={"source": "archive"})
    failed = await intake()
    assert failed["status"] == "failed" and "harvest failed" in failed["reason"]

    retry = await begin()
    assert (await intake())["status"] == "failed"
    await conn.execute(
        "UPDATE runs SET started_at = %s WHERE id = %s", (now - timedelta(hours=36), retry)
    )
    stalled = await intake()
    assert stalled["status"] == "failed"
    assert "harvest failed" in stalled["reason"] and "still running" in stalled["reason"]
    await in_write(conn, runs.finish, retry, intake={"status": "complete"}, fetched=0)
    assert (await intake())["status"] == "healthy"
    last = await begin()
    assert (await intake())["status"] == "healthy"
    await lease_lapses(conn, last)
    dead = await intake()
    assert dead["status"] == "failed" and "ended without closing it" in dead["reason"]

"""The gateway: one request through either provider, cost, failures, the journal and reuse."""

import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2
import openai
import pytest
from openai.types.batch import Errors
from openai.types.batch_error import BatchError
from pydantic import BaseModel

from litwatch.config import ROLES, Models, RoleConfig
from litwatch.llm import CallError, Gateway, ProviderError, Reply, Request, Stop, Usage
from litwatch.llm import ceiling as ceilings
from litwatch.llm.anthropic import AnthropicProvider, messages_request
from litwatch.llm.context import spending
from litwatch.llm.openai import BASE_URL, OpenAIProvider, responses_request
from litwatch.llm.openrouter import OpenRouterProvider
from litwatch.llm.types import DEFAULT_MAX_TOKENS
from litwatch.store import calls as calls_store
from tests.conftest import calls
from tests.fakes import (
    OpenAIBatches,
    ScriptedProvider,
    SdkClient,
    anthropic_message,
    door,
    openai_body,
    openai_response,
    openrouter_completion,
    status_error,
)
from tests.sessions import Session, in_read


class Answer(BaseModel):
    yes: bool
    why: str


REQUEST = Request(system="rubric", user="paper", output=Answer)
GOOD = json.dumps({"yes": True, "why": "it says so"})
HAIKU = RoleConfig(provider="anthropic", model="claude-haiku-5-5", effort="medium")
OPUS = RoleConfig(provider="anthropic", model="claude-opus-5-5", effort="medium")
MUSE = RoleConfig(provider="openrouter", model="meta/muse-spark-1.3-contributor", effort="high")
SOL = RoleConfig(provider="openai", model="gpt-6.2-sol", effort="medium")
# Haiku in a chat role, for the cases that price it, and GPT-6.2 Sol on OpenAI in another.
MODELS = Models(writer=HAIKU, brief=SOL)


def gateway(
    models: Models, anthropic=None, openrouter=None, journal=None, debug=False, openai=None
) -> Gateway:
    providers = {}
    if anthropic is not None:
        providers["anthropic"] = AnthropicProvider(client=anthropic)
    if openrouter is not None:
        providers["openrouter"] = OpenRouterProvider(client=openrouter)
    if openai is not None:
        providers["openai"] = OpenAIProvider(client=openai)
    return door(models, providers, journal, retry_delays=(0.0, 0.0), debug=debug)


def test_anthropic_request_carries_the_schema_effort_and_a_cached_system_prompt():
    sent = messages_request(HAIKU, REQUEST)
    assert sent["messages"] == [{"role": "user", "content": "paper"}]
    assert sent["system"] == [
        {"type": "text", "text": "rubric", "cache_control": {"type": "ephemeral"}}
    ]
    assert sent["output_config"]["effort"] == "medium"
    schema = sent["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False and set(schema["properties"]) == {"yes", "why"}


def test_openai_request_asks_for_strict_json_and_caches_only_the_system_prompt():
    sent = responses_request(SOL, REQUEST)
    developer, user = sent["input"]
    assert developer["content"] == [
        {"type": "input_text", "text": "rubric", "prompt_cache_breakpoint": {"mode": "explicit"}}
    ]
    assert user == {"role": "user", "content": "paper"}
    # Explicit caching only: the paper after the breakpoint is never written to the cache.
    assert sent["prompt_cache_options"] == {"mode": "explicit"}
    assert (sent["reasoning"], sent["store"]) == ({"effort": "medium"}, False)
    form = sent["text"]["format"]
    assert (form["type"], form["strict"]) == ("json_schema", True)
    assert form["schema"]["additionalProperties"] is False
    assert set(form["schema"]["properties"]) == {"yes", "why"}
    assert "max_output_tokens" not in sent  # uncapped unless the role or a ceiling caps it


async def test_the_same_request_runs_through_either_provider_by_configuration_alone():
    anthropic = SdkClient(anthropic_message(GOOD))
    openrouter = SdkClient(openrouter_completion(GOOD))
    for writer in (HAIKU, MUSE):
        gw = gateway(Models(writer=writer), anthropic, openrouter)
        answer = await gw.ask("writer", REQUEST)
        assert answer.value == Answer(yes=True, why="it says so")
        assert answer.model == writer.label
    (to_anthropic,), (to_openrouter,) = anthropic.sent, openrouter.sent
    assert to_anthropic["model"] == "claude-haiku-5-5"
    assert to_openrouter["model"] == "meta/muse-spark-1.3-contributor"
    extra = to_openrouter["extra_body"]
    assert extra["reasoning"] == {"effort": "high"}
    # The model's built-in provider list is exclusive, and endpoints must honour the schema.
    assert extra["provider"] == {"require_parameters": True, "order": ["meta"], "only": ["meta"]}
    assert to_openrouter["response_format"]["json_schema"]["strict"] is True


async def test_cost_is_computed_for_anthropic_and_taken_as_reported_from_openrouter():
    gw = gateway(MODELS, SdkClient(anthropic_message(GOOD)), SdkClient(openrouter_completion(GOOD)))
    haiku = (await gw.ask("writer", REQUEST)).usage
    assert (haiku.prompt_tokens, haiku.completion_tokens, haiku.cached_tokens) == (3400, 200, 3000)
    # 400 fresh and 3000 cached input tokens at $0.10 and $0.01, 200 output tokens at $0.50.
    assert haiku.cost == pytest.approx((400 * 0.10 + 3000 * 0.01 + 200 * 0.50) / 1e6)
    opus = (await gw.ask("judge", REQUEST)).usage
    assert opus.cost == pytest.approx((400 * 4.0 + 3000 * 0.2 + 200 * 20.0) / 1e6)
    muse = (await gw.ask("check", REQUEST)).usage
    assert (muse.cost, muse.provider, muse.reasoning_tokens) == (0.0021, "Meta", 300)


async def test_an_openai_reply_is_priced_from_its_usage_its_cache_and_a_long_prompt_included():
    client = SdkClient(
        openai_response(GOOD, read=3000, write=500),
        openai_response(GOOD, tokens_in=300_000, read=0),
    )
    gw = gateway(MODELS, openai=client)
    answer = await gw.ask("brief", REQUEST)
    assert (answer.value, answer.model) == (Answer(yes=True, why="it says so"), SOL.label)
    u = answer.usage
    assert (u.via, u.model, u.prompt_tokens, u.completion_tokens) == (
        "openai",
        SOL.model,
        4000,
        200,
    )
    assert (u.cached_tokens, u.cache_write_tokens, u.reasoning_tokens) == (3000, 500, 150)
    # 500 fresh at $2, 3000 cached at $0.10, 500 written at $2.50, 200 output at $10.
    assert u.cost == pytest.approx((500 * 2 + 3000 * 0.1 + 500 * 2.5 + 200 * 10) / 1e6)
    # Past 272K input tokens the whole request is dearer: input twice, output 1.5 times.
    long = (await gw.ask("brief", REQUEST)).usage
    assert long.cost == pytest.approx((300_000 * 4.0 + 200 * 15.0) / 1e6)


async def test_an_openai_reply_is_priced_as_the_model_that_served_it_and_kept_as_configured():
    astra = openai_response(GOOD, read=3000, model="gpt-6.2-astra-2026-11-01")
    usage = (await gateway(MODELS, openai=SdkClient(astra)).ask("brief", REQUEST)).usage
    assert usage.model == SOL.model
    # Astra's prices: 1000 fresh at $8, 3000 cached at $0.40, 200 output at $40.
    assert usage.cost == pytest.approx((1000 * 8 + 3000 * 0.4 + 200 * 40) / 1e6)


async def test_haiku_charges_a_long_prompt_five_times_and_an_unlisted_model_has_no_cost():
    long = SdkClient(anthropic_message(GOOD, fresh=1000, read=100_000, write=2000, output=100))
    usage = (await gateway(MODELS, long).ask("writer", REQUEST)).usage
    assert usage.cost == pytest.approx(
        5 * ((1000 + 100_000 * 0.1 + 2000 * 1.25) * 0.10 + 100 * 0.50) / 1e6
    )
    unlisted = Models(writer=RoleConfig(provider="anthropic", model="claude-next"))
    assert (await gateway(unlisted, long).ask("writer", REQUEST)).usage.cost is None


@pytest.mark.parametrize(
    ("reply", "kind", "detail"),
    [
        (anthropic_message(GOOD, stop_reason="max_tokens"), "truncated", None),
        (anthropic_message("", stop_reason="refusal", category="cyber"), "refused", "cyber"),
        (
            anthropic_message('{"yes": "maybe"}'),
            "invalid",
            "2 validation errors: yes: Input should be a valid boolean, unable to interpret input; "
            "why: Field required",
        ),
    ],
)
async def test_an_unusable_reply_is_an_error_that_says_which_kind(reply, kind, detail):
    with pytest.raises(CallError) as raised:
        await gateway(MODELS, SdkClient(reply)).ask("writer", REQUEST)
    assert (raised.value.kind, raised.value.detail) == (kind, detail)


@pytest.mark.parametrize(
    ("reply", "kind", "detail"),
    [
        (openai_response("", refusal="I can't help with that."), "refused", "unspecified"),
        (
            openai_response("", "incomplete", incomplete="content_filter"),
            "refused",
            "content_filter",
        ),
        (
            openai_response('{"yes": tr', "incomplete", incomplete="max_output_tokens"),
            "truncated",
            None,
        ),
        (
            openai_response(status="failed", error={"code": "bio_policy", "message": "no"}),
            "refused",
            "bio_policy",
        ),
    ],
)
async def test_an_openai_refusal_or_incomplete_reply_is_the_error_the_others_give(
    reply, kind, detail
):
    with pytest.raises(CallError) as raised:
        await gateway(MODELS, openai=SdkClient(reply)).ask("brief", REQUEST)
    assert (raised.value.kind, raised.value.detail) == (kind, detail)
    usage = raised.value.usage
    assert usage is not None and usage.cost is not None and usage.cost > 0  # billed, and kept


async def test_an_openai_request_declined_for_its_content_is_a_refusal_that_goes_down_the_list(
    conn: Session, journal
):
    error = {"code": "invalid_prompt", "type": "invalid_request_error", "message": "flagged"}
    declining = SdkClient(status_error(openai, 400, error))
    anthropic = SdkClient(anthropic_message(GOOD))
    models = Models(writer=SOL.model_copy(update={"fallbacks": (HAIKU,)}))
    gw = gateway(models, anthropic, openai=declining, journal=journal)
    assert (await gw.ask("writer", REQUEST)).value.yes and len(anthropic.sent) == 1
    refused, answered = await calls(conn)
    assert refused["error"] == "refused: invalid_prompt" and answered["error"] is None
    assert refused["usage"]["via"] == "openai" and refused["usage"]["cost"] == 0.0


async def test_an_openai_call_asks_for_the_default_tier_and_another_tiers_charge_is_unknown():
    client = SdkClient(openai_response(GOOD, tier="flex"))
    usage = (await gateway(MODELS, openai=client).ask("brief", REQUEST)).usage
    assert client.sent[0]["service_tier"] == "default"
    assert (usage.service_tier, usage.cost) == ("flex", None)


async def test_an_openai_attempt_billed_and_failed_is_settled_on_a_row_of_its_own(
    conn: Session, journal
):
    failed = openai_response(status="failed", error={"code": "server_error", "message": "x"})
    client = SdkClient(failed, openai_response(GOOD))
    assert (await gateway(MODELS, openai=client, journal=journal).ask("brief", REQUEST)).value.yes
    first, second = await calls(conn)
    # Each billed: 1000 fresh at $2, 3000 cached at $0.10, 200 output at $10.
    assert first["error"].startswith("provider: response failed")
    assert [first["usage"]["cost"], second["usage"]["cost"]] == [pytest.approx(0.0043)] * 2
    assert (second["error"], second["output"] is not None) == (None, True)


async def test_an_attempt_whose_reply_was_lost_keeps_a_row_with_its_charge_unknown(
    conn: Session, journal
):
    lost = openai.APIConnectionError(request=httpx2.Request("POST", "https://x.org"))
    client = SdkClient(lost, openai_response(GOOD))
    assert (await gateway(MODELS, openai=client, journal=journal).ask("brief", REQUEST)).value.yes
    first, second = await calls(conn)  # one row per send
    assert (first["error"], first["usage"]["cost"]) == ("provider: APIConnectionError", None)
    assert (first["usage"]["model"], first["usage"]["effort"]) == ("gpt-6.2-sol", "medium")
    assert (second["error"], second["usage"]["cost"]) == (None, pytest.approx(0.0043))


@pytest.mark.parametrize(("sdk", "role"), [(openai, SOL), (anthropic, HAIKU)])
@pytest.mark.parametrize(
    ("content", "failure"),
    [
        (b'{"private":', "JSONDecodeError"),
        (b"\xff", "UnicodeDecodeError"),
        (b'{"private":true}', "APIResponseValidationError (HTTP 200)"),
    ],
)
async def test_an_unreadable_success_keeps_the_charge_unknown_and_the_reservation(
    conn: Session, journal, sdk, role, content, failure
):
    def unreadable(request):
        return httpx2.Response(200, content=content, headers={"content-type": "application/json"})

    client = openai.AsyncOpenAI if sdk is openai else anthropic.AsyncAnthropic
    room = ceilings.Ceiling(1.0, {})
    async with client(
        api_key="k",
        max_retries=0,
        _strict_response_validation=True,
        http_client=sdk.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(unreadable)),
    ) as api:
        gw = gateway(Models(brief=role), journal=journal, **{role.provider: api})
        with spending(ceiling=room), pytest.raises(CallError) as raised:
            await gw.ask("brief", REQUEST)
    cause = raised.value.__cause__
    assert isinstance(cause, ProviderError) and cause.unanswered
    assert cause.__cause__ is None and cause.__context__ is None
    (row,) = await calls(conn)
    assert row["error"] == f"provider: {failure}"
    assert row["usage"]["cost"] is None and row["responded_at"] is None
    assert room.in_flight == 0 and room.spent == row["reserved"] > 0


@pytest.mark.parametrize(
    ("role", "body", "cost"),
    [
        (
            SOL,
            openai_body() | {"usage": {"input_tokens": "private-account", "output_tokens": 1}},
            None,
        ),
        (HAIKU, {"usage": {"input_tokens": "private-account", "output_tokens": 1}}, None),
        (MUSE, {"usage": {"cost": "private-account"}}, None),
        (SOL, openai_body() | {"output": ["private-account"]}, 0.0043),
        (
            HAIKU,
            {
                "id": "msg_1",
                "usage": {"input_tokens": 400, "output_tokens": 200},
                "content": [{"type": "text", "text": ["private-account"]}],
            },
            0.00014,
        ),
        (
            MUSE,
            {"usage": {"cost": 0.0021}, "choices": [{"message": {"content": ["private-account"]}}]},
            0.0021,
        ),
    ],
)
async def test_a_permissively_parsed_reply_keeps_only_the_known_charge(
    conn: Session, journal, role, body, cost, recwarn
):
    sdk = anthropic if role == HAIKU else openai
    client = anthropic.AsyncAnthropic if role == HAIKU else openai.AsyncOpenAI
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=body))
    async with client(
        api_key="k", max_retries=0, http_client=sdk.DefaultAsyncHttpxClient(transport=transport)
    ) as api:
        gw = gateway(Models(brief=role), journal=journal, debug=True, **{role.provider: api})
        with pytest.raises(CallError, match="provider: unreadable reply") as caught:
            await gw.ask("brief", REQUEST)
    cause = caught.value.__cause__
    assert isinstance(cause, ProviderError) and cause.unanswered
    assert cause.__cause__ is None and cause.__context__ is None
    (row,) = await calls(conn)
    assert row["error"] == "provider: unreadable reply"
    assert (row["responded_at"] is None) == (cost is None)
    assert row["usage"]["cost"] == (pytest.approx(cost) if cost is not None else None)
    assert row["reply"] is None and "private-account" not in repr(row)
    assert all("private-account" not in str(w.message) for w in recwarn)


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_a_5xx_may_have_been_billed_so_its_reservation_is_kept_and_its_row_stays_its_own(
    conn: Session, journal, provider
):
    sdk, role = (openai, SOL) if provider == "openai" else (anthropic, HAIKU)
    reply = openai_response(GOOD) if provider == "openai" else anthropic_message(GOOD)
    client = SdkClient(status_error(sdk, 500), reply)
    gw = door(
        Models(brief=role),
        {"openai": OpenAIProvider(client=client), "anthropic": AnthropicProvider(client=client)},
        journal,
        retry_delays=(0.0,),
    )
    tokens_in = ceilings.input_tokens(REQUEST)
    bound = ceilings.listed_bound(role, tokens_in)
    assert bound is not None
    most = ceilings.Ceiling.most(bound, tokens_in, DEFAULT_MAX_TOKENS)
    room = ceilings.Ceiling(1.5 * most, {})  # room for one send whose charge is unknown
    with spending(ceiling=room), pytest.raises(CallError) as raised:
        await gw.ask("brief", REQUEST)
    assert raised.value.kind == "ceiling"  # the retry did not fit beside the kept reservation
    (row,) = await calls(conn)  # the retry, never admitted, has no row, nor overwrites this one
    assert (
        row["error"] == "provider: InternalServerError (HTTP 500)" and row["usage"]["cost"] is None
    )


async def test_an_openrouter_5xx_is_tried_again_and_its_charge_is_unknown(conn: Session, journal):
    client = SdkClient(status_error(openai, 503), openrouter_completion(GOOD))
    gw = gateway(Models(check=MUSE), openrouter=client, journal=journal)
    assert (await gw.ask("check", REQUEST)).value.yes and len(client.sent) == 2
    first, second = await calls(conn)  # it may have run, billed or not
    assert first["error"] == "provider: InternalServerError (HTTP 503)"
    assert first["usage"]["cost"] is None
    assert (second["error"], second["usage"]["cost"]) == (None, 0.0021)


async def test_failures_are_accounted_for_and_not_replies(conn: Session, journal):
    failed = openai_response(status="failed", error={"code": "server_error", "message": "x"})
    rate = status_error(openai, 429, {"code": "rate_limit_exceeded", "message": "slow"})
    client = SdkClient(failed, rate, failed)
    with pytest.raises(CallError):
        await gateway(MODELS, openai=client, journal=journal).ask("brief", REQUEST)
    rows = await calls(conn)
    # Billed, billed nothing (a 429 is known to be free), billed: each accounted for.
    assert [r["usage"]["cost"] for r in rows] == [pytest.approx(0.0043), 0.0, pytest.approx(0.0043)]
    assert all(r["responded_at"] is not None for r in rows)
    observed = await conn.execute(
        "SELECT replied_at FROM provider_observations WHERE provider = 'openai'"
    )
    assert (await observed.fetchone() or {}).get("replied_at") is None
    run = {
        "id": journal.run_id,
        "started_at": datetime(2000, 1, 1, tzinfo=UTC),
        "finished_at": datetime(2100, 1, 1, tzinfo=UTC),
    }
    outcomes = await in_read(conn, calls_store.outcomes, run)
    assert outcomes["openai"] == {"failed": 3, "replied": 0}


async def test_an_openai_403_for_the_content_is_a_refusal_not_the_accounts():
    error = {
        "code": "misalignment_policy_violation",
        "type": "invalid_request_error",
        "message": "flagged",
    }
    with pytest.raises(CallError) as raised:
        await gateway(MODELS, openai=SdkClient(status_error(openai, 403, error))).ask(
            "brief", REQUEST
        )
    assert (raised.value.kind, raised.value.detail) == ("refused", "misalignment_policy_violation")


async def test_a_requests_estimate_leaves_out_the_requests_rejected_unbilled(
    conn: Session, journal
):
    declined = status_error(openai, 400, {"code": "invalid_prompt", "message": "flagged"})
    client = SdkClient(declined, openai_response(GOOD))
    gw = gateway(MODELS, openai=client, journal=journal)
    with pytest.raises(CallError, match="refused"):
        await gw.ask("brief", REQUEST)
    await gw.ask("brief", Request(system="rubric", user="another", output=Answer))
    mean = await in_read(conn, calls_store.mean_cost, "brief", "openai", SOL.model, SOL.effort)
    assert mean == pytest.approx(0.0043)  # the billed call's, not halved by the free refusal


async def test_an_openai_429_for_the_rate_is_tried_again_and_for_the_accounts_limit_is_not():
    rate = status_error(openai, 429, {"code": "rate_limit_exceeded", "type": "requests"})
    client = SdkClient(rate, openai_response(GOOD))
    assert (await gateway(MODELS, openai=client).ask("brief", REQUEST)).value.yes
    assert len(client.sent) == 2
    for code in ("credit_balance_exhausted", "project_spend_limit_exceeded"):
        limit = status_error(openai, 429, {"code": code, "type": "insufficient_quota"})
        client = SdkClient(limit, openai_response(GOOD))
        with pytest.raises(CallError) as caught:
            await gateway(MODELS, openai=client).ask("brief", REQUEST)
        assert caught.value.kind == "account" and len(client.sent) == 1


async def test_openrouter_refusals_and_filtered_replies_are_refusals():
    for reply in (
        openrouter_completion("", refusal="I cannot"),
        openrouter_completion("", finish_reason="content_filter"),
    ):
        with pytest.raises(CallError, match="refused"):
            await gateway(MODELS, openrouter=SdkClient(reply)).ask("check", REQUEST)


async def test_a_briefly_absent_provider_is_tried_again_and_a_timeout_is_not():
    flaky = ScriptedProvider("anthropic", lambda role, request: GOOD)
    failures = [ProviderError("RateLimitError", transient=True)] * 2

    def respond(role, request):
        if failures:
            raise failures.pop()
        return GOOD

    flaky.respond = respond
    gw = door(MODELS, {"anthropic": flaky}, retry_delays=(0.0, 0.0))
    assert (await gw.ask("writer", REQUEST)).value.yes
    assert len(flaky.calls) == 3

    def slow(role, request):
        raise ProviderError("APITimeoutError", timeout=True)

    timing_out = ScriptedProvider("anthropic", slow)
    with pytest.raises(CallError, match="timeout"):
        await door(MODELS, {"anthropic": timing_out}).ask("writer", REQUEST)
    assert len(timing_out.calls) == 1

    def broken(role, request):
        raise ProviderError("BadRequestError (HTTP 400)")

    with pytest.raises(CallError, match="provider: BadRequestError"):
        await door(MODELS, {"anthropic": ScriptedProvider("anthropic", broken)}).ask(
            "writer", REQUEST
        )


def _timeout(sdk, phase: str) -> Exception:
    """The SDK's timeout error as it raises one: from its own HTTP client's, whichever library
    the installed SDK is built on."""
    http = sys.modules[type(sdk.DefaultAsyncHttpxClient()).__mro__[1].__module__.split(".")[0]]
    request = http.Request("POST", "https://api.example.org")
    exc = sdk.APITimeoutError(request=request)
    exc.__cause__ = getattr(http, phase)("timed out", request=request)
    return exc


@pytest.mark.parametrize(
    ("sdk", "provider", "reply", "role"),
    [
        (anthropic, "anthropic", anthropic_message(GOOD), "writer"),
        (openai, "openrouter", openrouter_completion(GOOD), "check"),
        (openai, "openai", openai_response(GOOD), "brief"),
    ],
)
async def test_a_connection_that_never_opened_is_tried_again_and_a_read_timeout_is_not(
    sdk, provider, reply, role
):
    client = SdkClient(_timeout(sdk, "ConnectTimeout"), reply)
    assert (await gateway(MODELS, **{provider: client}).ask(role, REQUEST)).value.yes
    assert len(client.sent) == 2
    client = SdkClient(_timeout(sdk, "ReadTimeout"), reply)
    with pytest.raises(CallError, match="timeout: APITimeoutError"):
        await gateway(MODELS, **{provider: client}).ask(role, REQUEST)
    assert len(client.sent) == 1


@pytest.mark.parametrize("code", [401, 402, 403])
@pytest.mark.parametrize(
    ("sdk", "provider", "role"),
    [
        (anthropic, "anthropic", "writer"),
        (openai, "openrouter", "check"),
        (openai, "openai", "brief"),
    ],
)
async def test_an_account_error_is_never_retried_and_journalled_as_its_kind(
    conn: Session, journal, sdk, provider, role, code
):
    client = SdkClient(status_error(sdk, code), anthropic_message(GOOD))
    gw = gateway(MODELS, **{provider: client}, journal=journal)
    with pytest.raises(CallError) as caught:
        await gw.ask(role, REQUEST, paper_id=None)
    assert caught.value.kind == "account" and not caught.value.unusable
    assert len(client.sent) == 1
    (row,) = await calls(conn)
    assert row["error"].startswith("account: ")
    assert row["usage"]["via"] == provider  # whose account, though no reply came


def _forbidden(metadata: dict | None) -> dict:
    return {"code": 403, "message": "Forbidden"} | ({"metadata": metadata} if metadata else {})


# OpenRouter's 403s about the request's content (its API reference, errors), each with what
# marks it.
DECLINED = {
    "moderation": {"reasons": ["violence"], "flagged_input": "...", "provider_name": "OpenAI"},
    "guardrail": {"error_type": "permission_denied", "patterns": ["ignore all previous"]},
    "content_policy_violation": {"error_type": "content_policy_violation", "provider_code": "S"},
    "refusal": {"error_type": "refusal", "provider_name": "Anthropic"},
}


@pytest.mark.parametrize("category", list(DECLINED))
async def test_an_openrouter_403_about_the_request_is_a_refusal_that_goes_down_the_list(
    conn: Session, journal, category
):
    openrouter = SdkClient(status_error(openai, 403, _forbidden(DECLINED[category])))
    anthropic = SdkClient(anthropic_message(GOOD))
    models = Models(writer=MUSE.model_copy(update={"fallbacks": (HAIKU,)}))
    answer = await gateway(models, anthropic, openrouter, journal=journal).ask("writer", REQUEST)
    assert answer.value.yes and (len(openrouter.sent), len(anthropic.sent)) == (1, 1)
    refused, answered = await calls(conn)
    assert refused["error"] == f"refused: {category}" and answered["error"] is None
    assert refused["usage"]["via"] == "openrouter" and refused["usage"]["cost"] == 0.0


@pytest.mark.parametrize(
    "metadata",
    [
        {"limit_source": "openrouter_key_limit", "scope": "key_limit", "limit_usd": 30},
        {"error_type": "permission_denied"},  # no guardrail matched: the key's permission
        None,  # nothing to tell it by
    ],
    ids=["budget", "permission", "unknown"],
)
async def test_any_other_openrouter_403_is_the_account_and_stops_the_list(
    conn: Session, journal, metadata
):
    openrouter = SdkClient(status_error(openai, 403, _forbidden(metadata)))
    anthropic = SdkClient(anthropic_message(GOOD))
    models = Models(writer=MUSE.model_copy(update={"fallbacks": (HAIKU,)}))
    with pytest.raises(CallError) as caught:
        await gateway(models, anthropic, openrouter, journal=journal).ask("writer", REQUEST)
    assert caught.value.kind == "account" and anthropic.sent == []
    (row,) = await calls(conn)
    assert row["error"].startswith("account: ")


@pytest.mark.parametrize(
    ("sdk", "provider", "role"),
    [
        (anthropic, AnthropicProvider, HAIKU),
        (openai, OpenAIProvider, SOL),
        (openai, OpenRouterProvider, MUSE),
    ],
)
@pytest.mark.parametrize("status", [403, 404, 429, 500])
async def test_sdk_errors_leave_only_the_classification_and_no_exception_chain(
    sdk, provider, role, status
):
    error = status_error(sdk, status, {"user_id": "private-account"})
    error.args = ("private-account",)
    error.__cause__ = RuntimeError("https://example.org/?signature=private-signature")
    with pytest.raises(ProviderError) as caught:
        await provider(client=SdkClient(error)).complete(role, REQUEST)
    failure = caught.value
    assert type(error).__name__ in str(failure) and "private" not in str(failure)
    assert f"HTTP {status}" in str(failure)
    assert failure.__cause__ is None and failure.__context__ is None
    assert (failure.account, failure.transient, failure.unanswered) == (
        status == 403,
        status in (429, 500) or (status == 404 and provider is OpenRouterProvider),
        status == 500,
    )


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("prompt is too long: private-input", "prompt is too long"),
        ("Invalid schema for response_format: private-schema", "invalid schema"),
    ],
)
async def test_bad_requests_keep_a_safe_explanation(message, reason):
    error = status_error(anthropic, 400, {"message": message, "user_id": "private-account"})
    with pytest.raises(ProviderError) as caught:
        await AnthropicProvider(client=SdkClient(error)).complete(HAIKU, REQUEST)
    detail = str(caught.value)
    assert "400" in detail and reason in detail and "private" not in detail


async def test_anthropic_batch_read_errors_discard_the_sdk_exception_but_404_is_still_gone():
    retrieve = AsyncMock(side_effect=[status_error(anthropic, n) for n in (404, 500, 401)])
    batches = SimpleNamespace(retrieve=retrieve)
    provider = AnthropicProvider(client=SimpleNamespace(messages=SimpleNamespace(batches=batches)))
    assert await provider.status("batch_1") == "gone"
    for account in (False, True):
        with pytest.raises(ProviderError) as caught:
            await provider.status("batch_1")
        assert caught.value.account is account
        assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("status", [None, 503])
async def test_anthropic_stream_failure_cannot_report_the_results_url(status):
    async def lines():
        yield SimpleNamespace(custom_id="first", result=SimpleNamespace(type="expired"))
        url = "https://example.org/results?sig=canary"
        if status:
            httpx2.Response(status, request=httpx2.Request("GET", url)).raise_for_status()
        raise httpx2.ReadError(url)

    batches = SimpleNamespace(results=AsyncMock(return_value=lines()))
    provider = AnthropicProvider(client=SimpleNamespace(messages=SimpleNamespace(batches=batches)))
    with pytest.raises(RuntimeError, match="HTTP 503" if status else "ReadError") as caught:
        await provider.results("batch_1")
    assert "canary" not in str(caught.value) and caught.value.__context__ is None


async def test_openrouter_declines_keep_the_category_without_the_403_body():
    metadata = {"reasons": ["private-reason"], "flagged_input": "private-input"}
    body = _forbidden(metadata) | {"user_id": "private-account", "message": "private-message"}
    provider = OpenRouterProvider(client=SdkClient(status_error(openai, 403, body)))
    reply = await provider.complete(MUSE, REQUEST)
    assert (reply.stop, reply.refusal, reply.usage.cost) == (Stop.REFUSED, "moderation", 0.0)
    assert "private" not in repr(reply) and "user_id" not in repr(reply)
    assert reply.raw and "403" in reply.raw


@pytest.mark.parametrize(
    ("identifier", "provider_name", "tier"),
    [
        ("https://example.org/?sig=canary", "user_id=canary", "Bearer canary"),
        ("user_canary", "org-canary", "proj_canary"),
        ("gen-user_canary", "Account canary", "canary"),
        ("gen-acct-canary", "customer canary", "canary"),
        ("private-canary", "canary@example.org", "canary"),
    ],
)
async def test_a_billed_failure_keeps_the_charge_without_private_usage_labels(
    identifier, provider_name, tier
):
    completion = openrouter_completion()
    completion.choices = []
    completion.provider = provider_name
    completion.id = identifier
    completion.service_tier = tier
    provider = OpenRouterProvider(client=SdkClient(completion))
    with pytest.raises(ProviderError) as caught:
        await provider.complete(MUSE, REQUEST)
    usage = caught.value.usage
    assert usage is not None and usage.cost == 0.0021 and caught.value.transient
    assert "canary" not in usage.model_dump_json()


@pytest.mark.parametrize(
    "name", ["Sail Research", "Google AI Studio", "OpenAI/Flex", "Z.AI", "DeepInfra (FP8)"]
)
async def test_openrouter_keeps_serving_names_and_generation_ids(name):
    completion = openrouter_completion()
    completion.provider = name
    completion.id = "gen-1790000000-AbC123"
    completion.service_tier = "flex"
    provider = OpenRouterProvider(client=SdkClient(completion))
    usage = (await provider.complete(MUSE, REQUEST)).usage
    assert (usage.provider, usage.generation_id, usage.service_tier) == (
        name,
        completion.id,
        "flex",
    )


async def test_openai_batch_usage_and_price_warnings_do_not_repeat_an_account_as_a_model(caplog):
    client = OpenAIBatches(lambda body: openai_body(model="gpt-6.2-sol-org-canary"))
    provider = OpenAIProvider(client=client)
    batch = await provider.submit([("key", SOL, REQUEST)], AsyncMock())
    client.end(batch)
    reply = (await provider.results(batch))["key"]
    assert isinstance(reply, Reply) and reply.usage.cost is None
    assert "canary" not in repr(reply.usage) + caplog.text


async def test_openai_billed_errors_and_declines_keep_the_code_without_the_message():
    failure = {"code": "server_error", "message": "private-message"}
    refusal = {"code": "invalid_prompt", "message": "private-message"}
    client = SdkClient(
        openai_response(status="failed", error=failure),
        openai_response(status="failed", error=refusal),
        status_error(openai, 400, refusal),
    )
    provider = OpenAIProvider(client=client)
    with pytest.raises(ProviderError, match="server_error") as caught:
        await provider.complete(SOL, REQUEST)
    assert caught.value.transient and "private" not in str(caught.value)
    assert caught.value.usage is not None and caught.value.usage.cost == pytest.approx(0.0043)
    for cost in (0.0043, 0.0):
        reply = await provider.complete(SOL, REQUEST)
        assert reply.refusal == "invalid_prompt" and reply.usage.cost == pytest.approx(cost)
        assert "private" not in repr(reply)


async def test_openai_batch_errors_never_echo_error_fields_or_log_the_error_body(caplog, recwarn):
    client = OpenAIBatches(lambda body: (401, {"code": "private-code"}))
    provider = OpenAIProvider(client=client)
    batch = await provider.submit([("key", SOL, REQUEST)], AsyncMock())
    client.end(batch)
    error = (await provider.results(batch))["key"]
    assert isinstance(error, ProviderError) and error.account
    assert "private" not in str(error)
    failed = await provider.submit([("key", SOL, REQUEST)], AsyncMock())
    client.end(failed, failed=True)
    client.made[failed].errors = Errors(
        data=[BatchError.model_construct(code="invalid_json_line", message={"user_id": "private"})]
    )
    assert await provider.results(failed) == {}
    assert all("private" not in str(w.message) for w in recwarn)
    assert "invalid JSON line" in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize(
    ("provider", "role", "message"),
    [
        (
            AnthropicProvider,
            HAIKU,
            anthropic_message(
                "Authorization: Bearer canary", "refusal", category="canary-category"
            ),
        ),
        (OpenAIProvider, SOL, openai_response(refusal="Authorization: Bearer canary")),
        (
            OpenRouterProvider,
            MUSE,
            openrouter_completion("user_id=canary", refusal="Bearer canary"),
        ),
    ],
)
async def test_refusal_content_is_safe_in_both_text_and_raw(provider, role, message):
    reply = await provider(client=SdkClient(message)).complete(role, REQUEST)
    assert reply.stop == Stop.REFUSED and reply.refusal == "unspecified"
    assert "canary" not in repr(reply)


async def test_a_role_without_credentials_fails_as_a_call_error():
    with pytest.raises(CallError, match="no credentials for openrouter"):
        await gateway(MODELS, SdkClient(anthropic_message(GOOD))).ask("check", REQUEST)


async def test_calls_are_journalled_and_an_identical_call_is_reused_for_free(
    conn: Session, journal
):
    client = SdkClient(anthropic_message(GOOD))
    gw = gateway(MODELS, client, journal=journal)
    first = await gw.ask("writer", REQUEST, paper_id="2609.1")
    again = await gw.ask("writer", REQUEST, paper_id="2609.1")
    assert len(client.sent) == 1
    assert again.value == first.value and again.usage.reused and again.usage.cost == 0.0
    assert again.usage.original_cost == first.usage.cost
    (row,) = await calls(conn)
    assert (row["operation"], row["paper_id"], row["error"]) == ("writer", "2609.1", None)
    assert row["output"] == {"yes": True, "why": "it says so"}
    assert row["usage"]["cost"] == pytest.approx(first.usage.cost)  # the reuse costs nothing


async def test_reuse_is_keyed_by_who_answers_so_judge_and_check_never_share_a_reply(
    conn: Session, journal
):
    said = []

    def respond(role, request):
        said.append(role.label)
        return GOOD

    providers = {n: ScriptedProvider(n, respond) for n in ("anthropic", "openrouter")}
    gw = door(Models(), providers, journal)
    await gw.ask("judge", REQUEST)
    await gw.ask("check", REQUEST)
    # The writer is configured exactly like the judge, so it may share its reply.
    assert (await gw.ask("writer", REQUEST)).usage.reused
    # A replay after a model, effort or routing change calls the new model.
    for changed in (
        OPUS.model_copy(update={"effort": "high"}),
        RoleConfig(provider="anthropic", model="claude-sonnet-5-5", effort="medium"),
    ):
        await door(Models(judge=changed), providers, journal).ask("judge", REQUEST)
    rerouted = MUSE.model_copy(update={"routing": ("other",)})
    await door(Models(check=rerouted), providers, journal).ask("check", REQUEST)
    assert len(said) == 5 and len(set(said)) == 4


async def test_a_rejected_reply_keeps_its_charge_and_is_not_reused(conn: Session, journal):
    client = SdkClient(anthropic_message("", stop_reason="refusal", category="bio"))
    gw = gateway(MODELS, client, journal=journal)
    for _ in range(2):
        with pytest.raises(CallError):
            await gw.ask("writer", REQUEST)
    rows = await calls(conn)
    assert [r["error"] for r in rows] == ["refused: bio", "refused: bio"]
    assert all(r["output"] is None and r["usage"]["cost"] > 0 for r in rows)

    def down(role, request):
        raise ProviderError("APIConnectionError", transient=True, unanswered=True)

    offline = door(MODELS, {"anthropic": ScriptedProvider("anthropic", down)}, journal)
    offline.retry_delays = ()
    with pytest.raises(CallError):
        await offline.ask("writer", REQUEST)
    # No cost is invented for a call that never got an answer.
    last = (await calls(conn))[-1]
    assert last["error"] == "provider: APIConnectionError" and last["usage"]["cost"] is None


SONNET = RoleConfig(provider="anthropic", model="claude-sonnet-5-5", effort="medium")
FLASH = RoleConfig(provider="openrouter", model="deepseek/deepseek-v4.1-flash-1017", effort="high")
GEMINI = RoleConfig(provider="openrouter", model="google/gemini-3.8-flash", effort="high")
# Opus, then Sonnet from the same lab (D1), then another lab's model.
LISTED = Models(brief=OPUS.model_copy(update={"fallbacks": (SONNET, MUSE)}))


def listed(script: Mapping[str, object], said: list[str]) -> dict[str, ScriptedProvider]:
    """Providers answering each model as `script` says (a reply's text, a `Reply`, or an
    exception), the answer `GOOD` when it says nothing; `said` gets each model asked."""

    def respond(role, request):
        said.append(role.model)
        answer = script.get(role.model, GOOD)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return {n: ScriptedProvider(n, respond) for n in ("anthropic", "openrouter")}


def refusal(model: str, category: str = "bio") -> Reply:
    return Reply("", Stop.REFUSED, Usage(model=model, cost=0.001), refusal=category)


async def test_a_refusal_goes_down_the_list_in_order_each_journalled_under_the_role(
    conn: Session, journal
):
    said: list[str] = []
    script = {OPUS.model: refusal(OPUS.model), SONNET.model: refusal(SONNET.model, "cyber")}
    gw = door(LISTED, listed(script, said), journal, retry_delays=())
    answer = await gw.ask("brief", REQUEST, paper_id="p")
    assert answer.value.yes and answer.model == MUSE.label
    assert said == [OPUS.model, SONNET.model, MUSE.model]  # in order, in the same run
    rows = await calls(conn)
    assert [(r["operation"], r["usage"]["model"], r["error"]) for r in rows] == [
        ("brief", OPUS.model, "refused: bio"),
        ("brief", SONNET.model, "refused: cyber"),
        ("brief", MUSE.model, None),
    ]
    # Asked again, the answer is reused, and the role starts from the model that gave it.
    again = await gw.ask("brief", REQUEST, paper_id="p")
    assert again.value.yes and again.usage.cost == 0 and again.model == MUSE.label
    assert len(said) == 3
    # Another question starts from the top.
    await gw.ask("brief", Request(system="s", user="other", output=Answer))
    assert said[3] == OPUS.model


async def test_every_model_refusing_stops_at_once_with_the_last_refusal(conn: Session, journal):
    said: list[str] = []
    script = {m.model: refusal(m.model) for m in LISTED.brief.models}
    gw = door(LISTED, listed(script, said), journal, retry_delays=())
    with pytest.raises(CallError) as raised:
        await gw.ask("brief", REQUEST, paper_id="p")
    assert (raised.value.kind, raised.value.model) == ("refused", MUSE.label)
    assert said == [OPUS.model, SONNET.model, MUSE.model]  # each once
    assert [r["error"] for r in await calls(conn)] == ["refused: bio"] * 3


async def test_a_run_started_down_the_list_goes_on_from_the_top_on_refusals():
    """So a stop for every model refusing means every model of the list: the models above
    `start` answered unusably before, not refused."""
    said: list[str] = []
    script = {SONNET.model: refusal(SONNET.model), MUSE.model: refusal(MUSE.model)}
    gw = door(LISTED, listed(script, said), retry_delays=())
    answer = await gw.ask("brief", REQUEST, start=1)
    assert answer.model == OPUS.label
    assert said == [SONNET.model, MUSE.model, OPUS.model]
    said.clear()
    script[OPUS.model] = refusal(OPUS.model)
    with pytest.raises(CallError, match="refused"):
        await gw.ask("brief", Request(system="s", user="all refuse", output=Answer), start=2)
    assert said == [MUSE.model, OPUS.model, SONNET.model]  # each once


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ("not json", "invalid"),
        (Reply('{"yes": tr', Stop.TRUNCATED, Usage(model="m")), "truncated"),
        (ProviderError("APITimeoutError", timeout=True), "timeout"),
        (ProviderError("InternalServerError", transient=True), "provider"),
    ],
)
async def test_an_unusable_answer_or_none_never_moves_down_in_the_run(answer, kind):
    said: list[str] = []
    gw = door(LISTED, listed({OPUS.model: answer}, said), retry_delays=(0.0,))
    with pytest.raises(CallError) as raised:
        await gw.ask("brief", REQUEST)
    assert (raised.value.kind, raised.value.model) == (kind, OPUS.label)
    assert set(said) == {OPUS.model}  # a provider error is retried, on the same model


async def test_start_asks_further_down_the_list_and_past_its_end_the_last():
    said: list[str] = []
    gw = door(LISTED, listed({}, said), retry_delays=())
    for start, model in ((1, SONNET), (2, MUSE), (7, MUSE)):
        user = f"start {start}"
        answer = await gw.ask("brief", Request(system="s", user=user, output=Answer), start=start)
        assert answer.model == model.label and said[-1] == model.model
    # A list of one: a refusal is the refusal of every model.
    with pytest.raises(CallError, match="refused"):
        await door(LISTED, listed({"claude-haiku-5-5": refusal("h")}, said), retry_delays=()).ask(
            "field_grade", REQUEST, start=2
        )


async def test_a_fallback_without_credentials_is_a_call_with_no_answer():
    said: list[str] = []
    models = Models(brief=OPUS.model_copy(update={"fallbacks": (MUSE, SONNET)}))
    for script, outcome in (({}, None), ({OPUS.model: refusal(OPUS.model)}, "no credentials")):
        anthropic_only = {"anthropic": listed(script, said)["anthropic"]}
        gw = door(models, anthropic_only, retry_delays=())
        if outcome is None:  # what the role's own model answers needs nothing else
            assert (await gw.ask("brief", REQUEST)).value.yes
            continue
        with pytest.raises(CallError, match="no credentials for openrouter"):
            await gw.ask("brief", Request(system="s", user="refused", output=Answer))
    assert said == [OPUS.model, OPUS.model]


async def test_googles_filter_is_a_refusal_and_a_reply_without_choices_a_provider_error():
    """Gemini's filter takes two shapes (evals/2026-10-19-fallback-ladders.md, "For P2"):
    `content_filter`, a refusal, goes down the list; a completion with no choices is the
    provider failing, which never does."""
    models = Models(check=GEMINI.model_copy(update={"fallbacks": (FLASH,)}))
    filtered = SdkClient(
        openrouter_completion("", finish_reason="content_filter"), openrouter_completion(GOOD)
    )
    answer = await gateway(models, openrouter=filtered).ask("check", REQUEST)
    assert answer.model == FLASH.label
    assert [r["model"] for r in filtered.sent] == [GEMINI.model, FLASH.model]
    empty = openrouter_completion(GOOD)
    empty.choices = []
    no_choices = SdkClient(empty)
    with pytest.raises(CallError) as raised:
        await gateway(models, openrouter=no_choices).ask("check", REQUEST)
    assert raised.value.kind == "provider"
    assert {r["model"] for r in no_choices.sent} == {GEMINI.model}


def test_fallbacks_may_share_their_roles_lab_but_judge_and_check_share_none():
    assert Models(judge=OPUS.model_copy(update={"fallbacks": (SONNET,)}))  # D1
    for judge, check in (
        (
            OPUS.model_copy(update={"fallbacks": (MUSE.model_copy(update={"model": "meta/x"}),)}),
            MUSE,
        ),
        (OPUS, MUSE.model_copy(update={"fallbacks": (SONNET,)})),
        # OpenAI's model is OpenAI's lab whether reached directly or through OpenRouter.
        (
            SOL,
            MUSE.model_copy(update={"fallbacks": (MUSE.model_copy(update={"model": "openai/x"}),)}),
        ),
    ):
        with pytest.raises(ValueError, match="share no lab"):
            Models(judge=judge, check=check)
    assert {m.lab for m in Models().judge.models}.isdisjoint(m.lab for m in Models().check.models)


def test_a_fallback_is_a_plain_chat_model_and_decision_roles_have_none():
    chained = SONNET.model_copy(update={"fallbacks": (MUSE,)})
    with pytest.raises(ValueError, match="without fallbacks of its own"):
        Models(brief=OPUS.model_copy(update={"fallbacks": (chained,)}))
    with pytest.raises(ValueError, match="without fallbacks of its own"):
        Models(
            brief=OPUS.model_copy(
                update={"fallbacks": (MUSE.model_copy(update={"decisions": True}),)}
            )
        )
    with pytest.raises(ValueError, match="listed twice"):
        Models(brief=OPUS.model_copy(update={"fallbacks": (SONNET, SONNET)}))
    decider = Models().classify
    with pytest.raises(ValueError, match="decision role has no fallbacks"):
        Models(classify=decider.model_copy(update={"fallbacks": (MUSE,)}))
    with pytest.raises(ValueError, match="decision role has no fallbacks"):
        Models(area_check=MUSE.model_copy(update={"fallbacks": (FLASH,)}))


def test_the_default_lists_are_the_replays():
    labels = {name: [m.label for m in Models().role(name).models] for name in ROLES}
    assert labels["field_grade"] == ["anthropic:claude-haiku-5-5"]  # no fallback (P1, R1)
    assert labels["brief"] == [
        "anthropic:claude-sonnet-5-5@high",
        "openrouter:openai/gpt-6.1-sol@high",
    ]
    assert len(labels["judge"]) == 4 and len(labels["check"]) == len(labels["analyse"]) == 3
    assert labels["writer"][-1] == "openrouter:moonshotai/kimi-k3@medium"
    assert labels["classify"] == labels["area_check"] == ["openrouter:typesafe/jev-1.13"]


async def test_a_nul_in_a_reply_is_dropped_so_the_journal_can_store_it(conn: Session, journal):
    client = SdkClient(anthropic_message(json.dumps({"yes": True, "why": "it\x00 says so"})))
    answer = await gateway(MODELS, client, journal=journal).ask("writer", REQUEST)
    assert answer.value.why == "it says so"
    assert (await calls(conn))[0]["output"]["why"] == "it says so"

    refused = SdkClient(anthropic_message("", stop_reason="refusal", category="bio\x00"))
    with pytest.raises(CallError):
        await gateway(MODELS, refused, journal=journal).ask("judge", REQUEST)
    assert (await calls(conn))[-1]["error"] == "refused: bio"
    # The raised error is clean too: its text becomes a paper's stored last error.
    assert str(CallError("provider", "bad\x00 gateway")) == "provider: bad gateway"


INVALID = '{"yes": "maybe"}'


async def test_in_debug_mode_a_failed_reply_is_kept(conn: Session, journal):
    gw = gateway(MODELS, SdkClient(anthropic_message(INVALID)), journal=journal, debug=True)
    with pytest.raises(CallError) as raised:
        await gw.ask("writer", REQUEST)
    (row,) = await calls(conn)
    assert row["reply"] == INVALID and row["output"] is None
    assert row["error"] == str(raised.value)
    assert row["error"] == (
        "invalid: 2 validation errors: yes: Input should be a valid boolean, unable to interpret "
        "input; why: Field required"
    )

    cut = '{"yes": true, "why": "it sa'
    truncated = SdkClient(anthropic_message(cut, stop_reason="max_tokens"))
    with pytest.raises(CallError, match="truncated"):
        await gateway(MODELS, truncated, journal=journal, debug=True).ask("judge", REQUEST)
    assert (await calls(conn))[-1]["reply"] == cut


async def test_in_debug_mode_an_openrouter_refusal_keeps_what_the_model_said(
    conn: Session, journal
):
    refused = SdkClient(openrouter_completion("", refusal="I cannot help with that"))
    with pytest.raises(CallError, match="refused: unspecified"):
        await gateway(MODELS, openrouter=refused, journal=journal, debug=True).ask("check", REQUEST)
    assert (await calls(conn))[-1]["reply"] == "I cannot help with that"


async def test_out_of_debug_mode_a_failed_reply_is_not_kept_but_what_was_wrong_is(
    conn: Session, journal
):
    with pytest.raises(CallError) as raised:
        await gateway(MODELS, SdkClient(anthropic_message(INVALID)), journal=journal).ask(
            "writer", REQUEST
        )
    (row,) = await calls(conn)
    assert (row["reply"], row["error"]) == (None, str(raised.value))
    assert "yes: Input should be a valid boolean" in row["error"]


async def test_in_debug_mode_a_kept_failed_reply_is_still_never_reused(conn: Session, journal):
    client = SdkClient(anthropic_message(INVALID), anthropic_message(GOOD))
    gw = gateway(MODELS, client, journal=journal, debug=True)
    with pytest.raises(CallError):
        await gw.ask("writer", REQUEST)
    answer = await gw.ask("writer", REQUEST)
    assert not answer.usage.reused and len(client.sent) == 2
    assert (await gw.ask("writer", REQUEST)).usage.source_call_id == answer.usage.source_call_id


def test_debug_mode_is_off_unless_the_file_or_the_environment_turns_it_on(tmp_path, monkeypatch):
    from litwatch import config  # noqa: PLC0415
    from litwatch.gates.database import DatabaseGate  # noqa: PLC0415
    from litwatch.jobs.context import model_gate  # noqa: PLC0415

    monkeypatch.delenv("LITWATCH_DEBUG", raising=False)
    plain, on = tmp_path / "plain.toml", tmp_path / "debug.toml"
    plain.write_text("")
    on.write_text("debug = true\n")
    assert not config.load(plain).debug and config.load(on).debug
    monkeypatch.setenv("LITWATCH_DEBUG", "0")
    assert not config.load(plain).debug
    monkeypatch.setenv("LITWATCH_DEBUG", "1")
    assert config.load(plain).debug
    monkeypatch.delenv("LITWATCH_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)  # no litwatch.toml here: the defaults, and the environment
    assert config.load().debug
    unopened = DatabaseGate("postgresql://unused")
    assert model_gate(unopened, config.load(plain)).on().debug
    assert not model_gate(unopened, config.Config()).on().debug


@pytest.mark.parametrize(
    "args",
    [
        ["nightly"],
        ["intake"],  # a group's own command
        ["digests", "write", "--since", "2026-10-01", "--until", "2026-10-02"],
        ["taxonomy", "check"],  # reads no configuration, so no helper loaded .env for it
    ],
)
def test_every_command_sees_dotenv_on_entry(tmp_path, monkeypatch, args):
    from typer.testing import CliRunner  # noqa: PLC0415

    from litwatch import cli  # noqa: PLC0415

    monkeypatch.setenv("LITWATCH_DEBUG", "")  # recorded, so the undo removes what .env sets
    monkeypatch.delenv("LITWATCH_DEBUG")
    monkeypatch.delenv("LITWATCH_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("LITWATCH_DEBUG=1\n")
    loads, seen, real = [], [], cli.configuration.load_dotenv

    def load_dotenv():
        loads.append(1)
        real()

    def entered(*args):  # the command's first read, then no further: no database, no file
        seen.append(os.environ.get("LITWATCH_DEBUG"))
        raise SystemExit(0)

    monkeypatch.setattr(cli.configuration, "load_dotenv", load_dotenv)
    monkeypatch.setattr(cli.configuration, "load", entered)
    monkeypatch.setattr(cli.configuration, "database_url", entered)  # a command `serve` runs
    monkeypatch.setattr(cli.seeds, "taxonomy", entered)
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert (seen, len(loads)) == (["1"], 1)  # loaded by the root callback, before the command


def test_the_sdk_clients_leave_retrying_to_the_gateway(monkeypatch):
    assert AnthropicProvider(api_key="k").client.max_retries == 0
    assert OpenRouterProvider(api_key="k").client.max_retries == 0
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
    direct = OpenAIProvider(api_key="k").client
    assert direct.max_retries == 0 and str(direct.base_url).rstrip("/") == BASE_URL


async def test_malformed_cached_reply_keeps_its_cost_out_of_unit_price_history(
    conn: Session, journal
):
    completion = openrouter_completion(cost=0.0000718)
    completion.usage.prompt_tokens = 1000
    completion.usage.prompt_tokens_details = {"cached_tokens": 900}
    completion.usage.completion_tokens = "bad count"
    gw = gateway(Models(writer=MUSE), openrouter=SdkClient(completion), journal=journal)
    with pytest.raises(CallError, match="unreadable reply"):
        await gw.ask("writer", REQUEST)
    [row] = await calls(conn)
    assert row["usage"]["cost"] == 0.0000718
    assert await in_read(conn, calls_store.charged_prices, "openrouter", MUSE.model) == (None, None)


async def test_explicit_refusal_without_prose_still_falls_back(conn: Session, journal):
    body = openai_body(refusal="declined")
    body["output"][-1]["content"][0]["refusal"] = None
    role = SOL.model_copy(update={"fallbacks": (HAIKU,)})
    provider = SdkClient(body)
    gw = gateway(
        Models(writer=role),
        openai=provider,
        anthropic=SdkClient(anthropic_message(GOOD)),
        journal=journal,
    )
    answer = await gw.ask("writer", REQUEST)
    assert answer.model == HAIKU.label and len(provider.sent) == 1
    refused, answered = await calls(conn)
    assert refused["error"] == "refused: unspecified" and refused["usage"]["cost"] > 0
    assert answered["error"] is None


@pytest.mark.parametrize("role", [HAIKU, MUSE, SOL], ids=lambda role: role.provider)
async def test_refusal_survives_unreadable_accounting_and_prose(conn: Session, journal, role):
    if role == HAIKU:
        body = anthropic_message(["private"], stop_reason="refusal", category="bio", output="bad")
        category, cost = "bio", None
    elif role == MUSE:
        body = openrouter_completion(["private"], finish_reason="content_filter", cost=0.0021)
        body.usage.completion_tokens = "bad"
        category, cost = "content_filter", 0.0021
    else:
        body = openai_body(refusal="declined")
        body["output"][-1]["content"].append({"type": "output_text", "text": ["private"]})
        body["usage"]["output_tokens_details"]["reasoning_tokens"] = "bad"
        category, cost = "unspecified", 0.0043
    client = SdkClient(body)
    gw = gateway(Models(writer=role), journal=journal, debug=True, **{role.provider: client})
    with pytest.raises(CallError, match=f"refused: {category}"):
        await gw.ask("writer", REQUEST)
    [row] = await calls(conn)
    assert row["error"] == f"refused: {category}"
    assert row["usage"]["cost"] == cost
    assert len(client.sent) == 1 and "private" not in (row["reply"] or "")


@pytest.mark.parametrize("role", [SOL, MUSE], ids=lambda r: r.provider)
async def test_bad_reasoning_counts_keep_transient_failures_and_charges(
    conn: Session, journal, role
):
    if role == SOL:
        failed = openai_body(status="failed", error={"code": "server_error"})
        failed["usage"]["output_tokens_details"]["reasoning_tokens"] = -1
        client = SdkClient(failed, openai_response(GOOD))
        cost = 0.0043
    else:
        empty = openrouter_completion()
        empty.choices = []
        empty.usage.completion_tokens_details["reasoning_tokens"] = -1
        client = SdkClient(empty, openrouter_completion(GOOD))
        cost = 0.0021
    gw = gateway(Models(writer=role), journal=journal, **{role.provider: client})
    assert (await gw.ask("writer", REQUEST)).value.yes
    first, second = await calls(conn)
    assert first["error"].startswith("provider:") and second["error"] is None
    assert first["usage"].get("reasoning_tokens") is None
    assert [row["usage"]["cost"] for row in (first, second)] == [pytest.approx(cost)] * 2


@pytest.mark.parametrize("refusal", [None, "declined"])
async def test_impossible_cache_counts_never_create_a_credit(conn: Session, journal, refusal):
    body = openai_body(GOOD, tokens_in=1000, read=2000, output=0, refusal=refusal)
    client = SdkClient(body)
    error = "refused: unspecified" if refusal else "provider: unreadable reply"
    with pytest.raises(CallError, match=error):
        await gateway(MODELS, openai=client, journal=journal).ask("brief", REQUEST)
    [call] = await calls(conn)
    assert call["usage"]["cost"] is None and call["error"] == error

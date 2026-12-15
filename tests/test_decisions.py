"""Decision requests: asked of a chat model with a strict schema or of a Decisions endpoint,
validated the same way, and journalled and reused like any call."""

import json

import httpx2
import openai
import pytest

from litwatch.config import Models, RoleConfig
from litwatch.llm import CallError, Gateway, ProviderError
from litwatch.llm.anthropic import AnthropicProvider
from litwatch.llm.decisions import Chosen
from litwatch.llm.openrouter import DECISIONS_URL, OpenRouterProvider
from litwatch.llm.types import Choice, DecisionRequest, Predicate
from tests.conftest import calls
from tests.fakes import (
    SdkClient,
    anthropic_message,
    decisions_reply,
    door,
    status_error,
)
from tests.sessions import Session

REQUEST = DecisionRequest(
    "Title: Circuits in a small transformer",
    (
        Predicate("circuits", "Is it about circuits?"),
        Predicate("robotics", "Is it about robots?"),
        Choice(
            "primary_class", "Which class?", (("Circuits", "mechanisms"), ("Robotics", "robots"))
        ),
    ),
)
HAIKU = RoleConfig(provider="anthropic", model="claude-haiku-5-5", effort="low")
JEV = RoleConfig(provider="openrouter", model="typesafe/jev-1.13", decisions=True)
CHAT = {
    "circuits": 0.9,
    "robotics": 0.05,
    "primary_class": {"option": "Circuits", "probability": 0.8},
}


def gateway(role: RoleConfig, client: SdkClient, record=None, *, debug=False) -> Gateway:
    provider = AnthropicProvider if role.provider == "anthropic" else OpenRouterProvider
    return door(
        Models(classify=role),
        {role.provider: provider(client=client)},
        record,
        retry_delays=(0.0,),
        debug=debug,
    )


async def test_a_chat_model_answers_through_a_strict_schema_named_by_the_questions():
    client = SdkClient(anthropic_message(json.dumps(CHAT)))
    answer = await gateway(HAIKU, client).decide("classify", REQUEST)
    assert answer.value.probabilities == {"circuits": 0.9, "robotics": 0.05}
    assert answer.value.choices["primary_class"].option == "Circuits"
    schema = client.sent[0]["output_config"]["format"]["schema"]
    assert list(schema["properties"]) == ["circuits", "robotics", "primary_class"]


async def test_a_decisions_endpoint_is_asked_with_typed_questions_and_answers_the_same_way():
    client = SdkClient(
        decisions_reply({
            "circuits": {"type": "noul", "noul": 0.9},
            "robotics": {"type": "noul", "noul": 0.05},
            "primary_class": {"type": "choice", "choice": "Circuits", "confidence": 0.7,
                              "probabilities": {"Circuits": 0.8, "Robotics": 0.2}},
        })
    )  # fmt: skip
    answer = await gateway(JEV, client).decide("classify", REQUEST)
    sent = client.sent[0]
    assert sent["url"] == DECISIONS_URL and sent["state"] == REQUEST.content
    assert sent["questions"]["robotics"] == {"type": "noul", "instructions": "Is it about robots?"}
    assert sent["questions"]["primary_class"]["criteria"] == {
        "Circuits": "mechanisms",
        "Robotics": "robots",
    }
    assert answer.value.probabilities == {"circuits": 0.9, "robotics": 0.05}
    assert answer.value.choices["primary_class"].probability == 0.8
    assert answer.usage.cost == 0.00005


@pytest.mark.parametrize(
    "change",
    [
        {"robotics": 1.4},  # a probability outside [0, 1]
        {"primary_class": {"option": "Biology", "probability": 0.9}},  # not an option
        {"robotics": None},  # a question left unanswered
    ],
)
async def test_an_answer_that_misses_or_breaks_a_question_is_invalid(change):
    reply = {k: v for k, v in {**CHAT, **change}.items() if v is not None}
    client = SdkClient(anthropic_message(json.dumps(reply)))
    with pytest.raises(CallError) as caught:
        await gateway(HAIKU, client).decide("classify", REQUEST)
    assert caught.value.kind == "invalid"


@pytest.mark.parametrize(
    "answers",
    [
        {"circuits": {"type": "noul", "noul": 0.9}},  # answers missing
        ["not", "an", "object"],
        {"primary_class": {"type": "choice", "choice": ["Circuits"], "probabilities": {}}},
    ],
)  # fmt: skip
async def test_a_missing_or_malformed_decisions_reply_is_invalid(answers):
    client = SdkClient(decisions_reply(answers))
    with pytest.raises(CallError) as caught:
        await gateway(JEV, client).decide("classify", REQUEST)
    assert caught.value.kind == "invalid"
    assert caught.value.usage.cost == 0.00005  # billed, though unusable


@pytest.mark.parametrize(("field", "cost"), [("cost", None), ("input_tokens", 0.00005)])
async def test_unreadable_decisions_usage_settles_without_quoting_the_input(
    conn: Session, journal, field, cost
):
    body = decisions_reply({})
    body["usage"][field] = "private-account"
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=body))
    async with openai.AsyncOpenAI(
        api_key="k", max_retries=0, http_client=openai.DefaultAsyncHttpxClient(transport=transport)
    ) as client:
        gw = door(Models(classify=JEV), {"openrouter": OpenRouterProvider(client=client)}, journal)
        gw.debug = True
        with pytest.raises(CallError, match="provider: unreadable reply") as caught:
            await gw.decide("classify", REQUEST)
    cause = caught.value.__cause__
    assert isinstance(cause, ProviderError) and cause.unanswered
    assert cause.__cause__ is None and cause.__context__ is None
    (row,) = await calls(conn)
    assert row["error"] == "provider: unreadable reply" and row["usage"]["cost"] == cost
    assert row["reply"] is None and "private-account" not in repr(row)


async def test_a_decisions_endpoint_declining_the_content_is_a_refusal():
    client = SdkClient(
        status_error(openai, 403, {"code": 403, "metadata": {"error_type": "refusal"}})
    )
    with pytest.raises(CallError) as caught:
        await gateway(JEV, client).decide("classify", REQUEST)
    assert (caught.value.kind, str(caught.value)) == ("refused", "refused: refusal")


async def test_a_decisions_reply_keeps_answers_and_billing_without_account_metadata():
    sent = decisions_reply({"circuits": {"type": "noul", "noul": 0.9}})
    sent["user_id"] = "private-account"
    sent.update(id="user_private", model="org-private", provider="project_private")
    sent["usage"]["metadata"] = {"key": "private-key"}
    sent["error"] = {"message": "private-message"}
    provider = OpenRouterProvider(client=SdkClient(sent))
    reply = await provider.decide(JEV, REQUEST)
    assert json.loads(reply.text) == {"circuits": 0.9} and reply.usage.cost == 0.00005
    assert reply.raw and json.loads(reply.raw)["answers"] == sent["answers"]
    assert "private" not in reply.raw and "user_id" not in reply.raw
    assert "private" not in reply.usage.model_dump_json()


async def test_a_decision_is_journalled_and_reused(conn: Session, journal):
    client = SdkClient(anthropic_message(json.dumps(CHAT)))
    gw = gateway(HAIKU, client, journal)
    first = await gw.decide("classify", REQUEST, paper_id="2609.1")
    again = await gw.decide("classify", REQUEST, paper_id="2609.1")
    assert len(client.sent) == 1 and again.usage.reused
    assert again.value == first.value
    assert len(await calls(conn)) == 1


async def test_in_debug_mode_a_decisions_reply_is_kept_as_the_endpoint_sent_it(
    conn: Session, journal
):
    sent = decisions_reply(["not", "an", "object"])
    gw = gateway(JEV, SdkClient(sent), journal)
    gw.debug = True
    with pytest.raises(CallError, match="invalid"):
        await gw.decide("classify", REQUEST)
    (row,) = await calls(conn)
    assert json.loads(row["reply"]) == sent


def test_only_openrouter_serves_a_decisions_endpoint():
    with pytest.raises(ValueError, match="only OpenRouter"):
        RoleConfig(provider="anthropic", model="claude-haiku-5-5", decisions=True)


async def test_a_malformed_choice_distribution_leaves_the_choice_without_a_probability():
    client = SdkClient(
        decisions_reply({
            "circuits": {"type": "noul", "noul": 0.9},
            "robotics": {"type": "noul", "noul": 0.1},
            "primary_class": {"type": "choice", "choice": "Circuits", "probabilities": [0.9]},
        })
    )  # fmt: skip
    answer = await gateway(JEV, client).decide("classify", REQUEST)
    assert answer.value.choices["primary_class"] == Chosen(option="Circuits", probability=None)


async def test_unexpected_reply_keys_are_not_validation_labels(conn: Session, journal):
    reply = CHAT | {"unexpected-name": 0, "acct-7f92": "extra", "circuits": 1.1}
    client = SdkClient(anthropic_message(json.dumps(reply)))
    with pytest.raises(CallError) as caught:
        await gateway(HAIKU, client, journal, debug=True).decide("classify", REQUEST)
    [row] = await calls(conn)
    assert caught.value.kind == "invalid"
    assert row["error"] == str(caught.value)
    assert "acct-7f92" not in str(row) and "unexpected-name" not in row["error"]
    assert "circuits:" in row["error"] and "unexpected field:" in row["error"]

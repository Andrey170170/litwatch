"""Every other lab's models, through OpenRouter.

Each request names the providers allowed to serve it. A listed model is served only by its
providers (`only`), tried in order, so one provider's outage falls through to the next.
`require_parameters` skips endpoints that do not support the schema or reasoning
parameters; that check alone did not keep out endpoints that accept `reasoning` and return
no reasoning tokens, which is why the lists exist.
"""

from __future__ import annotations

import json
import math
from typing import Any

import openai
from openai import AsyncOpenAI
from openai.lib._pydantic import to_strict_json_schema

from litwatch.config import RoleConfig
from litwatch.core.privacy import diagnostic
from litwatch.llm import _sdk
from litwatch.llm._sdk import errors, label, service_tier
from litwatch.llm.types import (
    Choice,
    DecisionRequest,
    Predicate,
    ProviderError,
    Reply,
    Request,
    Stop,
    Usage,
)

BASE_URL = "https://openrouter.ai/api/v1"
DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
GENERATION = r"gen-[a-zA-Z0-9_-]+"
MODEL = r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+(?::[a-zA-Z0-9_-]+)?"
# Display names such as "Sail Research", "Z.AI" and routes such as "openai/flex".
PROVIDER = r"(?a)[A-Za-z0-9][\w./-]*(?: [A-Z0-9][\w./-]*)*(?: \([\w.-]+\))?"

# Chosen from the 0.x inference journal and a provider trial; see evals/2026-10-01-providers.md.
DEFAULT_ROUTING: dict[str, tuple[str, ...]] = {
    "openai/gpt-5.6-luna": ("openai/flex", "openai"),
    "openai/gpt-6-luna": ("openai/flex", "openai"),
    "z-ai/glm-5.3": ("baidu", "reka", "wafer"),
    "meta/muse-spark-1.3": ("meta",),
    "meta/muse-spark-1.3-contributor": ("meta",),
    "moonshotai/kimi-k3": ("wafer", "moonshotai", "fireworks"),
}


def chat_request(
    role: RoleConfig,
    request: Request,
    routing: tuple[str, ...],
    max_price: dict[str, float] | None = None,
) -> dict[str, Any]:
    """The chat-completions call for a request; with `max_price` (a job's ceiling), no provider
    dearer than it serves the call."""
    provider: dict[str, Any] = {"require_parameters": True}
    if routing:
        provider |= {"order": list(routing), "only": list(routing)}
    if max_price:
        provider["max_price"] = max_price
    # `usage.include` makes OpenRouter report the call's cost in the usage block.
    extra: dict[str, Any] = {"usage": {"include": True}, "provider": provider}
    if role.effort:
        extra["reasoning"] = {"effort": role.effort}
    out: dict[str, Any] = {
        "model": role.model,
        "messages": [
            {"role": "system", "content": request.system},
            {"role": "user", "content": request.user},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": request.output.__name__,
                "strict": True,
                "schema": to_strict_json_schema(request.output),
            },
        },
        "extra_body": extra,
    }
    if limit := request.max_output_tokens or role.max_output_tokens:
        out["max_completion_tokens"] = limit
    return out


def decisions_request(
    role: RoleConfig,
    request: DecisionRequest,
    routing: tuple[str, ...],
    max_price: dict[str, float] | None = None,
) -> dict[str, Any]:
    """The Decisions endpoint's call: `noul` for a yes/no question, `choice` for a choice; with
    `max_price`, as a chat call's."""
    questions: dict[str, Any] = {}
    for q in request.questions:
        match q:
            case Predicate():
                questions[q.name] = {"type": "noul", "instructions": q.instructions}
            case Choice():
                questions[q.name] = {
                    "type": "choice",
                    "instructions": q.instructions,
                    "criteria": dict(q.options),
                }
    body: dict[str, Any] = {"model": role.model, "state": request.content, "questions": questions}
    provider: dict[str, Any] = {"order": list(routing), "only": list(routing)} if routing else {}
    if max_price:
        provider["max_price"] = max_price
    if provider:
        body["provider"] = provider
    return body


def _mapping(value: Any) -> dict[str, Any]:
    """A reply's object, or an empty one when it is malformed, so validation rejects it."""
    return value if isinstance(value, dict) else {}


def _usage(raw: dict[str, Any], values: dict[str, Any], role: RoleConfig) -> Usage:
    """OpenRouter reports the price independently. Keep it even if a count is unreadable."""
    cost = values.get("cost")
    if cost is not None:
        try:
            amount = float(cost)
        except (TypeError, ValueError, OverflowError):
            amount = math.nan
        if isinstance(cost, bool) or not 0 <= amount < math.inf:
            raise _sdk.unreadable()
        cost = amount
    return Usage(
        model=role.model,
        via="openrouter",
        effort=role.effort,
        cost=cost,
        generation_id=label(raw.get("id"), GENERATION),
        provider=label(raw.get("provider"), PROVIDER),
    )


def decision_reply(raw: Any, request: DecisionRequest, role: RoleConfig) -> Reply:
    """The answers as the JSON a chat model gives for the same request. An answer that is
    missing or of the wrong type is left out, so the gateway rejects the reply as invalid."""
    raw = _sdk.fields(raw)
    answers = _mapping(raw.get("answers"))
    out: dict[str, Any] = {}
    for q in request.questions:
        a = _mapping(answers.get(q.name))
        if isinstance(q, Predicate) and a.get("type") == "noul":
            out[q.name] = a.get("noul")
        elif isinstance(q, Choice) and a.get("type") == "choice":
            option = a.get("choice")
            probabilities = _mapping(a.get("probabilities"))
            # A choice that is not a label is left for validation to reject.
            known = isinstance(option, str)
            probability = probabilities.get(option, a.get("confidence")) if known else None
            out[q.name] = {"option": option, "probability": probability}
    values = _sdk.optional_fields(raw.get("usage"))
    usage = _usage(raw, values, role)
    usage.prompt_tokens, usage.completion_tokens = (
        _sdk.optional_tokens(values.get("input_tokens"), usage) or 0,
        _sdk.optional_tokens(values.get("output_tokens"), usage) or 0,
    )
    # Retain malformed answers for diagnosis without copying the provider's whole envelope.
    labels = {
        "id": usage.generation_id,
        "model": label(raw.get("model"), MODEL),
        "provider": usage.provider,
    }
    sent: dict[str, Any] = {k: v for k, v in labels.items() if v is not None}
    if "answers" in raw:
        sent["answers"] = raw["answers"]
    if "usage" in raw:
        sent["usage"] = {k: values[k] for k in ("input_tokens", "output_tokens") if k in values}
        if "cost" in values:
            sent["usage"]["cost"] = usage.cost
    return Reply(json.dumps(out), Stop.COMPLETE, usage, raw=diagnostic(json.dumps(sent)))


def reply_of(completion: Any, role: RoleConfig) -> Reply:
    """Keep provider-reported billing and cache details, including missing values."""
    raw = _sdk.fields(completion)
    choices = raw.get("choices")
    choice = _sdk.metadata(choices[0]) if isinstance(choices, list) and choices else {}
    message = _sdk.metadata(choice.get("message"))
    finish = choice.get("finish_reason")
    said = message.get("refusal")
    refused = isinstance(said, str) and bool(said)
    filtered = finish == "content_filter"
    try:
        usage = _chat_usage(raw, role)
    except ProviderError as exc:
        # A billed empty completion is retryable even if its token breakdown is bad.
        # An unreadable charge alone does not establish that retryable outcome.
        if not (refused or filtered) and (choices or exc.usage is None):
            raise
        usage = exc.usage or _usage(raw, {}, role)
    if not choices:
        raise ProviderError("the completion has no choices", transient=True, usage=usage)
    text = message.get("content")
    if text is None:
        text = ""
    if refused or filtered:
        safe = diagnostic(text) if isinstance(text, str) else ""
        if refused:
            raw_text = "\n\n".join(filter(None, (safe, said)))
            return Reply(safe, Stop.REFUSED, usage, refusal="unspecified", raw=diagnostic(raw_text))
        return Reply(safe, Stop.REFUSED, usage, refusal="content_filter")
    if not isinstance(choices, list):
        raise _sdk.unreadable(usage)
    _sdk.fields(choice.get("message"), usage)
    if not isinstance(text, str) or (said is not None and not isinstance(said, str)):
        raise _sdk.unreadable(usage)
    return Reply(text, Stop.TRUNCATED if finish == "length" else Stop.COMPLETE, usage)


def _chat_usage(raw: dict[str, Any], role: RoleConfig) -> Usage:
    values = _sdk.optional_fields(raw.get("usage"))
    values = {**_mapping(values.get("model_extra")), **values}
    usage = _usage(raw, values, role)
    prompt = _sdk.optional_fields(values.get("prompt_tokens_details"), usage)
    output = _sdk.optional_fields(values.get("completion_tokens_details"), usage)
    # Never publish partial counts on failure. A prompt without its cache discount
    # would make the reported cost look like a low uncached price.
    tokens_in = _sdk.optional_tokens(values.get("prompt_tokens"), usage)
    tokens_out = _sdk.optional_tokens(values.get("completion_tokens"), usage)
    cached = _sdk.optional_tokens(prompt.get("cached_tokens"), usage)
    written = _sdk.optional_tokens(prompt.get("cache_write_tokens"), usage)
    reasoning = _sdk.optional_tokens(output.get("reasoning_tokens"), usage)
    usage.prompt_tokens, usage.completion_tokens = tokens_in or 0, tokens_out or 0
    usage.service_tier = service_tier(raw.get("service_tier"))
    usage.cached_tokens, usage.cache_write_tokens = cached, written
    usage.reasoning_tokens = reasoning
    return usage


def declined(body: object) -> str | None:
    """The refusal category of a 403 about the request's content rather than the account
    (OpenRouter's API reference, errors): a moderation flag, a guardrail's block, a filter's
    content-policy violation, a model's refusal sent as an error. None for any other 403, a
    budget used up or a permission denied included, which is an `account` error."""
    meta = body.get("metadata") if isinstance(body, dict) else None
    if not isinstance(meta, dict) or meta.get("limit_source"):
        return None
    if (kind := meta.get("error_type")) in ("content_policy_violation", "refusal"):
        return kind
    if meta.get("reasons") or meta.get("flagged_input"):
        return "moderation"
    if meta.get("patterns"):  # what a guardrail matched; its type is permission_denied
        return "guardrail"
    return None


class OpenRouterProvider:
    name = "openrouter"

    def __init__(self, api_key: str | None = None, client: Any = None) -> None:
        # The gateway owns retries; the SDK's own would multiply them.
        self.client = client or AsyncOpenAI(base_url=BASE_URL, api_key=api_key, max_retries=0)

    def routing(self, role: RoleConfig) -> tuple[str, ...]:
        return role.routing or DEFAULT_ROUTING.get(role.model, ())

    async def complete(
        self, role: RoleConfig, request: Request, *, max_price: dict[str, float] | None = None
    ) -> Reply:
        body = chat_request(role, request, self.routing(role), max_price)
        completion = await self._call(self.client.chat.completions.create(**body), role)
        return completion if isinstance(completion, Reply) else reply_of(completion, role)

    async def decide(
        self,
        role: RoleConfig,
        request: DecisionRequest,
        *,
        max_price: dict[str, float] | None = None,
    ) -> Reply:
        body = decisions_request(role, request, self.routing(role), max_price)
        raw = await self._call(self.client.post(DECISIONS_URL, body=body, cast_to=object), role)
        return raw if isinstance(raw, Reply) else decision_reply(raw, request, role)

    async def _call(self, pending: Any, role: RoleConfig) -> Any:
        """The SDK's failures as provider errors, and a request OpenRouter declined for its
        content as the refusal it is (a 403 like the account's own)."""
        with errors(router=True):
            try:
                return await pending
            except openai.PermissionDeniedError as exc:
                if not (category := declined(exc.body)):
                    raise
                # An answered error, not billed. The body can identify the account and
                # repeat the input, even in fields such as the moderation reasons.
                usage = Usage(model=role.model, via="openrouter", effort=role.effort, cost=0.0)
                summary = json.dumps({"status": 403, "refusal": category})
                return Reply("", Stop.REFUSED, usage, refusal=category, raw=summary)

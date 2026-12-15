"""Claude models on Anthropic's own API."""

from __future__ import annotations

from typing import Any

import anthropic
from anthropic import AsyncAnthropic, transform_schema

from litwatch.config import RoleConfig
from litwatch.core.privacy import diagnostic
from litwatch.llm import _sdk
from litwatch.llm._sdk import created_id, errors, label, service_tier
from litwatch.llm.batches import Staged
from litwatch.llm.prices import anthropic_cost
from litwatch.llm.types import (
    DEFAULT_MAX_TOKENS,
    ProviderError,
    Reply,
    Request,
    Stop,
    Usage,
)

# A batch's request errors that are the account's (401, 402, 403), by their error type.
BATCH_ACCOUNT = frozenset({"authentication_error", "billing_error", "permission_error"})
# The categories in the SDK's RefusalStopDetails. Never copy an arbitrary string to status.
REFUSALS = ("cyber", "bio", "frontier_llm", "reasoning_extraction", "general_harms")


def messages_request(role: RoleConfig, request: Request) -> dict[str, Any]:
    """The Messages API call for a request."""
    output_config: dict[str, Any] = {
        "format": {
            "type": "json_schema",
            "schema": transform_schema(request.output.model_json_schema()),
        }
    }
    if role.effort:
        output_config["effort"] = role.effort
    return {
        "model": role.model,
        "max_tokens": request.max_output_tokens or role.max_output_tokens or DEFAULT_MAX_TOKENS,
        # The system prompt repeats across a run's papers; a short one is silently not cached.
        "system": [
            {"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}
        ],
        "messages": [{"role": "user", "content": request.user}],
        "thinking": {"type": "adaptive"},
        "output_config": output_config,
    }


def reply_of(message: Any, role: RoleConfig | None, *, batch: bool = False) -> Reply:
    """The reply of a message, priced at the batch rate for an answer from a batch. Without the
    role (an answer of a batch no call awaits) the model is the message's and the effort unknown."""
    body = _sdk.fields(message)
    model = role.model if role else label(body.get("model"), r"claude-[a-z0-9.-]+") or "unknown"
    refused = body.get("stop_reason") == "refusal"
    usage = Usage(
        model=model,
        via="anthropic",
        effort=role.effort if role else None,
        generation_id=label(body.get("id"), r"msg_[a-zA-Z0-9_-]+"),
        provider="anthropic",
        service_tier="batch" if batch else None,
    )
    text = ""
    try:
        u = _sdk.fields(body.get("usage"))
        fresh = _sdk.tokens(u.get("input_tokens"))
        output = _sdk.tokens(u.get("output_tokens"))
        cache_read = _sdk.optional_tokens(u.get("cache_read_input_tokens")) or 0
        cache_write = _sdk.optional_tokens(u.get("cache_creation_input_tokens")) or 0
        usage.prompt_tokens = fresh + cache_read + cache_write
        usage.completion_tokens = output
        usage.cached_tokens, usage.cache_write_tokens = cache_read, cache_write
        usage.cost = anthropic_cost(model, fresh, cache_read, cache_write, output, batch=batch)
        if not batch:
            usage.service_tier = service_tier(u.get("service_tier"))
        content = _sdk.objects(body.get("content"), usage)
        text = "".join(
            _sdk.string(b.get("text"), usage) for b in content if b.get("type") == "text"
        )
    except ProviderError:
        if not refused:
            raise
    if refused:
        category = _sdk.metadata(body.get("stop_details")).get("category")
        if isinstance(category, str):
            category = category.replace("\x00", "")
        refusal = category if category in REFUSALS else "unspecified"
        return Reply(diagnostic(text), Stop.REFUSED, usage, refusal=refusal)
    stop = Stop.TRUNCATED if body.get("stop_reason") == "max_tokens" else Stop.COMPLETE
    return Reply(text, stop, usage)


class AnthropicProvider:
    name = "anthropic"
    one_model = False  # a Message Batch may mix models
    # A Message Batch carries nothing of ours to find it by (no metadata, no idempotency key,
    # its requests readable only once it ends): a creation whose outcome is unknown is not
    # looked for, its calls sent again as normal calls at once.
    find = None

    def __init__(self, api_key: str | None = None, client: Any = None) -> None:
        # The gateway owns retries; the SDK's own would multiply them.
        self.client = client or AsyncAnthropic(api_key=api_key, max_retries=0)

    def routing(self, role: RoleConfig) -> tuple[str, ...]:
        return ()

    async def complete(self, role: RoleConfig, request: Request) -> Reply:
        with errors():
            message = await self.client.messages.create(**messages_request(role, request))
        return reply_of(message, role)

    # Message Batches (models.md, batches): `custom_id` is the gateway's request key.

    async def submit(self, requests: list[tuple[str, RoleConfig, Request]], staged: Staged) -> str:
        """The batch's id. Created in one step, it has no reference before its id: `staged` is
        told none. A creation may have made the batch as a call may have run (`_sdk.errors`)."""
        await staged(None)
        with errors():
            batch = await self.client.messages.batches.create(
                requests=[
                    {"custom_id": key, "params": messages_request(role, request)}
                    for key, role, request in requests
                ]
            )
        return created_id(batch)

    async def status(self, batch_id: str) -> str:
        """`in_progress`, `canceling` or `ended`; `gone` when the API no longer has it (deleted,
        or the key is another workspace's)."""
        with errors():
            try:
                return (await self.client.messages.batches.retrieve(batch_id)).processing_status
            except anthropic.NotFoundError:
                return "gone"

    async def cancel(self, batch_id: str) -> None:
        with errors():
            await self.client.messages.batches.cancel(batch_id)

    async def results(self, batch_id: str) -> dict[str, Reply | ProviderError | None]:
        """Each request's reply, by its key; an account error for one the account kept the
        batch from answering, never asked again; None for one the batch did not answer
        otherwise (errored, cancelled, expired), which is asked again as a normal call."""
        found: dict[str, Reply | ProviderError | None] = {}
        with errors():
            async for line in await self.client.messages.batches.results(batch_id):
                result = line.result
                if result.type == "succeeded":
                    try:
                        found[line.custom_id] = reply_of(result.message, None, batch=True)
                    except ProviderError as exc:
                        found[line.custom_id] = exc
                elif (
                    result.type == "errored" and (kind := result.error.error.type) in BATCH_ACCOUNT
                ):
                    error = ProviderError(f"{kind} in batch {batch_id}", account=True)
                    found[line.custom_id] = error
                else:
                    found[line.custom_id] = None
        return found

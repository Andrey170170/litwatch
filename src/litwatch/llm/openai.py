"""OpenAI's models on OpenAI's own API: the Responses API with structured output for normal
calls, and the Batch API for batched ones (`llm.batches`), each priced from `llm.prices`.

Its explicit cache controls need GPT-5.6 or later; the models priced (`prices.OPENAI`) are the
GPT-6 and GPT-6.x families litwatch may route. A model without a listed price is answered with
its charge unknown."""

from __future__ import annotations

import json
import logging
from typing import Any

import openai
from openai import AsyncOpenAI
from openai.lib._pydantic import to_strict_json_schema

from litwatch.config import RoleConfig
from litwatch.core.privacy import diagnostic
from litwatch.llm import _sdk
from litwatch.llm._sdk import billing, created_id, errors, label, service_tier
from litwatch.llm._sdk import reason as failure_reason
from litwatch.llm.batches import Answered, Staged
from litwatch.llm.prices import openai_cost, openai_model
from litwatch.llm.types import ACCOUNT_STATUSES, ProviderError, Reply, Request, Stop, Usage

log = logging.getLogger(__name__)

# Explicit, so an `OPENAI_BASE_URL` in the environment never sends the calls elsewhere.
BASE_URL = "https://api.openai.com/v1"
ENDPOINT = "/v1/responses"
# Normal calls ask for it, so a reply is priced only at the rate it was served at.
TIER = "default"
# A request declined for its content, by its error's code (the SDK's `ResponseError` lists
# them): a refusal, which goes down the role's list, rather than a provider's failure.
DECLINED = frozenset({"invalid_prompt", "bio_policy", "misalignment_policy_violation"})
# The Batch API's statuses as the batcher reads them (`batches.BatchProvider.status`).
STATUSES = {
    "validating": "in_progress",
    "in_progress": "in_progress",
    "finalizing": "in_progress",
    "cancelling": "canceling",
    "completed": "ended",
    "expired": "ended",
    "cancelled": "ended",
    "failed": "ended",  # its input was refused: nothing is answered
}
LISTED = 100  # batches per page, looking for the one made from a file (`find`)


def _model(value: object) -> str:
    return label(value, r"(?:gpt-|o[0-9])[a-z0-9.-]*") or "unknown"


def _status(status: str) -> str:
    """A status this module does not know is read as still running: polled until it ends."""
    return STATUSES.get(status, "in_progress")


def responses_request(role: RoleConfig, request: Request) -> dict[str, Any]:
    """The Responses API call for a request. Only the system prompt is cached: it repeats across
    a run's papers, and in explicit mode the paper after its breakpoint is never written to the
    cache, which bills a write (OpenAI's prompt-caching guide). `store` is off, so the response
    is not kept for later retrieval; a batch's input and output files are kept as files."""
    body: dict[str, Any] = {
        "model": role.model,
        "input": [
            {
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": request.system,
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ],
            },
            {"role": "user", "content": request.user},
        ],
        "prompt_cache_options": {"mode": "explicit"},
        "text": {
            "format": {
                "type": "json_schema",
                "name": request.output.__name__,
                "strict": True,
                "schema": to_strict_json_schema(request.output),
            }
        },
        "store": False,
    }
    if role.effort:
        body["reasoning"] = {"effort": role.effort}
    if limit := request.max_output_tokens or role.max_output_tokens:
        body["max_output_tokens"] = limit
    return body


def _declined(error: Any) -> str | None:
    """The refusal category of an error about the request's content, else None."""
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code in DECLINED else None


def reply_of(body: dict[str, Any], role: RoleConfig | None, *, batch: bool = False) -> Reply:
    """The reply of a response, as the API sends it. It is priced at the rate it was served at:
    the batch rate for an answer from a batch, the standard one for a normal call served at
    `TIER`; at any other tier its charge is unknown. Without the role (an answer of a batch no
    call awaits) the model is the response's and the effort unknown. A response that failed is
    a provider error that carries its usage, but for one declined for its content, which is a
    refusal. The reply keeps the role's model, and is priced as the response's."""
    served = _model(body.get("model") or (role.model if role else ""))
    model = role.model if role else openai_model(served)
    tier = "batch" if batch else service_tier(body.get("service_tier"))
    usage = Usage(
        model=model,
        via="openai",
        effort=role.effort if role else None,
        generation_id=label(body.get("id"), r"resp_[a-zA-Z0-9_-]+"),
        provider="openai",
        service_tier=tier,
    )
    status = body.get("status")
    error = body.get("error")
    declined = _refusal(error, usage) if status == "failed" else None
    filtered = (
        status == "incomplete"
        and _sdk.metadata(body.get("incomplete_details")).get("reason") == "content_filter"
    )
    parts, malformed = _parts(body.get("output"))
    refusals = [p.get("refusal") for p in parts if p.get("type") == "refusal"]
    try:
        _account(usage, body.get("usage"), served, batch)
    except ProviderError:
        if not (declined or filtered or refusals):
            raise
    if declined:
        return declined
    texts = [p.get("text") for p in parts if p.get("type") == "output_text"]
    if refusals or filtered:
        text = "".join(t for t in texts if isinstance(t, str))
        if refusals:
            said = "\n\n".join(s for s in (text, *refusals) if isinstance(s, str) and s)
            return Reply(
                diagnostic(text), Stop.REFUSED, usage, refusal="unspecified", raw=diagnostic(said)
            )
        return Reply(diagnostic(text), Stop.REFUSED, usage, refusal="content_filter")
    if status == "failed":
        error = _sdk.optional_fields(error, usage)
        code = error.get("code")
        transient = code in ("server_error", "rate_limit_exceeded")
        detail = failure_reason(error) or "unknown error"
        raise ProviderError(f"response failed: {detail}", transient=transient, usage=usage)
    if malformed:
        raise _sdk.unreadable(usage)
    text = "".join(_sdk.string(t, usage) for t in texts)
    if status == "incomplete":
        _sdk.optional_fields(body.get("incomplete_details"), usage)
        return Reply(text, Stop.TRUNCATED, usage)
    if status != "completed":
        state = status if status in ("cancelled", "queued", "in_progress") else "unknown"
        raise ProviderError(f"the response is {state}", transient=True, usage=usage)
    return Reply(text, Stop.COMPLETE, usage)


def _parts(output: Any) -> tuple[list[dict[str, Any]], bool]:
    """Keep explicit refusals even among broken siblings. Reject malformed answers."""
    if output is None:
        return [], False
    if not isinstance(output, list):
        return [], True
    parts = []
    malformed = False
    for item in output:
        if not isinstance(item, dict):
            malformed = True
            continue
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            malformed = True
            continue
        for part in content:
            if isinstance(part, dict):
                parts.append(part)
            else:
                malformed = True
    return parts, malformed


def _account(usage: Usage, value: Any, served: str, batch: bool) -> None:
    """Publish counts together. Reasoning tokens are optional and do not affect price."""
    if value is None or value == {}:
        return
    u = _sdk.fields(value)
    prompt = _sdk.tokens(u.get("input_tokens"))
    completion = _sdk.tokens(u.get("output_tokens"))
    details = _sdk.optional_fields(u.get("input_tokens_details"))
    cache_read = _sdk.tokens(details.get("cached_tokens", 0))
    cache_write = _sdk.tokens(details.get("cache_write_tokens", 0))
    usage.prompt_tokens, usage.completion_tokens = prompt, completion
    usage.cached_tokens, usage.cache_write_tokens = cache_read, cache_write
    if batch or usage.service_tier == TIER:
        usage.cost = openai_cost(served, prompt, cache_read, cache_write, completion, batch=batch)
    else:
        log.warning(
            "%s served at the %s tier, its cost is not recorded", usage.model, usage.service_tier
        )
    output = _sdk.optional_fields(u.get("output_tokens_details"), usage)
    usage.reasoning_tokens = _sdk.optional_tokens(output.get("reasoning_tokens"), usage)


def _refusal(error: Any, usage: Usage) -> Reply | None:
    """An error about the request's content as the refusal it is, with what it was billed: an
    HTTP 400's, a failed response's, a batch's error line's alike."""
    if (category := _declined(error)) is None:
        return None
    return Reply("", Stop.REFUSED, usage, refusal=category, raw=json.dumps({"code": category}))


def _answer(line: dict[str, Any], batch_id: str, model: str) -> Answered:
    """One line of a batch's output or error file, of `model`'s batch: the reply, or a refusal
    for a request declined for its content; a failure it billed (`ProviderError.usage`); an
    account error, never asked again; None for one the batch did not answer otherwise (failed,
    expired, cancelled), which is asked again as a normal call."""
    response = line.get("response") or {}
    code = response.get("status_code")
    body = response.get("body") or {}
    if code == 200:
        try:
            return reply_of(_sdk.fields(body), None, batch=True)
        except ProviderError as exc:
            return exc
    error = body.get("error") or line.get("error") or {}
    # An answered error, not billed.
    unbilled = Usage(model=model, via="openai", cost=0.0, service_tier="batch")
    if refused := _refusal(error, unbilled):
        return refused
    if code in ACCOUNT_STATUSES or (code == 429 and billing(error)):
        why = failure_reason(error) or "account error"
        return ProviderError(f"HTTP {code} in batch {batch_id}: {why}", account=True)
    return None


class OpenAIProvider:
    name = "openai"
    one_model = True  # a batch's input file may name one model only (OpenAI's Batch API guide)

    def __init__(self, api_key: str | None = None, client: Any = None) -> None:
        # The gateway owns retries; the SDK's own would multiply them.
        self.client = client or AsyncOpenAI(base_url=BASE_URL, api_key=api_key, max_retries=0)

    def routing(self, role: RoleConfig) -> tuple[str, ...]:
        return ()

    async def complete(self, role: RoleConfig, request: Request) -> Reply:
        body: dict[str, Any] = {**responses_request(role, request), "service_tier": TIER}
        with errors():
            try:
                response = await self.client.responses.create(**body)
            except (openai.BadRequestError, openai.PermissionDeniedError) as exc:
                usage = Usage(model=role.model, via="openai", effort=role.effort, cost=0.0)
                if (refused := _refusal(exc.body, usage)) is None:  # an answered error, not billed
                    raise
                return refused
        return reply_of(_sdk.fields(response), role)

    # The Batch API (models.md, batches): `custom_id` is the gateway's request key.

    async def submit(self, requests: list[tuple[str, RoleConfig, Request]], staged: Staged) -> str:
        """The batch's id. Its input file is uploaded first and `staged` its id, so a batch
        whose creation lost its reply can be found by its file (`find`) rather than sent twice
        (P1). A timeout, a lost or unreadable reply or a server failure may have made the
        batch (`unanswered`, `timeout`); any other error made none."""
        lines = [
            json.dumps(
                {
                    "custom_id": key,
                    "method": "POST",
                    "url": ENDPOINT,
                    "body": responses_request(role, request),
                },
                ensure_ascii=False,
            )
            for key, role, request in requests
        ]
        upload = ("requests.jsonl", "\n".join(lines).encode(), "application/jsonl")
        try:
            with errors():
                file_id = created_id(await self.client.files.create(file=upload, purpose="batch"))
        except ProviderError as exc:
            if exc.account:
                raise
            # No batch can come of a file not known to be uploaded.
            raise ProviderError(f"the batch's file was not uploaded: {exc}") from exc
        await staged(file_id)
        with errors():
            batch = await self.client.batches.create(
                input_file_id=file_id, endpoint=ENDPOINT, completion_window="24h"
            )
        return created_id(batch)

    async def find(self, reference: str | None) -> str | None:
        """The batch made of the input file `reference`, in any state, through every page of
        the list; None when there is none (yet)."""
        if reference is None:
            return None
        with errors():
            async for batch in self.client.batches.list(limit=LISTED):
                if batch.input_file_id == reference:
                    return created_id(batch)
        return None

    async def _batch(self, batch_id: str) -> Any:
        """The batch; None when the API has none of that id."""
        try:
            return await self.client.batches.retrieve(batch_id)
        except openai.NotFoundError:
            return None

    async def status(self, batch_id: str) -> str:
        """`in_progress`, `canceling` or `ended`; `gone` when the API has no such batch (deleted,
        or the key is another project's)."""
        with errors():
            batch = await self._batch(batch_id)
        return "gone" if batch is None else _status(batch.status)

    async def cancel(self, batch_id: str) -> None:
        with errors():
            if (batch := await self._batch(batch_id)) is not None:
                await self.client.batches.cancel(batch.id)

    async def results(self, batch_id: str) -> dict[str, Answered]:
        """Each request's answer, by its key, from the batch's output and error files
        (`_answer`). A request neither file names was not answered."""
        found: dict[str, Answered] = {}
        with errors():
            batch = await self._batch(batch_id)
            if batch is None:
                raise ProviderError(f"batch {batch_id} is gone")
            if batch.status == "failed":
                issues = getattr(batch, "errors", None)
                if hasattr(issues, "model_dump"):
                    issues = issues.model_dump()
                entries = issues.get("data") if isinstance(issues, dict) else None
                why = failure_reason(entries[0]) if isinstance(entries, list) and entries else None
                log.warning("batch %s failed: %s", batch_id, why or "unknown error")
            model = openai_model(_model(batch.model))
            for file_id in (batch.output_file_id, batch.error_file_id):
                if file_id is None:
                    continue
                content = await self.client.files.content(file_id)
                # JSON Lines end with "\n" alone: `splitlines` would also break a line at a
                # U+2028 inside one of its strings.
                for text in content.text.split("\n"):
                    if text.strip():
                        line = json.loads(text)
                        found[line["custom_id"]] = _answer(line, batch_id, model)
        return found

"""Safe diagnostic fields and error handling shared by the provider adapters."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Generator
from typing import Any

import anthropic
import httpx2
import openai

from litwatch.core.privacy import diagnostic
from litwatch.llm.types import ACCOUNT_STATUSES, ProviderError, Usage

# OpenAI's 429 can mean that the account has used up its credit, spend or usage limit.
BILLING = frozenset(
    {
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
        "insufficient_quota",
    }
)


# Even a syntactically valid label can be an account identifier instead of a model,
# generation or serving provider. Never keep part of a rejected label.
_PRIVATE_LABEL = re.compile(
    r"(?:^|[_. /:-])(?:user|acct|account|org|organi[sz]ation|proj(?:ect)?|workspace|tenant|"
    r"key|sk|token|bearer|secret)(?:id)?(?:[_. /:-]|$)",
    re.I,
)


def label(value: object, pattern: str) -> str | None:
    """A provider-reported label safe for both the journal and the log."""
    if (
        isinstance(value, str)
        and len(value) <= 128
        and re.fullmatch(pattern, value)
        and not _PRIVATE_LABEL.search(value)
        and diagnostic(value) == value
    ):
        return value
    return None


def service_tier(value: object) -> str | None:
    return label(value, "auto|default|flex|scale|priority|fast|ultrafast|standard|batch")


def unreadable(usage: Usage | None = None) -> ProviderError:
    """A successful HTTP call may be billed even when its reply cannot be read."""
    return ProviderError("unreadable reply", unanswered=True, usage=usage)


def fields(value: Any, usage: Usage | None = None) -> dict[str, Any]:
    """Read an object from JSON or a permissively parsed SDK reply. Serializer warnings
    can quote the provider's input. Check the fields we consume ourselves."""
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(warnings=False)
    if hasattr(value, "__dict__"):
        return vars(value)
    raise unreadable(usage)


def metadata(value: Any) -> dict[str, Any]:
    """Look for an explicit refusal even if adjacent fields are malformed.
    Answer and accounting parsers still require well-formed fields."""
    try:
        return optional_fields(value)
    except ProviderError:
        return {}


def optional_fields(value: Any, usage: Usage | None = None) -> dict[str, Any]:
    return {} if value is None else fields(value, usage)


def tokens(value: object, usage: Usage | None = None) -> int:
    if type(value) is int and 0 <= value < 2**63:
        return value
    raise unreadable(usage)


def optional_tokens(value: object, usage: Usage | None = None) -> int | None:
    return None if value is None else tokens(value, usage)


def objects(value: Any, usage: Usage) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise unreadable(usage)
    return [fields(item, usage) for item in value]


def string(value: object, usage: Usage) -> str:
    if not isinstance(value, str):
        raise unreadable(usage)
    return value


def created_id(response: object) -> str:
    """The SDK's permissive parser can return a success without an ID."""
    identifier = getattr(response, "id", None)
    if not isinstance(identifier, str) or not identifier.strip():
        raise ProviderError("missing ID in creation response", unanswered=True)
    return identifier


def billing(error: object) -> bool:
    """Whether an OpenAI 429 is the account's limit rather than the rate's."""
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    return (isinstance(code, str) and code in BILLING) or error.get("type") == "insufficient_quota"


# Project known causes to fixed text. Even a short provider message or a plausible-looking
# code can quote an input, a key or an account identifier.
_REASONS = {
    "context_length_exceeded": "prompt is too long",
    "invalid_json_schema": "invalid schema",
    "invalid_api_key": "invalid API key",
    "model_not_found": "model not found",
    "unsupported_parameter": "unsupported parameter",
    "data_residency_mismatch": "data_residency_mismatch",
    "rate_limit_exceeded": "rate_limit_exceeded",
    "server_error": "server_error",
    "invalid_json_line": "invalid JSON line",
    "invalid_request_error": "invalid request",
}


def reason(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("error"), dict):
        body = body["error"]
    if billing(body):
        return "account limit"
    message = body.get("message")
    if isinstance(message, str):
        normalized = message.lower()
        for hint in ("prompt is too long", "invalid schema", "insufficient credits"):
            if hint in normalized:
                return hint
    for field in ("code", "type"):
        code = body.get(field)
        if isinstance(code, str) and code in _REASONS:
            return _REASONS[code]
    return None


def _failure(exc: Exception, router: bool) -> Exception:
    name = type(exc).__name__
    # A successful HTTP response the SDK couldn't read may represent a paid call or
    # an accepted batch. Keep the reservation or look up the batch before resending.
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return ProviderError(name, unanswered=True)
    if isinstance(exc, (openai.APIResponseValidationError, anthropic.APIResponseValidationError)):
        return ProviderError(f"{name} (HTTP {exc.status_code})", unanswered=True)
    if isinstance(exc, httpx2.HTTPStatusError):
        return RuntimeError(f"{name} (HTTP {exc.response.status_code})")
    if not isinstance(exc, (openai.APIError, anthropic.APIError)):
        return RuntimeError(name)
    if isinstance(exc, (openai.APITimeoutError, anthropic.APITimeoutError)):
        if isinstance(exc.__cause__, httpx2.ConnectTimeout):
            return ProviderError(f"{name} while connecting", transient=True)
        return ProviderError(name, timeout=True)
    if isinstance(exc, (openai.APIConnectionError, anthropic.APIConnectionError)):
        if isinstance(exc.__cause__, httpx2.ConnectError):  # never opened, nothing sent
            return ProviderError(f"{name} while connecting", transient=True)
        return ProviderError(name, transient=True, unanswered=True)
    if isinstance(exc, (openai.APIStatusError, anthropic.APIStatusError)):
        detail = f"{name} (HTTP {exc.status_code})"
        if why := reason(exc.body):
            detail += f": {why}"
        if exc.status_code >= 500:  # it may have run, billed or not
            return ProviderError(detail, transient=True, unanswered=True)
        if isinstance(exc, openai.RateLimitError) and not router and billing(exc.body):
            return ProviderError(detail, account=True)
        # OpenRouter answers 404 when a model's only provider has no endpoint up.
        if exc.status_code == 429 or (router and exc.status_code == 404):
            return ProviderError(detail, transient=True)
        return ProviderError(detail, account=exc.status_code in ACCOUNT_STATUSES)
    return ProviderError(name)


@contextlib.contextmanager
def errors(*, router: bool = False) -> Generator[None]:
    """Map failures after the adapter has handled its own refusals and missing batches."""
    try:
        yield
    # Reading a batch's result stream can fail after the SDK has returned it, leaving
    # the transport's URL or the JSON decoder's input attached to the exception.
    except (
        openai.OpenAIError,
        anthropic.AnthropicError,
        httpx2.HTTPError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as exc:
        failure = _failure(exc, router)
        try:
            raise failure from None
        finally:
            # A context manager raises inside the caller's exception handler. 'from None'
            # hides that exception in tracebacks but still retains it as __context__.
            failure.__context__ = None

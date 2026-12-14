"""Safe diagnostic fields and error handling shared by the provider adapters."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Generator

import anthropic
import httpx2
import openai

from litwatch.core.privacy import diagnostic
from litwatch.llm.types import ACCOUNT_STATUSES, ProviderError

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


def label(value: object) -> str | None:
    """A reported ID, provider or service tier in usage, which is logged and journalled."""
    return diagnostic(value) if isinstance(value, str) else None


def billing(error: object) -> bool:
    """Whether an OpenAI 429 is the account's limit rather than the rate's."""
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    return (isinstance(code, str) and code in BILLING) or error.get("type") == "insufficient_quota"


def _failure(exc: Exception, router: bool) -> Exception:
    name = type(exc).__name__
    if not isinstance(exc, (openai.APIError, anthropic.APIError)):
        # Keep unexpected transport and decoding failures outside the gateway's retry
        # policy. In particular, an unreadable response is no evidence of a free call.
        return RuntimeError(name)
    if isinstance(exc, (openai.APITimeoutError, anthropic.APITimeoutError)):
        if isinstance(exc.__cause__, httpx2.ConnectTimeout):
            return ProviderError(f"{name} while connecting", transient=True)
        return ProviderError(name, timeout=True)
    if isinstance(exc, (openai.APIConnectionError, anthropic.APIConnectionError)):
        if isinstance(exc.__cause__, httpx2.ConnectError):  # never opened, nothing sent
            return ProviderError(f"{name} while connecting", transient=True)
        return ProviderError(name, transient=True, unanswered=True)
    if isinstance(exc, openai.RateLimitError) and not router and billing(exc.body):
        return ProviderError(f"{name} (HTTP 429, account limit)", account=True)
    # OpenRouter answers 404 when a model's only provider has no endpoint up.
    if isinstance(exc, (openai.RateLimitError, anthropic.RateLimitError)) or (
        router and isinstance(exc, openai.NotFoundError)
    ):
        return ProviderError(name, transient=True)
    if isinstance(exc, (openai.APIStatusError, anthropic.APIStatusError)):
        if exc.status_code >= 500:  # it may have run, billed or not
            return ProviderError(name, transient=True, unanswered=True)
        return ProviderError(
            f"{name} (HTTP {exc.status_code})", account=exc.status_code in ACCOUNT_STATUSES
        )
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

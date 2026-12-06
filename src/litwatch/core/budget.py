"""A model call's accounting (`Usage`), and spend against budget (docs/specs/v1/models.md,
budgets; decision 50): month-to-date spend per provider account, projected to the month's end.
Over budget turns the status line amber; nothing is downgraded or stopped."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel


class Usage(BaseModel):
    """One model call's accounting. `cost` is in USD; None means unknown, never zero."""

    model: str
    via: str | None = None  # the account the call went through: anthropic | openrouter | openai
    effort: str | None = None
    prompt_tokens: int = 0  # all input tokens, cached ones included
    completion_tokens: int = 0
    cost: float | None = None
    generation_id: str | None = None
    provider: str | None = None  # who served it, as the account reports
    service_tier: str | None = None
    cached_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    # A reused reply keeps its original accounting; reuse charges this run nothing.
    reused: bool = False
    original_cost: float | None = None
    source_call_id: int | None = None


class CallStart(BaseModel):
    """A call about to be sent, as its journal row opens: its run and work item, its role
    (`operation`), configured model, effort and provider (`via`), its request key and paper, and
    what it reserved against a ceiling (USD), if it runs under one."""

    run_id: int
    work_id: int | None
    operation: str
    model: str
    key: str
    paper_id: str | None = None
    via: str | None = None
    effort: str | None = None
    reserved: float | None = None


class CallOutcome(BaseModel):
    """How a call's row is settled by what answered it: its charge (`usage`, None when unknown),
    its failure (`refused: …`, `truncated`, `provider: …`, `account: …`; None for a reply its
    caller validates), whether its provider replied (`replied`), which is observed, and in
    debug mode the text of a reply that could not be used (`reply`)."""

    usage: Usage | None = None
    error: str | None = None
    replied: bool = False
    reply: str | None = None


@dataclass(frozen=True)
class Found:
    """What the call journal holds for one request key, as one lookup reads it for the asking
    item (`store.calls.CallJournal.lookup`): its saved, validated answer (`cached`: its `id`,
    `output`, `usage`); the newest refusal or truncation a batch gave the item's attempt before
    (`stop`: its `id`, `error`, `usage`); and every row of it in a batch not yet settled
    (`batches`, newest first: its `id`, its batch's identity `batch`, the name the batch goes by
    now `batch_id`, and `live`, whether a live claim other than the asking item's sent it)."""

    cached: dict[str, Any] | None = None
    stop: dict[str, Any] | None = None
    batches: list[dict[str, Any]] = field(default_factory=list)


# How the rows of a batch whose creation's outcome was unknown, and that was not found, are
# settled (`llm.batches`): such a batch is never followed again (`store.calls.CallJournal`).
MAY_HAVE_BEEN_MADE = "provider: the batch may have been made"
# How the rows of a batch staged and then not made are settled (`llm.batches`), before anything
# was sent: its deadline passed, or no call waited on it. Such a row counts as no call
# (`store.calls`); its call asks again on a row of its own.
NOT_MADE_EXPIRED = "provider: the batch was not made: its deadline passed"
NOT_MADE_UNWANTED = "provider: the batch was not made: no call waits on it"
NOT_MADE = (NOT_MADE_EXPIRED, NOT_MADE_UNWANTED)


# A projection from the first hours of a month says little; spend is spread over at least a day.
MIN_ELAPSED = timedelta(days=1)


class Spend(BaseModel):
    """One provider's month: spent so far, projected to the end, and its budget (None: none)."""

    provider: str
    spent: float
    projected: float
    budget: float | None = None
    over: bool = False  # projected past the budget


def month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def projected(spent: float, now: datetime) -> float:
    """Month-to-date spend carried on at the month's rate so far to the month's end."""
    days = calendar.monthrange(now.year, now.month)[1]
    elapsed = max(now - month_start(now), MIN_ELAPSED)
    return spent * (timedelta(days=days) / elapsed)


def spend(spent: dict[str, float], budgets: dict[str, float], now: datetime) -> list[Spend]:
    """A line per provider that spent this month or has a budget, by provider name."""
    lines = []
    for p in sorted(set(spent) | set(budgets)):
        ahead = projected(spent.get(p, 0.0), now)
        budget = budgets.get(p)
        lines.append(
            Spend(
                provider=p,
                spent=round(spent.get(p, 0.0), 4),
                projected=round(ahead, 4),
                budget=budget,
                over=budget is not None and ahead > budget,
            )
        )
    return lines

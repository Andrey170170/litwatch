"""The Model gate (docs/specs/architecture/a2-work-gate.md, "The Model gate"): one per process,
built by its owner (`serve`, a CLI command, a test), holding the providers, each provider's limit
on normal calls, and the batchers, kept per provider and deadline (`llm.batches`), so the calls
of every item the process runs share them. Roles go to providers with retries, a timeout, reuse
and the call journal.

A run reaches the gate through its own door (`ModelGate.on`, a `Gateway`), which journals its
calls on the run and on the work item each serves (`gates.context.current_work`). The ceiling a
call reserves against and the deadline its batch must be answered by come from the context the
Worker sets for its item (`llm.context`), not from the call site.

One task at a time asks each request in the process, its flight (`Flight`, the gate's `flights`),
started by the first call for it before any read, in a copy of that call's context: it reads,
decides, sends, validates and saves alone, and every call for the request waits on it. Its starter
gets its outcome as it is; any other call only a validated answer, as reuse would give it. A flight
lasts as long as its starter waits, unless a batch owns its request: then it lives to the batch's
outcome and saves its reply, and makes no normal call after it; any other is cancelled with its
starter, which waits for it to end. Closing the gate cancels the flights still running. A flight
reads the journal once before it decides, one lookup for its request and its reuse models'
(`store.calls.CallJournal.lookup`): a saved answer; else the refusal or truncation a batch gave its
item's attempt before; else a batch not yet settled that holds its request, a dead run's included,
waited on as its deadline says, among every such batch: one this gate follows, else one no live
claim sent, adopted; a live claim's batch that this gate does not follow is left to it
(`Gateway._batched`). Each batch followed is in the gate's one map by its identity
(`llm.batches.Batch`), with its own deadline; each caller keeps its own wait.
`recover`, once as the process starts, takes over the batches no live claim will read, so each is
accounted for on its calls' own rows, their run and item kept; one a live claim sent is taken over
once that claim's lease lapses unrenewed (a process killed with its lease still live)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from asyncio import FIRST_COMPLETED
from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, Self, cast

from pydantic import BaseModel, ValidationError

from litwatch.config import Models, RoleConfig, secret
from litwatch.core.budget import CallStart, Found
from litwatch.core.privacy import diagnostic
from litwatch.gates.context import current_work, journal_context, provider_wait
from litwatch.gates.database import attributed_call, outside_unit
from litwatch.gates.work import retryable
from litwatch.llm import ceiling as ceilings
from litwatch.llm import context
from litwatch.llm.batches import (
    JOURNAL_DELAYS,
    MAX_REQUESTS,
    Answered,
    Batch,
    Batcher,
    BatchJournal,
    BatchProvider,
    Held,
    joined,
    journalled,
    looked,
)
from litwatch.llm.decisions import Decision, chat_request, decision_of
from litwatch.llm.types import (
    DEFAULT_MAX_TOKENS,
    DecisionRequest,
    Provider,
    ProviderError,
    Reply,
    Request,
    Stop,
    Usage,
)

log = logging.getLogger(__name__)

# A provider that is briefly away is tried again after each of these; a timeout is not, since
# every attempt already had the whole timeout.
RETRY_DELAYS = (1.0, 5.0, 20.0)
# Bump when validation changes what counts as an acceptable reply.
VALIDATION_VERSION = 1
NORMAL_CALLS = 16  # normal calls in flight per provider, whatever the steps' own limits
# The key of the batcher that sends nothing and follows the batches a call without a deadline
# finds no one following: each under a deadline of its adoption (`Batcher.adopt`), as at a
# deadline, cancelled at once and then drained.
NO_DEADLINE = datetime.min.replace(tzinfo=UTC)
# The least a recovery waits before looking again at a batch a live item's lease keeps.
RECHECK_SECONDS = 1.0


def _without_nul(value: Any) -> Any:
    """Model text can carry a NUL, which Postgres stores in neither text nor jsonb."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_without_nul(v) for v in value]
    if isinstance(value, dict):
        return {k: _without_nul(v) for k, v in value.items()}
    return value


class CallError(Exception):
    """A call produced no usable answer. `kind` is `truncated`, `refused`, `invalid`,
    `timeout`, `provider` or `account` (the provider's 401, 402 or 403, but for OpenRouter's
    403 about the request's content, a refusal: never retried); the
    message carries the detail. `usage` is the reply's, when one
    came back and was billed; `model` the model asked last (`provider:model@effort`). From
    `Gateway.ask`, `refused` means every model asked down the role's list refused."""

    def __init__(
        self,
        kind: str,
        detail: str | None = None,
        usage: Usage | None = None,
        model: str | None = None,
    ) -> None:
        # Provider text can carry a NUL, which Postgres text cannot hold; the message is
        # stored as a paper's last error.
        detail = diagnostic(detail.replace("\x00", "")) if detail else detail
        self.kind, self.detail, self.usage, self.model = kind, detail, usage, model
        super().__init__(f"{kind}: {detail}" if detail else kind)

    @property
    def unusable(self) -> bool:
        """The model answered, and the answer could not be used: asking again is the same
        question to the same model. A timeout, a provider or account error or missing
        credentials say nothing about the paper."""
        return self.kind in ("invalid", "refused", "truncated")


def _validate(request: Request, reply: Reply) -> Any:
    """Raise outside the handler. Validation exceptions retain the entire model reply."""
    try:
        return request.output.model_validate(_without_nul(json.loads(reply.text)))
    except json.JSONDecodeError:
        detail = "not JSON"
    except ValidationError as exc:
        # For a forbidden extra, the location is a provider-chosen key.
        errors = []
        for error in exc.errors(include_input=False):
            where = (
                "unexpected field"
                if error["type"] == "extra_forbidden"
                else ".".join(map(str, error["loc"]))
            )
            errors.append(f"{where or 'reply'}: {error['msg']}")
        said = "; ".join(errors)
        detail = f"{exc.error_count()} validation errors: {said}"
    raise CallError("invalid", detail, reply.usage)


class Journal(Protocol):
    """Where a run's calls are recorded and found again (`store.calls.CallJournal`). Without
    `observes` (an evaluation's), its calls neither batch nor wait on a batch; without it or
    `reuses`, they take no flight."""

    run_id: int | None
    observes: bool
    reuses: bool

    async def cached(self, key: str) -> dict[str, Any] | None: ...
    async def start(self, call: CallStart) -> int: ...
    async def record(self, call_id: int, usage: Usage) -> None: ...
    async def accept(self, call_id: int, output: dict[str, Any]) -> None: ...
    async def reject(
        self,
        call_id: int,
        error: str,
        reply: str | None = None,
        *,
        account: str | None = None,
        usage: Usage | None = None,
    ) -> None: ...
    async def refused(self, key: str, paper_id: str | None) -> bool: ...
    async def lookup(
        self, keys: list[str], me: int | None, *, batched: Sequence[str] = ()
    ) -> dict[str, Found]: ...


class GateJournal(BatchJournal, Protocol):
    """The gate's own journal: its batches' calls, and the batches left open."""

    async def open_batches(self, batches: list[int] | None = None) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class Answer[T: BaseModel]:
    """A validated reply and what it cost."""

    value: T
    usage: Usage
    model: str  # `provider:model@effort`, for the record of who said it


# Why a flight whose starter left ends when the batch that owned its request gave no answer: no
# call waits on a normal call.
UNWANTED = "not sent: no call waits on it"


@dataclass(eq=False)
class Flight:
    """The one task that asks a request in the process now (`task`, in its starter's context:
    its item, run, deadline and ceiling), in the gate's `flights` by its key until it ends: it
    reads the journal, decides, sends, validates and saves alone, and its callers only wait on
    it (`callers`, the starter included). Where it waits (`at`): None while it reads or makes a
    normal call, its request held (`Held`), or the batch that owns its request (`Batch`), from
    the batch's contents being fixed or from finding it by its row; `moved` is done as `at`
    changes, for a waiter without a deadline, which waits differently on each.

    It lasts as long as its starter waits, unless a batch owns its request (`starter_left`):
    then it lives to the batch's outcome, saves a reply, and makes no normal call after it
    (`left`). Its other callers' leaving changes nothing."""

    key: str
    model: str  # its role's label: only an answer of this model is shared
    flights: dict[str, Flight]
    task: asyncio.Task[Answer[Any]] = field(init=False)
    done: asyncio.Future[None] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    at: Held | Batch | None = None
    moved: asyncio.Future[None] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    callers: int = 0
    left: bool = False  # its starter stopped waiting
    closing: bool = False  # cancelled as the gate closes, not with its starter

    def start(self, work: Coroutine[Any, Any, Answer[Any]]) -> None:
        self.task = asyncio.create_task(work)  # in a copy of this context, its starter's
        self.task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[Answer[Any]]) -> None:
        """Out of `flights` on every path, a task cancelled before it ran included; a failure
        no starter raises is logged."""
        self.leave()
        exc = None if task.cancelled() else task.exception()
        unsent = isinstance(exc, CallError) and exc.detail == UNWANTED  # nothing sent, nothing lost
        if exc is not None and self.left and not unsent:
            log.warning("model gate: a call its caller left failed: %r", exc)
        self.done.set_result(None)

    def move(self, at: Held | Batch | None) -> None:
        self.at, moved = at, self.moved
        self.moved = asyncio.get_running_loop().create_future()
        moved.set_result(None)

    def wanted(self) -> bool:
        """Whether a call still waits on it: its request, held, counts as wanted only then."""
        return self.callers > 0

    def pending_batch(self) -> datetime | None:
        # The flight still owns the answer while the journal saves it.
        if isinstance(self.at, Batch):
            answer = self.at.waiting.get(self.key)
            if answer is not None and not answer.done():
                return self.at.deadline
        return None

    @contextlib.contextmanager
    def waited_on(self) -> Generator[None]:
        self.callers += 1
        try:
            with provider_wait(lambda: self.pending_batch()):
                yield
        finally:
            self.callers -= 1

    def starter_left(self) -> bool:
        """Its starter stopped waiting: whether the starter waits for it to end. A batch owns
        its request: it lives on, and the starter does not wait. Else it is cancelled, its
        request, still held, taken out at once (never sent), and the starter waits."""
        self.left = True
        if isinstance(at := self.at, Batch):
            return False
        if isinstance(at, Held):
            at.holder.unhold(at)
            self.move(None)  # no longer held: a waiter waits for it to end, not for a batch
        self.task.cancel()
        return True

    async def ended(self) -> None:
        """Wait for it to end, however often the waiter is cancelled meanwhile."""
        while not self.done.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(self.done)

    def leave(self) -> None:
        """Out of `flights`: the next call starts a flight of its own."""
        if self.flights.get(self.key) is self:
            del self.flights[self.key]

    def shared(self) -> Answer[Any] | None:
        """What it gives a caller other than its starter: its validated answer, of its model;
        else None (not shared), cancelled with its starter included. Cancelled as the gate
        closes, it is raised."""
        if self.task.cancelled():
            if self.closing:
                raise asyncio.CancelledError("the Model gate closed")
            return None
        if self.task.exception() is not None:
            return None
        answer = self.task.result()
        return answer if answer.model == self.model else None


class DecisionProvider(Provider, Protocol):
    """A provider with a Decisions endpoint. It answers in the JSON a chat model would give for
    the same request (`decisions.chat_request`)."""

    async def decide(
        self, role: RoleConfig, request: DecisionRequest, *, max_price: dict | None = None
    ) -> Reply: ...


class ModelGate:
    """The process's one Model gate over `providers`, serving `models` unless a door names its
    own (`on`). `journal` is the gate's own (`store.calls.CallJournal` of no run): its batches'
    calls are opened and settled on it, whichever run they are of. Closing it cancels its
    flights, then stops its batchers: a batch still open is left on its rows for the next
    process to account for."""

    def __init__(
        self,
        models: Models,
        providers: Mapping[str, Provider],
        journal: GateJournal | None = None,
        *,
        retry_delays: tuple[float, ...] = RETRY_DELAYS,
        debug: bool = False,
        normal_calls: int = NORMAL_CALLS,
        batch_options: dict[str, Any] | None = None,
    ) -> None:
        self.models, self.providers, self.journal = models, providers, journal
        self.retry_delays, self.debug = retry_delays, debug
        self.batch_options = batch_options or {}  # the `Batcher`'s timings and clock (tests)
        self.now: Callable[[], datetime] = self.batch_options.get("now", lambda: datetime.now(UTC))
        self.journal_delays: tuple[float, ...] = self.batch_options.get(
            "journal_delays", JOURNAL_DELAYS
        )
        self.limits = {name: asyncio.Semaphore(normal_calls) for name in providers}
        self.flights: dict[str, Flight] = {}  # by request key
        self.batches: dict[int, Batch] = {}  # every batch followed, by identity, all batchers'
        self._batchers: dict[tuple[str, datetime], Batcher] = {}
        self._recovering: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def on(
        self,
        journal: Journal | None = None,
        *,
        models: Models | None = None,
        retry_delays: tuple[float, ...] | None = None,
    ) -> Gateway:
        """A door to the gate for one run's calls, journalled on `journal` (none: not at all),
        serving `models` (by default the gate's), with `retry_delays` its own when given (an
        evaluation's)."""
        return Gateway(
            self,
            journal,
            models or self.models,
            self.retry_delays if retry_delays is None else retry_delays,
            self.debug,
        )

    def batcher(self, provider: str, deadline: datetime) -> Batcher | None:
        """The batcher of `provider`'s calls with `deadline` (`NO_DEADLINE`: of the calls
        without one), made at its first call; None for a provider that does not batch. One
        whose drain is over and that holds nothing is let go as another is made."""
        found = self.providers.get(provider)
        if not isinstance(found, BatchProvider):
            return None
        if (provider, deadline) not in self._batchers:
            self._batchers = {k: b for k, b in self._batchers.items() if not b.idle()}
            self._batchers[(provider, deadline)] = Batcher(
                found,
                self.journal,
                deadline,
                batches=self.batches,
                debug=self.debug,
                **self.batch_options,
            )
        return self._batchers[(provider, deadline)]

    async def recover(self, deadline: datetime) -> int:
        """Take over the batches left open that no live claim will read (a dead process's, or
        one given up on), each followed until it ends or `deadline`'s drain is over (cancelled
        at the deadline), so each is accounted for in full, on its calls' rows, whether or not
        its calls are asked again: once, as the process starts. One a live claim sent then (its
        process killed with its lease still live, or a command still running) is looked at
        again, by its identity, as that lease lapses (`_reconsidered`). Returns how many it
        takes over now."""
        if self.journal is None:
            return 0
        rows = await self.journal.open_batches()
        taken = self._take_over(rows, deadline)
        if blocked := [r["batch"] for r in rows if r["live_until"] is not None]:
            self._recovering = asyncio.create_task(self._reconsidered(blocked, deadline))
            self._recovering.add_done_callback(_logged)
        return taken

    def _take_over(self, rows: list[dict[str, Any]], deadline: datetime) -> int:
        """Follow each batch of `rows` that no live claim sent and no batcher here follows, by
        its provider whatever roles use now (one without credentials now is left), under the
        name it goes by now."""
        taken = 0
        for row in rows:
            if row["live_until"] is not None or row["batch"] in self.batches:
                continue
            if (batcher := self.batcher(row["provider"], deadline)) is not None:
                batcher.adopt(row["batch"], row["batch_id"], deadline)
                taken += 1
        return taken

    async def _reconsidered(self, blocked: list[int], deadline: datetime) -> None:
        """The batches a live claim sent as the process started, looked at again, by identity,
        as the earliest of their leases lapses: each taken over once no live claim holds it (its
        lease lapsed unrenewed, the item taken back under a new claim, or ended), and let go
        once it is settled or followed here (its item, run again here, attached to it). A
        command that keeps its lease keeps its batch. A read that fails is tried again."""
        assert self.journal is not None
        while blocked:
            try:
                rows = await self.journal.open_batches(blocked)
            except Exception as exc:
                if not retryable(exc):
                    raise
                log.warning("model gate: looking at the batches left again failed: %s", exc)
                await asyncio.sleep(RECHECK_SECONDS)
                continue
            self._take_over(rows, deadline)
            held = [
                r for r in rows if r["live_until"] is not None and r["batch"] not in self.batches
            ]
            blocked = [r["batch"] for r in held]
            if held:
                lapse = min(r["live_until"] for r in held) - datetime.now(UTC)
                await asyncio.sleep(max(RECHECK_SECONDS, lapse.total_seconds() + 0.5))

    @property
    def can_batch(self) -> bool:
        """Whether some provider of the gate batches: calls under a deadline ahead batch."""
        return any(isinstance(p, BatchProvider) for p in self.providers.values())

    def role_batches(self, role: str) -> bool:
        """Whether the calls of `role` batch under a deadline ahead: its provider batches (its
        fallbacks are batched as its model is, `_batchable`)."""
        return isinstance(self.providers.get(self.models.role(role).provider), BatchProvider)

    async def settle(self, deadline: datetime) -> None:
        """Wait until the batches of calls with `deadline` are read or given up on."""
        for (_, until), batcher in list(self._batchers.items()):
            if until == deadline:
                with provider_wait(lambda: deadline):
                    await batcher.settle()

    async def close(self) -> None:
        """Cancel the flights still running, and wait for them (their callers' waits raise the
        cancellation, `Flight.closing`); then stop recovering and batching: a call without a
        flight still waiting on a batch goes as a normal call, and a batch still open is left on
        its rows for the next process."""
        flown = []
        for flight in self.flights.values():
            flight.closing = True
            flight.task.cancel()
            flown.append(flight.task)
        await asyncio.gather(*flown, return_exceptions=True)
        if self._recovering is not None:
            self._recovering.cancel()
            await asyncio.gather(self._recovering, return_exceptions=True)
        for batcher in list(self._batchers.values()):
            await batcher.close()
        self._batchers = {}


class Gateway:
    """One run's door to the Model gate. `ask(role, request)` and `decide(role, request)` are
    the whole interface the pipeline uses. An invalid reply's error carries what the validator
    said; in `debug` mode a reply that could not be used is also journalled with the call. While
    the work context has a deadline ahead (`llm.context`), the calls on a provider that batches
    go in the gate's batches for that deadline; the caller does not know."""

    def __init__(
        self,
        gate: ModelGate,
        journal: Journal | None,
        models: Models,
        retry_delays: tuple[float, ...],
        debug: bool,
    ) -> None:
        self.gate, self.journal, self.models = gate, journal, models
        self.retry_delays, self.debug = retry_delays, debug

    @property
    def providers(self) -> Mapping[str, Provider]:
        return self.gate.providers

    @property
    def ceiling(self) -> ceilings.Ceiling | None:
        """The ceiling this task's calls reserve against (`llm.context`), if any."""
        return context.current().ceiling

    def batching_until(self) -> datetime | None:
        """The deadline this task's calls batch until, while it is ahead and some provider
        batches, else None. An evaluation's calls never batch."""
        deadline = context.current().deadline
        if deadline is None or self.journal is None or not self.journal.observes:
            return None
        return deadline if self.gate.can_batch and self.gate.now() < deadline else None

    @property
    def batching(self) -> bool:
        return self.batching_until() is not None

    def width(self, limit: int) -> int:
        """A step's calls in flight: all of them while batching, so a step is one batch (normal
        calls stay bounded per provider, and the journal's units queue for their share of the
        pool, `store.calls.CallJournal`); else `limit`."""
        return MAX_REQUESTS if self.batching else limit

    async def settle(self) -> None:
        """Wait until the batches of this task's deadline, a dead run's it took over included,
        are read or given up on."""
        if (deadline := context.current().deadline) is not None:
            await self.gate.settle(deadline)

    def _provider(self, role: RoleConfig) -> Provider:
        if role.provider not in self.providers:
            raise CallError("provider", f"no credentials for {role.provider}")
        return self.providers[role.provider]

    def request_key(self, role: RoleConfig, request: Request) -> str:
        """Identical means the same resolved provider, model, effort and routing as well as
        the same request, so two roles never share a reply and a model change is a new call."""
        material = {
            "validation_version": VALIDATION_VERSION,
            "provider": role.provider,
            "model": role.model,
            "effort": role.effort,
            "routing": list(self._provider(role).routing(role)),
            "max_output_tokens": role.max_output_tokens,
            "request": request.key_material(),
        }
        if role.decisions:  # another endpoint, another answer; absent keeps older keys
            material["decisions"] = True
        return hashlib.sha256(json.dumps(material, ensure_ascii=True).encode()).hexdigest()

    async def complete(
        self,
        role_name: str,
        role: RoleConfig,
        request: Request,
        send: Callable[..., Awaitable[Reply]] | None = None,
    ) -> Reply:
        """One reply from `role`, a model of the role's list, after retries. Not journalled;
        `ask` is. `send` replaces the chat call (a Decisions endpoint). Under a `ceiling`, each
        attempt first reserves the most it can cost (`llm.ceiling`)."""
        outside_unit(f"a model call for role {role_name!r}")
        attributed_call(f"a model call for role {role_name!r}")
        return await self._complete(role_name, role, request, send)

    async def _complete(
        self,
        role_name: str,
        role: RoleConfig,
        request: Request,
        send: Callable[..., Awaitable[Reply]] | None = None,
        opened: Callable[[float | None], Awaitable[None]] | None = None,
        failed: Callable[[ProviderError, Usage | None], Awaitable[None]] | None = None,
    ) -> Reply:
        """`complete`, for a caller that checked the nesting itself (`ask`), which keeps a
        journal row per send: `opened` before each attempt is sent, once the ceiling admits
        it, with what it reserved, and `failed` told of each attempt that failed and is tried
        again, with what it was charged (`_failure_usage`), as the last one's `CallError`
        carries it."""
        if not context.current().normal:
            raise context.NeedsAdmission(f"a normal call for role {role_name!r}")
        provider = self._provider(role)
        bound = self.ceiling  # the work context's, for every attempt of this call
        role, limits = self._limits(bound, role, request)
        for delay in (*self.retry_delays, None):
            reserved = await self._reserve(bound, role, request)
            cost: float | None = None  # what the attempt was charged, when known
            # Whether it went out: an attempt stopped before (cancelled waiting for the
            # provider's limit, or its row not opened) was charged nothing.
            sent = False
            try:
                async with self.gate.limits[role.provider]:
                    if opened is not None:
                        await opened(reserved)
                    sent = True
                    async with asyncio.timeout(role.timeout_seconds):
                        if send:
                            reply = await send(provider, role, **limits)
                        else:
                            reply = await provider.complete(role, request, **limits)
                cost = reply.usage.cost
                return reply
            except TimeoutError as exc:
                raise CallError("timeout", f"{role.timeout_seconds:g}s") from exc
            except ProviderError as exc:
                # A timeout, a lost connection, a 5xx or an unknown charge keeps its reservation.
                usage = _failure_usage(exc, role)
                cost = usage.cost if usage is not None else None
                if exc.timeout:
                    raise CallError("timeout", str(exc)) from exc
                if exc.account:
                    raise CallError("account", str(exc), usage) from exc
                if delay is None or not exc.transient:
                    raise CallError("provider", str(exc), usage) from exc
                if failed is not None:
                    await failed(exc, usage)
                log.warning("role=%s %s, trying again in %ss", role_name, exc, delay)
            finally:
                if reserved is not None and bound is not None:
                    await bound.settle(reserved, cost if sent else 0.0)
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    @staticmethod
    def _limits(
        under: ceilings.Ceiling | None, role: RoleConfig, request: Request
    ) -> tuple[RoleConfig, dict[str, Any]]:
        """Under a ceiling, the role with the output cap its route's bound sets when it has none,
        and the prices sent with the call (`max_price`); else as it is."""
        if under is None:
            return role, {}
        bound = under.bound(role, ceilings.input_tokens(request))
        if bound is None:
            return role, {}
        if bound.max_output and not (request.max_output_tokens or role.max_output_tokens):
            role = role.model_copy(update={"max_output_tokens": bound.max_output})
        return role, {"max_price": bound.max_price} if bound.max_price else {}

    @staticmethod
    async def _reserve(
        under: ceilings.Ceiling | None, role: RoleConfig, request: Request
    ) -> float | None:
        """Reserve the attempt's most against the ceiling, if there is one; raises `CallError`
        `unpriced` for a route without a price bound, `ceiling` when it does not fit."""
        if under is None:
            return None
        tokens_in = ceilings.input_tokens(request)
        bound = under.bound(role, tokens_in)
        if bound is None:
            raise CallError("unpriced", f"{role.label} has no price bound to run under a ceiling")
        most = under.most(bound, tokens_in, _max_output(role, request))
        try:
            await under.reserve(most)
        except ceilings.CeilingReachedError as exc:
            raise CallError("ceiling", f"${most:.4f} does not fit in what is left") from exc
        return most

    async def decide(
        self, role_name: str, request: DecisionRequest, *, paper_id: str | None = None
    ) -> Answer[Decision]:
        """A validated decision: every question answered, every probability in [0, 1], every
        choice one of its options. Raises `CallError` as `ask` does."""
        role = self.models.role(role_name)
        chat = chat_request(request)
        send = None
        if role.decisions:

            async def send(provider: Provider, role: RoleConfig, **limits: Any) -> Reply:
                # Configuration allows a Decisions endpoint only on OpenRouter.
                return await cast(DecisionProvider, provider).decide(role, request, **limits)

        answer = await self.ask(role_name, chat, paper_id=paper_id, send=send)
        return Answer(decision_of(answer.value, request), answer.usage, answer.model)

    async def ask[T: BaseModel](
        self,
        role_name: str,
        request: Request,
        *,
        paper_id: str | None = None,
        send: Callable[..., Awaitable[Reply]] | None = None,
        start: int = 0,
    ) -> Answer[T]:
        """A validated answer from the role's list: its model, then its fallbacks (models.md,
        roles). An answer any of them gave to the identical question is reused. Otherwise the
        model at `start` is asked (the step's unusable answers in a row, D4; past the end, the
        last): a refusal goes to the next at once, past the end to the top, each journalled under
        the role with its model, and when every model in the list refused, the last refusal is
        raised. Any other failure is raised at once: an unusable answer moves down only with the
        next run's `start`, and a call that got no answer never does.

        The reply is recorded before it is validated, so a rejected one still has its charge;
        only validated outputs are reusable. The reply's text is kept only in debug mode.
        """
        # Before the journal is read: `decide`, a reused answer and a batched call come through
        # here too, and none of them runs inside a Database-gate unit.
        outside_unit(f"a model call for role {role_name!r}")
        attributed_call(f"a model call for role {role_name!r}")
        models = self.models.role(role_name).models
        # The saved answers of every model, read by the first asked in its flight's one lookup;
        # a model without credentials can have answered nothing. After a refusal, the next
        # model's flight reads its own in its lookup, which it makes anyway.
        reuse = [m for m in models if m.provider in self.providers]
        refusal: CallError | None = None
        start = min(start, len(models) - 1)
        for model in models[start:] + models[:start]:
            if refusal:
                log.info("role=%s paper=%s refused: asking %s", role_name, paper_id, model.label)
                reuse = [m for m in (model,) if m.provider in self.providers]
            try:
                return await self._ask(
                    role_name, model, request, paper_id=paper_id, send=send, reuse=reuse
                )
            except CallError as exc:
                if exc.kind != "refused":
                    raise
                refusal = exc
        assert refusal is not None
        raise refusal

    async def refused_throughout(
        self, role_name: str, request: Request, *, paper_id: str | None = None
    ) -> bool:
        """Whether every model of the role's list, as it is now, refused this identical question,
        by the journal, and none has a validated answer to it (one an earlier run got, which
        `ask` reuses; an evaluation's calls are no production run's, so neither its answers nor
        its refusals count here): a refusal remembered from an earlier run holds only while the
        question and the list are unchanged. A model without credentials now has not: asked, it
        is a call with no answer."""
        outside_unit(f"the model journal read for role {role_name!r}")
        attributed_call(f"the model journal read for role {role_name!r}")
        if not self.journal:
            return False
        for model in self.models.role(role_name).models:
            if model.provider not in self.providers:
                return False
            key = self.request_key(model, request)
            if await self.journal.cached(key) or not await self.journal.refused(key, paper_id):
                return False
        return True

    async def _saved[T: BaseModel](
        self, models: list[RoleConfig], request: Request
    ) -> Answer[T] | None:
        """The validated answer of an identical earlier call to the first of `models` that has
        one, at no cost, in one journal read."""
        if not self.journal or not models:
            return None
        keyed = [(m, self.request_key(m, request)) for m in models]
        found = await self.journal.lookup([k for _, k in keyed], None)
        return _first_saved(found, keyed, request)

    async def _ask[T: BaseModel](
        self,
        role_name: str,
        role: RoleConfig,
        request: Request,
        *,
        paper_id: str | None = None,
        send: Callable[..., Awaitable[Reply]] | None = None,
        reuse: list[RoleConfig],
    ) -> Answer[T]:
        """One model of the role's list, asked and journalled under the role's name, the saved
        answers of `reuse` read first (also before the credentials error of a model without
        them). A call whose journal reuses and observes starts the request's flight (`Flight`),
        synchronously, and gets its outcome as it is, or waits on the flight already there
        (`_waited`): given its validated answer, it takes it as a reused one; not, it asks again,
        maybe starting the next flight, which reads the journal afresh."""
        # A model without credentials can have answered nothing; others may have.
        if role.provider not in self.providers and (answer := await self._saved(reuse, request)):
            return answer
        key = self.request_key(role, request)
        journal = self.journal
        if journal is None or not (journal.observes and journal.reuses):
            return await self._asked(role_name, role, key, request, paper_id, send, reuse)
        flights = self.gate.flights
        while True:
            if (flight := flights.get(key)) is None:  # no await since the get: no other started it
                flight = flights[key] = Flight(key, role.label, flights)
                flight.start(
                    self._asked(role_name, role, key, request, paper_id, send, reuse, flight)
                )
                try:
                    with flight.waited_on():
                        await asyncio.shield(flight.done)
                except asyncio.CancelledError:
                    if flight.starter_left():
                        await flight.ended()  # its journal writes under way commit first
                    raise
                return cast(Answer[T], flight.task.result())  # its answer or its error, as it is
            with flight.waited_on():
                waited = await self._waited(flight)
            if waited == "alone":
                if answer := await self._saved(reuse or [role], request):
                    return answer
                return await self._asked(
                    role_name, role, key, request, paper_id, send, [], batched=False
                )
            if waited is not None:
                return _shared(waited)

    async def _waited(self, flight: Flight) -> Answer[Any] | Literal["alone"] | None:
        """What a call that finds `flight` is given: its validated answer, or None (not shared).
        A call without a deadline waits only as long as one look would: through the flight's
        journal read and normal call, not for its request held or in a batch being made (no
        look can end it), and for its batch's next look; "alone" when it waits no longer: it
        rechecks the saved answers, then makes a normal call of its own, with no flight."""
        if context.current().deadline is not None:
            await asyncio.shield(flight.done)
            return flight.shared()
        while not flight.done.done():
            if flight.at is None:
                await asyncio.wait({flight.done, flight.moved}, return_when=FIRST_COMPLETED)
                continue
            await looked(flight.at, asyncio.shield(flight.done))
            if not flight.done.done():
                return "alone"
        return flight.shared()

    async def _asked[T: BaseModel](
        self,
        role_name: str,
        role: RoleConfig,
        key: str,
        request: Request,
        paper_id: str | None,
        send: Callable[..., Awaitable[Reply]] | None,
        reuse: list[RoleConfig],
        flight: Flight | None = None,
        *,
        batched: bool = True,
    ) -> Answer[T]:
        """`_ask`'s path, alone for its request (`flight`, which it tells where it waits), after
        one journal read (`store.calls.CallJournal.lookup`, of `reuse`'s keys and, batched, its
        own): a saved answer of `reuse`; else the request in a batch (`batched`: one it finds,
        or this deadline's), or as a normal call."""
        journal = self.journal
        batchable = batched and self._batchable(role, send)
        keyed: list[tuple[RoleConfig, str]] = []
        found: dict[str, Found] = {}
        if journal is not None:
            keyed = [(m, key if m is role else self.request_key(m, request)) for m in reuse]
            if keyed or batchable:  # every saved answer; batch rows of its own key only
                batched_keys = [key] if batchable else []
                me = _me() if batchable else None
                found = await journal.lookup([k for _, k in keyed], me, batched=batched_keys)
        if answer := _first_saved(found, keyed, request):
            return answer
        # A batch's reply comes on its row, settled by its batcher but for the output.
        call_id, reply, attached = None, None, False
        if batchable:
            call_id, reply, attached = await self._batched(
                role_name, role, key, request, paper_id, flight, found[key]
            )
            if flight is not None and reply is None:
                if flight.left:  # a batch owned the request and gave no answer: no normal call
                    raise CallError("provider", UNWANTED)
                if flight.at is not None:
                    flight.move(None)
        if attached and reply is None and (answer := await self._saved([role], request)):
            return answer  # its batch's answer, saved meanwhile (another call validated it)
        in_batch = isinstance(reply, Reply)
        charged: Usage | None = None  # what a send that failed was charged, settled with it

        async def opened(reserved: float | None) -> None:
            """Each normal send on a row of its own, with what it reserved."""
            nonlocal call_id
            call_id = await self._start(role_name, role, key, paper_id, reserved)

        async def failed(exc: ProviderError, usage: Usage | None) -> None:
            """A send that failed and is tried again, settled with its charge where known, and
            let go: the next send has a row of its own once admitted."""
            nonlocal call_id
            if journal and (failed_id := call_id) is not None:
                error = f"provider: {exc}"
                await self._journalled(
                    "reject", lambda: journal.reject(failed_id, error, usage=usage)
                )
            call_id = None

        try:
            if isinstance(reply, ProviderError):  # the account kept the batch from answering
                raise CallError("account", str(reply))
            if reply is None:
                try:
                    reply = await self._complete(role_name, role, request, send, opened, failed)
                except CallError as exc:
                    charged = exc.usage  # the last attempt's charge; a failure, not a reply
                    raise
            if call_id is not None:
                reply.usage.source_call_id = call_id
            if journal and (recorded := call_id) is not None and not in_batch:
                usage = reply.usage
                await self._journalled("record", lambda: journal.record(recorded, usage))
            log.info("inference role=%s usage=%s", role_name, reply.usage.model_dump_json())
            if reply.stop == Stop.REFUSED:
                log.warning(
                    "role=%s model=%s paper=%s refused: %s",
                    role_name,
                    role.label,
                    paper_id,
                    reply.refusal,
                )
                raise CallError("refused", reply.refusal, reply.usage)
            if reply.stop == Stop.TRUNCATED:
                raise CallError("truncated", usage=reply.usage)
            value = _validate(request, reply)
        except CallError as exc:
            exc.model = role.label
            # No cost is invented for transport failures. A refusal keeps its category, so
            # `error LIKE 'refused%'` finds them all. A call never sent (the ceiling did not
            # admit it) or one its batch answered with an error has no row of its own to settle,
            # and a batch's refusal or truncation is settled on its row by its batcher.
            settled = in_batch and exc.kind in ("refused", "truncated")
            if journal and (rejected := call_id) is not None and not settled:
                answered = self.debug and isinstance(reply, Reply)
                kept = _without_nul(reply.raw or reply.text) if answered else None
                # A normal call's account error is observed with it; a batch's by its batcher.
                normal = exc.kind == "account" and not isinstance(reply, ProviderError)
                error = str(exc)
                await self._journalled(
                    "reject",
                    lambda: journal.reject(
                        rejected,
                        error,
                        kept,
                        account=role.provider if normal else None,
                        usage=charged,
                    ),
                )
            raise
        if journal and (accepted := call_id) is not None:
            output = value.model_dump(mode="json")
            await self._journalled("accept", lambda: journal.accept(accepted, output))
        return Answer(value, reply.usage, role.label)

    async def _journalled(self, what: str, write: Callable[[], Awaitable[None]]) -> None:
        """A journal write once the provider has answered, tried again while the database is
        briefly away, the answer kept here meanwhile (`llm.batches.journalled`). It runs to its
        end in a task of its own, outside the item's context (its units are the gate's
        bookkeeping): the item's cancellation (its lease lost, `serve` stopping), however many
        times it comes, waits for it, so a charge the provider made is not lost with the item,
        and is raised once it has ended."""
        task = asyncio.create_task(
            journalled(what, write, self.gate.journal_delays), context=journal_context()
        )
        cancelled: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if task.cancelled():  # the write's own (the loop closing), not the item's
                    raise
                cancelled = cancelled or exc  # its message, why the item stopped, kept
            except Exception:
                break  # the write's failure, raised below
        if cancelled is not None:
            if (exc := task.exception()) is not None:
                log.error("journal: %s failed as its call was cancelled: %r", what, exc)
            raise cancelled
        task.result()

    def _call(
        self,
        role_name: str,
        role: RoleConfig,
        key: str,
        paper_id: str | None,
        reserved: float | None = None,
    ) -> CallStart:
        """A send's journal row, with its run and work item, configured model and effort."""
        assert self.journal is not None and self.journal.run_id is not None, "a run's journal"
        work = current_work()
        return CallStart(
            run_id=self.journal.run_id,
            work_id=work.item.id if work else None,
            operation=role_name,
            model=role.model,
            key=key,
            paper_id=paper_id,
            via=role.provider,
            effort=role.effort,
            reserved=reserved,
        )

    async def _start(
        self,
        role_name: str,
        role: RoleConfig,
        key: str,
        paper_id: str | None,
        reserved: float | None,
    ) -> int | None:
        """A send's journal row, before any reply."""
        if not self.journal:
            return None
        call = self._call(role_name, role, key, paper_id, reserved)
        return await self.journal.start(call)

    def _batchable(self, role: RoleConfig, send: Callable[..., Awaitable[Reply]] | None) -> bool:
        """Whether a batch can hold the call: a chat call of a journal that observes (an
        evaluation's never batches), on a provider that batches. A fallback is batched as the
        role's model is."""
        journal = self.journal
        if send is not None or journal is None or not journal.observes:
            return False
        return isinstance(self.providers.get(role.provider), BatchProvider)

    async def _batched(
        self,
        role_name: str,
        role: RoleConfig,
        key: str,
        request: Request,
        paper_id: str | None,
        flight: Flight | None,
        found: Found,
    ) -> tuple[int | None, Answered, bool]:
        """A batch's reply and the journal row it was answered on (its batcher settled the
        row's charge, and its refusal or truncation), or the account error a batch gave the
        call; (None, None) to send it as a normal call, on rows of its own; and whether it
        waited on a batch it found, whose answer may have been saved meanwhile. A decision with
        no wait on what the lookup `found`: a refusal or truncation a batch gave this item's
        attempt before is consumed, as that reply again; else a batch not yet settled that
        holds the key is waited on, on its row (`_chosen`). It waits as the call's deadline
        says: until the batch ends, as the batch's own deadline says; a call with no deadline
        looks once, then goes as a normal call. Else, under a deadline ahead, the call goes in
        that deadline's batches. `flight` is told where it waits."""
        if (stop := found.stop) is not None:
            return stop["id"], _of_role(_stopped(stop), role), False
        deadline = context.current().deadline
        if (chosen := self._chosen(found.batches, role.provider, deadline)) is not None:
            batch, row = chosen
            if flight is not None:
                flight.move(batch)
            wanted = flight.wanted if flight is not None else None
            with provider_wait(lambda: batch.deadline):
                reply = await joined(batch, key, row["id"], once=deadline is None, wanted=wanted)
            if reply is None and deadline is None and flight is not None and flight.left:
                # Its starter left during the look: no one pays for a normal call after it.
                reply = await joined(batch, key, row["id"], once=False, wanted=wanted)
            return self._reply(reply, role, attached=True)
        if (until := self.batching_until()) and (
            batcher := self.gate.batcher(role.provider, until)
        ):
            start = self._call(role_name, role, key, paper_id)
            if flight is None:
                with provider_wait(lambda: until):
                    reply = await batcher.ask(key, role, request, start)
                return self._reply(reply, role, attached=False)
            reply = await batcher.ask(key, role, request, start, flight.move, flight.wanted)
            return self._reply(reply, role, attached=False)
        return None, None, False

    def _chosen(
        self, rows: list[dict[str, Any]], provider: str, deadline: datetime | None
    ) -> tuple[Batch, dict[str, Any]] | None:
        """Of the rows a request has in batches not yet settled (newest first), the batch to
        wait on and the row it waits on: one this gate follows; else one no live claim sent,
        adopted (`Batcher.adopt`, by this deadline's batcher, ahead or past, `NO_DEADLINE`
        without one; in the gate's map at once). A live claim's batch that this gate does not
        follow is left to that claim, and the next row looked at: a newer row of a crashed
        process's batch, its lease still live, does not hide an older one this call can use.
        None: no batch to wait on."""
        for row in rows:
            if (batch := self.gate.batches.get(row["batch"])) is not None:
                return batch, row
        for row in rows:
            if row["live"]:
                continue
            if (adopter := self.gate.batcher(provider, deadline or NO_DEADLINE)) is not None:
                found = deadline or self.gate.now()
                return adopter.adopt(row["batch"], row["batch_id"], found), row
        return None

    @staticmethod
    def _reply(
        reply: Answered, role: RoleConfig, *, attached: bool
    ) -> tuple[int | None, Answered, bool]:
        if not isinstance(reply, Reply):
            return None, reply, attached
        return reply.usage.source_call_id, _of_role(reply, role), attached


def _me() -> int | None:
    """The work item this task serves, if any: whose refusals and truncations a lookup finds."""
    work = current_work()
    return work.item.id if work else None


def _recorded_usage(record: dict[str, Any]) -> Usage:
    """An older writer may have trusted labels from the provider. Keep the accounting."""
    from litwatch.llm._sdk import label, service_tier  # noqa: PLC0415
    from litwatch.llm.openrouter import PROVIDER  # noqa: PLC0415

    return Usage.model_validate(
        record
        | {
            "generation_id": label(
                record.get("generation_id"), r"(?:msg_|resp_|gen-)[a-zA-Z0-9_-]+"
            ),
            "provider": label(record.get("provider"), PROVIDER),
            "service_tier": service_tier(record.get("service_tier")),
        }
    )


def _first_saved(
    found: Mapping[str, Found], keyed: list[tuple[RoleConfig, str]], request: Request
) -> Answer[Any] | None:
    """The validated answer of an identical earlier call to the first model of `keyed` (each
    with its request key) that has one in `found`, at no cost, on its row."""
    for role, key in keyed:
        if (saved := found.get(key)) is None or (hit := saved.cached) is None:
            continue
        original = _recorded_usage(hit["usage"])
        usage = original.model_copy(
            update={
                "cost": 0.0,
                "reused": True,
                "original_cost": original.cost,
                "source_call_id": hit["id"],
            }
        )
        return Answer(request.output.model_validate(hit["output"]), usage, role.label)
    return None


def _stopped(row: dict[str, Any]) -> Reply:
    """The refusal or truncation a batch gave the call on `row`, given again at no cost, on
    that row."""
    original = _recorded_usage(row["usage"])
    usage = original.model_copy(
        update={
            "cost": 0.0,
            "reused": True,
            "original_cost": original.cost,
            "source_call_id": row["id"],
        }
    )
    error: str = row["error"]
    if error.startswith("refused"):
        return Reply("", Stop.REFUSED, usage, refusal=error.partition(": ")[2] or None)
    return Reply("", Stop.TRUNCATED, usage)


def _shared[T: BaseModel](answer: Answer[T]) -> Answer[T]:
    """A flight's answer as a call that waited on it is given it, as a reused one is: at no
    cost, on the flight's row (`source_call_id`)."""
    usage = answer.usage
    original = usage.original_cost if usage.reused else usage.cost
    update = {"cost": 0.0, "reused": True, "original_cost": original}
    return Answer(answer.value.model_copy(deep=True), usage.model_copy(update=update), answer.model)


def _logged(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.error("model gate: recovering stopped: %r", exc)


def _max_output(role: RoleConfig, request: Request) -> int:
    """The most output tokens a call can be billed: its cap, or Anthropic's default one (a route
    without a default is given its cap by `Gateway._limits`, or bills no output)."""
    return request.max_output_tokens or role.max_output_tokens or DEFAULT_MAX_TOKENS


def _of_role(reply: Reply, role: RoleConfig) -> Reply:
    """A batch's reply as the role asked it: its model as configured and its effort, which the
    reply does not know."""
    reply.usage.model, reply.usage.effort = role.model, role.effort
    return reply


def _failure_usage(exc: ProviderError, role: RoleConfig) -> Usage | None:
    """What a failed attempt was charged: the usage it carries; nothing, for one the provider
    rejected (a 4xx); None when unknown (a timeout, a lost connection, a 5xx)."""
    if exc.usage is not None:
        return exc.usage
    if exc.timeout or exc.unanswered:
        return None
    return Usage(model=role.model, via=role.provider, effort=role.effort, cost=0.0)


# Each provider's key, read with `secret` (the variable or its `_FILE`).
KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
}


def build(models: Models, journal: GateJournal | None = None, *, debug: bool = False) -> ModelGate:
    """A Model gate over the providers that have credentials in the environment."""
    from litwatch.llm.anthropic import AnthropicProvider  # noqa: PLC0415
    from litwatch.llm.openai import OpenAIProvider  # noqa: PLC0415
    from litwatch.llm.openrouter import OpenRouterProvider  # noqa: PLC0415

    kinds = {
        "anthropic": AnthropicProvider,
        "openrouter": OpenRouterProvider,
        "openai": OpenAIProvider,
    }
    providers: dict[str, Provider] = {
        name: kinds[name](key) for name, variable in KEYS.items() if (key := secret(variable))
    }
    return ModelGate(models, providers, journal, debug=debug)

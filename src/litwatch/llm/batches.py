"""Batches inside the Model gate (docs/specs/v1/models.md, batches): Anthropic's Message
Batches, OpenAI's Batch API. The gate keeps a `Batcher` per provider and deadline, shared by
every item whose calls have that deadline. It holds the calls it is handed until none has joined
for a while, sends them as one batch (one per model, for a provider whose batches hold one),
and follows each batch it sends or is handed (a dead run's) in a task of its own to its
settlement, which answers each call waiting on it with its reply, or with the account error the
provider gave the request instead, which is never asked again; one batch's failure fails only
the calls waiting on it. A call it cannot answer from a batch (the
deadline passed, the batch did not answer it, the provider failed) gets None, and the gateway
sends it as a normal call, on rows of its own.

A batch's calls' rows open together, as the batch is about to be created; its outcome is
settled once, in one journal transaction with the totals of the runs it reached, and its calls
answered once that has committed (`CallJournal.settle_batch`): each request's charge, its
refusal or truncation, its failure, and what the batch did not answer.
The call is given its row's id with its reply (`Usage.source_call_id`), on which it saves only
its output or why that could not be used. A batch given up on while still open (the drain ran
out, the gate closed) may still answer: its rows are left for the next process to account for
(`ModelGate.recover`). The batcher's tasks serve many items, so they run outside any item's
context, and the journal's units under the gate's own attribution.

Every batch followed in the process is in one map by its identity (`Batch`, the Model gate's
`batches`), shared by every batcher, from its rows' opening (or its adoption) to its end, with
its requests' futures by key; nothing of it is kept after. A batch found on its rows and not
followed is adopted (`Batcher.adopt`), which reads its rows first: one settled as may have been
made is not followed again, as its reply would go on no row.

A batch is known by its id, or before it has one by the reference its provider staged
(`STAGED`), on its rows: a submission whose outcome is unknown (a timeout, a lost connection, a
5xx), and a dead run's staged rows alike, are looked for at once, for a while from when the
batch was first known so (`FIND_SECONDS`), by a provider that can find one. Found, the batch's
id goes on its rows before it is polled; not found, its calls go as normal calls, at the risk of
paying for both. A submission the provider rejected (any other error) made no batch, and
charged nothing."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from litwatch.config import RoleConfig
from litwatch.core.budget import MAY_HAVE_BEEN_MADE, CallOutcome, CallStart
from litwatch.gates.work import retryable
from litwatch.llm.types import ProviderError, Reply, Request, Stop, Usage

log = logging.getLogger(__name__)

QUIET_SECONDS = 10.0  # a batch goes out once no call has joined it for this long
MAX_REQUESTS = 10_000  # or once it holds this many (Anthropic allows 100,000, OpenAI 50,000)
MAX_BYTES = 200_000_000  # or this much (Anthropic allows 256 MB, OpenAI a 200 MB file)
POLL_SECONDS = 60.0
OPERATION_SECONDS = 600.0  # a submission, status, cancel or results read, as a whole
DRAIN = timedelta(minutes=30)  # how long cancelled batches are waited for after the deadline
# How long a batch known by its staged reference is looked for, lookups and the waits between
# them (`FIND_DELAYS`) all inside: a batch shows in its provider's list within seconds, so two
# minutes cover a slow one, while its calls wait no longer than a submission may take
# (`OPERATION_SECONDS`).
FIND_SECONDS = 120.0
FIND_DELAYS = (5.0, 15.0, 30.0, 60.0)
# The waits before a batch's journal write is tried again, the database briefly away.
JOURNAL_DELAYS = (1.0, 5.0, 20.0, 60.0)
NOT_ANSWERED = "the batch did not answer it"
STAGED = "staged:"  # a batch known by the reference its provider staged, as its rows name it
# What a request was charged that its provider did not bill: merged into its row's own usage,
# which keeps its model (`CallJournal`).
UNBILLED = Usage(model="", cost=0.0)

# What a batch gives a request: its reply; a provider error, the account's or one the provider
# billed (its `usage`); or None (not answered). A call is given a reply, an account error or None.
type Answered = Reply | ProviderError | None
# Told just before the provider creates the batch, with the reference it can be found by if it
# has one (`BatchProvider.submit`); it raises when the batch must not be created.
type Staged = Callable[[str | None], Awaitable[None]]


@runtime_checkable
class BatchProvider(Protocol):
    """A provider that batches (`anthropic.AnthropicProvider`, `openai.OpenAIProvider`).
    `custom_id` is the request key. `one_model`: each batch holds one model's requests only.
    `submit` gives the batch's id, calling `staged` just before it creates the batch, with a
    reference `find` can find it by, if any; it raises `unanswered` (or `timeout`) when the
    creation's outcome is unknown. `find` gives the id of the batch made with a reference, or
    None when it finds none (yet); a provider that cannot find one has `find = None`."""

    name: str
    one_model: bool
    find: Callable[[str | None], Coroutine[None, None, str | None]] | None

    async def submit(
        self, requests: list[tuple[str, RoleConfig, Request]], staged: Staged
    ) -> str: ...
    async def status(self, batch_id: str) -> str: ...  # in_progress, canceling, ended or gone
    async def cancel(self, batch_id: str) -> None: ...
    async def results(self, batch_id: str) -> dict[str, Answered]: ...


class BatchJournal(Protocol):
    """Where a batch's calls are opened and settled (`store.calls.CallJournal`, the gate's)."""

    async def start_many(
        self,
        calls: list[CallStart],
        batch_id: str | None = None,
        opened: Callable[[list[int]], None] | None = None,
    ) -> list[int]: ...
    async def batched(self, call_ids: list[int], batch_id: str, provider: str) -> None: ...
    async def settle_batch(
        self, batch_id: str, answers: dict[str, CallOutcome], *, rest: str | None = None
    ) -> None: ...
    async def adopted(self, reference: str, batch_id: str) -> None: ...
    async def batch_rows(self, batch: int) -> dict[str, Any]: ...
    async def unsent(
        self, call_ids: list[int], outcome: CallOutcome, *, account: str | None = None
    ) -> None: ...
    async def account_error(self, provider: str, error: str) -> None: ...


_EXPIRED = "provider: the batch was not made: its deadline passed"
_UNWANTED = "provider: the batch was not made: no call waits on it"
_GONE = "the batch is gone"


class _NotMadeError(Exception):
    """The batch is not created (`_EXPIRED`, `_UNWANTED`): its calls go as normal calls, its
    rows, if opened, settled unbilled with that."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def _unknown(exc: BaseException) -> bool:
    """Whether a submission that failed may still have made its batch: it timed out (ours or
    the provider's) or its reply was lost, not refused by the provider."""
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, ProviderError) and not exc.account and (exc.unanswered or exc.timeout)


def _given(answer: Answered) -> Answered:
    """What a call is given of a request's answer: a reply, an account error, else None."""
    if isinstance(answer, ProviderError) and not answer.account:
        return None
    return answer


def _outcome(answer: Answered, debug: bool = False) -> CallOutcome:
    """How a request's answer settles its row: a reply's charge, with its refusal or truncation,
    which need no validating (in `debug` mode, with its text); a failure, with what it was
    billed (an account error and a request the batch named and did not answer were billed
    nothing); its charge unknown otherwise."""
    if isinstance(answer, Reply):
        error = None
        if answer.stop == Stop.REFUSED:
            error = f"refused: {answer.refusal}" if answer.refusal else "refused"
        elif answer.stop == Stop.TRUNCATED:
            error = "truncated"
        kept = (answer.raw or answer.text) if debug and error else None
        return CallOutcome(usage=answer.usage, error=error, replied=True, reply=kept)
    if isinstance(answer, ProviderError):
        usage = answer.usage or (UNBILLED if answer.account else None)
        return CallOutcome(
            usage=usage, error=f"{'account' if answer.account else 'provider'}: {answer}"
        )
    return CallOutcome(usage=UNBILLED, error=f"provider: {NOT_ANSWERED}")


def _size(request: Request) -> int:
    """About what a request adds to a batch: its texts and schema as JSON, in UTF-8 bytes, and
    the envelope."""
    parts = [request.system, request.user, request.output.model_json_schema()]
    return len(json.dumps(parts, ensure_ascii=False).encode()) + 1_000


@dataclass(eq=False)
class Held:
    """A request handed to a batcher, from then to its batch's creation: its future, the calls
    waiting on it, each as whether it still wants the answer (`askers`: a flight, whether it
    still has a caller), the batcher holding it (`holder`, which takes it out), and who is told
    of the batch it is taken into (`where`: its flight, as the batch's contents are fixed). The
    pre-create check: a batch none of whose requests is wanted is not made. A request is spared
    on its own only while held (its flight's starter leaving takes it out); once its batch's
    contents are fixed, it is sent with them whenever another of them is wanted."""

    key: str
    role: RoleConfig
    request: Request
    start: CallStart  # its row, opened as its batch is created
    size: int
    future: asyncio.Future[Answered]
    holder: Batcher
    where: Callable[[Held | Batch], None] | None = None
    askers: list[Callable[[], bool]] = field(default_factory=list)

    def wanted(self) -> bool:
        return any(asks() for asks in self.askers)


@dataclass(eq=False)
class Batch:
    """A batch followed in the process, by the batcher that sent or adopted it, in a task of
    its own, to its end. The futures awaiting its answers and the journal rows its requests are
    on, by request key; the requests it was made of while it is being made (`held`); its
    identity, its first call's id, which never changes from its rows' opening on
    (`store.calls.CallJournal.in_batch`), and the name it goes by now (its staged reference,
    then its provider's id). Its `deadline`, at which it is cancelled and from which its drain
    runs: its sender's, or for one adopted, its adopter's. A call without a deadline waits on its
    next look (`lookers`), which it wakes it for (`woken`), and is given None when that look does
    not end it, at once while it is being created (`sending`)."""

    deadline: datetime
    waiting: dict[str, asyncio.Future[Answered]] = field(default_factory=dict)
    rows: dict[str, int] = field(default_factory=dict)
    held: dict[str, Held] = field(default_factory=dict)
    identity: int | None = None
    name: str | None = None
    lookers: list[asyncio.Future[None]] = field(default_factory=list)
    woken: asyncio.Event = field(default_factory=asyncio.Event)
    sending: bool = False
    # Its creation asked for (past the pre-create check): from then it may be made.
    creating: bool = False
    cancelled: bool = False
    # Known by its staged reference: when looking for it ends (monotonic), from when its
    # creation's outcome was known to be unknown, or its rows were read here.
    find_until: float | None = None

    def lookable(self) -> bool:
        """Whether a look can end it: it is made, or looked for, not being created."""
        return self.identity is not None and not self.sending


async def joined(
    batch: Batch,
    key: str,
    call_id: int,
    *,
    once: bool,
    wanted: Callable[[], bool] | None = None,
) -> Answered:
    """What `batch` gives the request `key`, on its row `call_id`: awaited until the batch ends
    (as its own deadline says), or, `once`, until its next look; None when that look does not end
    it, at once while it is being created. While the batch is being made, the request counts as
    wanted as `wanted` says. The answer survives its caller's cancellation."""
    if once and not batch.lookable():
        return None
    if (future := batch.waiting.get(key)) is None:
        future = batch.waiting[key] = asyncio.get_running_loop().create_future()
    batch.rows[key] = call_id
    answer = _wanted(batch.held.get(key), asyncio.shield(future), wanted=wanted)
    return await (_once(batch, answer) if once else answer)


async def looked[T](at: Held | Batch, answer: Awaitable[T]) -> T | None:
    """`answer` if the next look of the batch `at` ends it; None when it does not, at once when
    no look can end it (a request held, or a batch being made). For a call without a deadline
    that waits on another's request."""
    if isinstance(at, Held) or not at.lookable():
        return None
    return await _once(at, answer)


async def _wanted(
    held: Held | None,
    answer: Awaitable[Answered],
    gone: Callable[[Held], object] | None = None,
    *,
    wanted: Callable[[], bool] | None = None,
) -> Answered:
    """`answer`, awaited by a call that waits on `held`'s request while it is made, which counts
    as wanted while `wanted` says so (always, by default): the last to stop waiting tells
    `gone`."""
    asks = wanted or _always
    if held is not None:
        held.askers.append(asks)
    try:
        return await answer
    finally:
        if held is not None:
            held.askers.remove(asks)
            if not held.askers and gone is not None:
                gone(held)


def _always() -> bool:
    return True


async def _once[T](batch: Batch, answer: Awaitable[T]) -> T | None:
    """`answer` if `batch`'s next look, which it is woken for, ends it; else None. The batch's
    task goes on as it would have: its answer still settles the row."""
    looked = asyncio.get_running_loop().create_future()
    batch.lookers.append(looked)
    batch.woken.set()
    answering = asyncio.ensure_future(answer)
    try:
        await asyncio.wait({answering, looked}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        answering.cancel()
        raise
    finally:
        looked.cancel()
    if answering.done():
        return answering.result()
    answering.cancel()
    return None


class Batcher:
    """One provider's batches until `deadline` (UTC), for every call with that deadline: one
    task collects the calls handed to it, and each batch it sends, or adopts, is owned by a task
    of its own (`_supervised`) through its end, so no batch's lookups, reads or failures hold up
    or fail another's. The batches followed are in `batches`, by identity, a map the Model gate
    shares among its batchers, so a call that finds one by either of its names waits on its one
    task. Each batch keeps its own deadline (`Batch.deadline`), this batcher's for those it
    sends. A journal write after the provider has answered is tried again while the database is
    briefly away (`JOURNAL_DELAYS`), the answer kept. In `debug` mode a batched refusal's or
    truncation's text is kept on its row."""

    def __init__(
        self,
        provider: BatchProvider,
        journal: BatchJournal | None,
        deadline: datetime,
        *,
        batches: dict[int, Batch] | None = None,
        quiet: float = QUIET_SECONDS,
        poll: float = POLL_SECONDS,
        max_requests: int = MAX_REQUESTS,
        max_bytes: int = MAX_BYTES,
        drain: timedelta = DRAIN,
        find_seconds: float = FIND_SECONDS,
        find_delays: tuple[float, ...] = FIND_DELAYS,
        operation: float = OPERATION_SECONDS,
        journal_delays: tuple[float, ...] = JOURNAL_DELAYS,
        debug: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.provider, self.journal, self.deadline = provider, journal, deadline
        self.batches = {} if batches is None else batches
        self.quiet, self.poll, self.drain, self.now = quiet, poll, drain, now
        self.max_requests, self.max_bytes, self.operation = max_requests, max_bytes, operation
        self.find_seconds, self.find_delays, self.debug = find_seconds, find_delays, debug
        self.journal_delays = journal_delays
        self._held: dict[str, Held] = {}  # in the order they joined
        self._tasks: dict[asyncio.Task[None], Batch] = {}  # each batch's, to its end
        self._joined = 0.0  # when the last call joined the held ones (monotonic)
        self._flusher: asyncio.Task[None] | None = None

    def open(self) -> bool:
        return self.now() < self.deadline

    def idle(self) -> bool:
        """Whether it holds, follows and runs nothing, past its deadline's drain: done for
        good."""
        collecting = self._flusher is not None and not self._flusher.done()
        late = self.now() >= self.deadline + self.drain
        return late and not (self._held or self._tasks or collecting)

    async def ask(
        self,
        key: str,
        role: RoleConfig,
        request: Request,
        start: CallStart,
        where: Callable[[Held | Batch], None] | None = None,
        wanted: Callable[[], bool] | None = None,
    ) -> Answered:
        """The reply from a batch, its account error, or None: send it as a normal call. Its
        journal row opens as `start` says as its batch is sent. `where` is told where the
        request waits, before any wait, and again, with no wait between, as a batch takes it
        (`_take`). A request every call stopped waiting on while it was
        held is not sent, and one counts as wanted while its batch is made as `wanted` says
        (its flight: while it has a caller)."""
        if not self.open():
            return None
        future = asyncio.get_running_loop().create_future()
        held = Held(key, role, request, start, _size(request), future, self, where)
        self._held[key] = held
        self._joined = time.monotonic()
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.create_task(
                self._flush_when_quiet(), context=contextvars.Context()
            )
            self._flusher.add_done_callback(self._collecting_ended)
        if where is not None:
            where(held)
        return await _wanted(held, asyncio.shield(future), self.unhold, wanted=wanted)

    def unhold(self, held: Held) -> bool:
        """`held` taken out, never sent, if it is still held (not yet taken into a batch): whether
        it was. At once, so no batch takes it meanwhile."""
        if self._held.get(held.key) is not held:
            return False
        del self._held[held.key]
        held.future.cancel()
        return True

    def adopt(self, identity: int, name: str, deadline: datetime) -> Batch:
        """Follow the batch of identity `identity`, going by `name` as its row was read, found
        on its rows and followed by no one here (a dead run's, or one whose task here ended),
        under `deadline`, in a task of its own from now (`_adopted`): in `batches` at once, so a
        call that finds it meanwhile waits on it."""
        batch = Batch(deadline=deadline, identity=identity, name=name)
        self.batches[identity] = batch
        self._supervised(batch, self._adopted(batch))
        return batch

    async def _adopted(self, batch: Batch) -> None:
        """An adopted batch's task: its rows are read first, before any provider request. One
        settled as may have been made is not followed, its calls given None (a normal call), as
        its reply would go on no row. Else it is followed by the name its rows have now, by its
        id when it has one since it was read, not looked for by the reference read before (its
        task here may have found and settled it meanwhile, and a lookup may miss it); known still
        by its staged reference, it is looked for from then, for the whole window."""
        if (journal := self.journal) is not None and (identity := batch.identity) is not None:
            rows = await self._journalled("batch rows", lambda: journal.batch_rows(identity))
            if rows["batch_id"] is None or rows["given_up"]:
                log.info("batch %s was given up on; not followed again", batch.name)
                self._answer(batch, {})
                return
            batch.name = rows["batch_id"]
        if batch.name is not None and batch.name.startswith(STAGED):
            batch.find_until = time.monotonic() + self.find_seconds
        await self._follow(batch)

    async def settle(self) -> None:
        """Wait until every batch is read, or given up on after the deadline's drain; one that
        failed has failed the calls waiting on it."""
        while self._tasks:  # and those followed meanwhile
            await asyncio.wait(set(self._tasks))

    async def close(self) -> None:
        """Stop collecting and following; whatever still waits is sent as normal calls."""
        tasks = [t for t in (self._flusher, *self._tasks) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        held, self._held = self._held, {}
        for h in held.values():
            _resolve(h.future, None)

    def _supervised(self, batch: Batch, work: Coroutine[None, None, None]) -> None:
        """The task that owns `batch` to its end, when it leaves `batches`. Its failure (the
        journal's, past its retries) fails the calls waiting on that batch, and on no other,
        rather than leaving them waiting for good; cancelled (the gate closing), they go as
        normal calls. It serves every item with this deadline, so it runs in a context of its
        own, outside the item whose call started it."""

        def ended(task: asyncio.Task[None]) -> None:
            self._tasks.pop(task, None)
            self._let_go(batch)
            exc = None if task.cancelled() else task.exception()
            if exc is not None:
                log.error("batch %s stopped: %r", batch.name or "unmade", exc)
            for future in batch.waiting.values():
                if exc is None:
                    _resolve(future, None)
                elif not future.done():
                    future.set_exception(exc)

        task = asyncio.create_task(work, context=contextvars.Context())
        self._tasks[task] = batch
        task.add_done_callback(ended)

    def _collecting_ended(self, task: asyncio.Task[None]) -> None:
        """The collector failed (it only takes and hands out batches): the calls it still held
        are sent as normal calls."""
        if task.cancelled() or task.exception() is None:
            return
        log.error("batch collecting stopped: %r", task.exception())
        held, self._held = self._held, {}
        for h in held.values():
            _resolve(h.future, None)

    def _let_go(self, batch: Batch) -> None:
        """`batch` has ended: a call that finds its rows after adopts it again."""
        if batch.identity is not None and self.batches.get(batch.identity) is batch:
            del self.batches[batch.identity]

    def _answer(self, batch: Batch, replies: Mapping[str, Answered]) -> None:
        """Let `batch` go and give each call waiting on it what it is given of its answer, on
        its row (`source_call_id`); None (a normal call) for a request `replies` lacks. Called
        once its settlement has committed, with no wait between the two, so a call that finds
        its rows after adopts it again."""
        self._let_go(batch)
        for key, future in batch.waiting.items():
            reply = replies.get(key)
            if isinstance(reply, Reply) and key in batch.rows:
                reply.usage.source_call_id = batch.rows[key]
            _resolve(future, _given(reply))

    @staticmethod
    def _looked(batch: Batch) -> None:
        """A look that did not end `batch`: the calls that look once are let go."""
        lookers, batch.lookers = batch.lookers, []
        for looked in lookers:
            if not looked.done():
                looked.set_result(None)

    async def _journalled[T](self, what: str, write: Callable[[], Awaitable[T]]) -> T:
        return await journalled(what, write, self.journal_delays)

    # -- collecting ----------------------------------------------------------------------------

    def _full(self) -> bool:
        return (
            len(self._held) >= self.max_requests
            or sum(h.size for h in self._held.values()) >= self.max_bytes
        )

    async def _flush_when_quiet(self) -> None:
        while self._held:
            left = self._joined + self.quiet - time.monotonic()
            if left > 0 and not self._full() and self.open():
                await asyncio.sleep(min(left, 1.0))
                continue
            held = self._take()
            batch = Batch(
                self.deadline,
                waiting={h.key: h.future for h in held},
                held={h.key: h for h in held},
            )
            for h in held:  # no wait since `_take`: the batch owns them from now
                if h.where is not None:
                    h.where(batch)
            self._supervised(batch, self._sent(batch, held))

    def _take(self) -> list[Held]:
        """The next batch, taken from the held calls in order: within both ceilings, of one call
        at least, and of the first call's model where a batch holds one model only."""
        first = next(iter(self._held.values())).role.model
        take: list[Held] = []
        size = 0
        for h in self._held.values():
            if self.provider.one_model and h.role.model != first:
                continue
            if len(take) == self.max_requests or (take and size + h.size > self.max_bytes):
                break
            take.append(h)
            size += h.size
        for h in take:
            del self._held[h.key]
        return take

    # -- a batch, from its creation to its settlement --------------------------------------------

    async def _sent(self, batch: Batch, held: list[Held]) -> None:
        """`batch`'s task from its creation: made of `held`, or, when its creation's outcome is
        unknown, looked for from then; then followed to its settlement (`_follow`). Its rows
        open together just before it is made, and it is in `batches` by its identity before
        they are committed, so a call that reads them waits on it, and from then until the
        provider has answered its creation it is being sent (`sending`). It is not made past
        its deadline, nor once none of its requests is wanted (`Held.wanted`)."""
        rows: list[int] = []
        handle: str | None = None  # the batch's staged reference, as its rows name it

        def opened(ids: list[int]) -> None:
            """Its rows inserted, not yet committed: it is in `batches` by its identity."""
            batch.rows = dict(zip((h.key for h in held), ids, strict=True))
            batch.identity, batch.name, batch.sending = min(ids), handle, True
            self.batches[batch.identity] = batch

        def made() -> None:
            if not self.open():
                raise _NotMadeError(_EXPIRED)
            if not any(h.wanted() for h in held):
                raise _NotMadeError(_UNWANTED)

        async def staged(reference: str | None) -> None:
            """Just before the batch is created: past the deadline, or wanted by no call, it is
            not; else its calls' rows are opened, together, naming its reference, and both looked
            at again, as opening them takes time."""
            nonlocal handle
            made()
            handle = None if reference is None else STAGED + reference
            if self.journal:
                try:
                    rows[:] = await self.journal.start_many([h.start for h in held], handle, opened)
                except BaseException:  # not opened: no call can find it
                    self._let_go(batch)
                    raise
            batch.name = handle
            try:
                made()
            except _NotMadeError as exc:
                await self._unsent(rows, CallOutcome(usage=UNBILLED, error=exc.why))
                raise
            batch.creating = True

        requests = [(h.key, h.role, h.request) for h in held]
        try:
            if not self.open():
                raise _NotMadeError(_EXPIRED)
            try:
                batch_id = await self._bounded(self.provider.submit(requests, staged))
            finally:
                batch.sending = False
        except _NotMadeError as exc:
            if exc.why == _UNWANTED:
                log.info("a batch of %d calls was not made: no call waits on it", len(held))
            self._answer(batch, {})
            return
        except Exception as exc:
            unknown = batch.creating and _unknown(exc)
            if not (unknown and handle and self.provider.find):
                await self._not_sent(batch, rows, handle, exc, unknown=unknown)
                return
            log.warning("batch %s may have been made (%s); looking for it", handle, exc)
            batch.find_until = time.monotonic() + self.find_seconds
            await self._follow(batch)
            return
        log.info("batch %s sent with %d calls", batch_id, len(held))
        batch.name = batch_id
        if (journal := self.journal) is not None:
            provider = held[0].role.provider
            await self._journalled("batched", lambda: journal.batched(rows, batch_id, provider))
        await self._follow(batch)

    async def _unsent(
        self, rows: list[int], outcome: CallOutcome, account: str | None = None
    ) -> None:
        if (journal := self.journal) and rows:
            await self._journalled("unsent", lambda: journal.unsent(rows, outcome, account=account))

    async def _account_error(self, exc: ProviderError) -> None:
        if (journal := self.journal) is not None:
            error = f"account: {exc}"
            await self._journalled(
                "account error", lambda: journal.account_error(self.provider.name, error)
            )

    async def _not_sent(
        self,
        batch: Batch,
        rows: list[int],
        handle: str | None,
        exc: Exception,
        *,
        unknown: bool,
    ) -> None:
        """A submission that failed and made no batch, or (`unknown`) may have made one that
        cannot be found: its calls' rows settled (charged nothing, or an unknown charge for one
        that may have been made), the calls given the account's error or None (a normal call)."""
        identity = handle or f"of {next(iter(batch.waiting))[:12]}…"
        account = exc if isinstance(exc, ProviderError) and exc.account else None
        if account is not None:  # never asked again
            calls = len(batch.waiting)
            log.error("a batch of %d calls was refused for the account: %s", calls, exc)
            outcome = CallOutcome(usage=UNBILLED, error=f"account: {exc}")
            if self.journal and rows:  # observed with the rows it settles
                await self._unsent(rows, outcome, self.provider.name)
            else:
                await self._account_error(account)
        elif unknown:
            log.warning(
                "batch %s may have been made and cannot be found; its %d calls go as normal "
                "calls, which may pay for them twice: %s",
                identity,
                len(batch.waiting),
                exc,
            )
            await self._unsent(rows, CallOutcome(error=f"{MAY_HAVE_BEEN_MADE}: {exc}"))
        else:
            log.warning("batch %s was not made; its calls go as normal calls: %r", identity, exc)
            outcome = CallOutcome(usage=UNBILLED, error=f"provider: the batch was not made: {exc}")
            await self._unsent(rows, outcome)
        self._answer(batch, dict.fromkeys(batch.waiting, account))

    async def _follow(self, batch: Batch) -> None:
        """Follow `batch` to its settlement: known by its staged reference, it is looked for
        first (`_adopt`); then looked at every `poll`, or at once for a call that looks once,
        until it ends, cancelled at its deadline, and given up on once its deadline's drain is
        over, looked at first."""
        assert batch.name is not None
        if batch.name.startswith(STAGED) and not await self._adopt(batch, batch.name):
            return
        while not await self._check(batch):
            self._looked(batch)
            if self.now() >= batch.deadline + self.drain:
                # Left open on its rows, for the next process to account for (`recover`).
                log.warning("batch %s still open after the deadline's drain", batch.name)
                self._answer(batch, {})
                return
            batch.woken.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(batch.woken.wait(), self.poll)

    async def _find(self, batch: Batch, reference: str, end: float) -> str | None:
        """The id of `batch`, made with `reference`, looked for until `end` (monotonic), lookups
        and the waits between them included; None when not found by then, at once for a
        provider that cannot find one. An account error is raised. Each lookup that does not
        find it is a look: a call that looks once is let go, and its wake (`woken`) brings a
        lookup of its own forward, the scheduled ones (`find_delays`) kept as they were."""
        if (find := self.provider.find) is None:
            return None
        delays = iter(self.find_delays)
        due = time.monotonic() + next(delays, 0.0)  # the next scheduled lookup
        while True:
            with contextlib.suppress(TimeoutError):
                wait = max(0.0, min(due, end) - time.monotonic())
                await asyncio.wait_for(batch.woken.wait(), wait)
            if (left := end - time.monotonic()) <= 0:
                break
            scheduled = time.monotonic() >= due
            try:
                if (batch_id := await asyncio.wait_for(find(reference), left)) is not None:
                    return batch_id
            except ProviderError as exc:
                if exc.account:
                    raise
                log.warning("looking for batch %s failed: %s", reference, exc)
            except TimeoutError:
                break
            self._looked(batch)
            batch.woken.clear()
            if scheduled:
                if (delay := next(delays, None)) is None:
                    break
                due = time.monotonic() + delay
        return None

    async def _adopt(self, batch: Batch, handle: str) -> bool:
        """Whether the batch known by its staged reference `handle` was found, its id then on
        its rows (it is in `batches` by its identity already, so a call that reads the id waits
        on this task) before it is polled by it; when not, it is done with: not found, its calls
        go as normal calls; an account error fails them, its rows left to recover."""
        assert batch.find_until is not None
        try:
            batch_id = await self._find(batch, handle.removeprefix(STAGED), batch.find_until)
        except ProviderError as exc:
            log.error("batch %s could not be looked for, for the account: %s", handle, exc)
            await self._account_error(exc)
            self._answer(batch, dict.fromkeys(batch.waiting, exc))
            return False
        journal = self.journal
        if batch_id is None:
            log.warning(
                "batch %s may have been made and was not found; its calls go as normal calls, "
                "which may pay for them twice",
                handle,
            )
            if journal is not None:
                await self._journalled(
                    "settle batch",
                    lambda: journal.settle_batch(handle, {}, rest=MAY_HAVE_BEEN_MADE),
                )
            self._answer(batch, {})
            return False
        log.warning("batch %s found as %s", handle, batch_id)
        batch.name = batch_id
        if journal is not None:  # before it is polled, so a run that dies meanwhile reads it
            await self._journalled("batch adopted", lambda: journal.adopted(handle, batch_id))
        return True

    async def _check(self, batch: Batch) -> bool:
        """Look at the batch once: True when it is done with, settled or failed on the account
        (its calls answered); False while it runs (cancelled at the deadline, as the clock
        stands once its status is read) or could not be read."""
        batch_id = batch.name
        assert batch_id is not None
        replies: dict[str, Answered] = {}
        try:
            status = await self._bounded(self.provider.status(batch_id))
            if status not in ("ended", "gone"):
                if self.now() >= batch.deadline and not batch.cancelled:
                    await self._bounded(self.provider.cancel(batch_id))
                    batch.cancelled = True
                    log.info("batch %s cancelled at the deadline", batch_id)
                return False
            if status == "ended":
                replies = await self._bounded(self.provider.results(batch_id))
        except Exception as exc:
            if not (isinstance(exc, ProviderError) and exc.account):
                log.exception("batch %s could not be read; trying again", batch_id)
                return False
            # Not read again by this task: its calls fail on the account, and the batch is left
            # open on its rows for a later run to account for. Seen here, once, whether or not
            # a call waits on it (a dead run's batch): the provider is failed for its account.
            log.error("batch %s could not be read for the account: %s", batch_id, exc)
            await self._account_error(exc)
            self._answer(batch, dict.fromkeys(batch.waiting, exc))
            return True
        if status == "gone":  # deleted, or another workspace's: it never answers
            log.warning("batch %s is gone from its provider", batch_id)
        if (journal := self.journal) is not None:  # accounted for once, before its calls
            # What the results named no answer for ends here; a batch gone answers nothing.
            rest = {"ended": f"provider: {NOT_ANSWERED}", "gone": f"provider: {_GONE}"}[status]
            outcomes = {key: _outcome(reply, self.debug) for key, reply in replies.items()}
            await self._journalled(
                "settle batch", lambda: journal.settle_batch(batch_id, outcomes, rest=rest)
            )
        self._answer(batch, replies)
        return True

    async def _bounded[T](self, operation: Coroutine[None, None, T]) -> T:
        """A provider operation, failing (as the provider's own errors do) past `operation`."""
        return await asyncio.wait_for(operation, self.operation)


def _resolve(future: asyncio.Future[Answered], reply: Answered) -> None:
    if not future.done():
        future.set_result(reply)


async def journalled[T](
    what: str, write: Callable[[], Awaitable[T]], delays: tuple[float, ...] = JOURNAL_DELAYS
) -> T:
    """A journal write made once the provider has answered, tried again after each of `delays`
    while the database is briefly away or the write lost a conflict, so the answer, which the
    caller keeps, is not lost with it."""
    for delay in (*delays, None):
        try:
            return await write()
        except Exception as exc:
            if delay is None or not retryable(exc):
                raise
            log.warning("journal: %s failed, trying again in %ss: %s", what, delay, exc)
        await asyncio.sleep(delay)
    raise AssertionError("unreachable")

"""Admission limits of the data plane.

Four limits exist: requests per minute, tokens per minute, concurrent
requests, and token quotas. The first three can be set on a key and on a
published model (shared by all its keys); quotas belong to keys.

A key may hold several quotas, one per window. ``5h`` is the window coding
plans use: it opens with the first call made after the last one closed and
closes five hours later, so its holder is told one time at which the whole
allowance is back. ``day``, ``week`` and ``month`` are UTC calendar periods.

Token usage is only known when a call ends, so token limits are settled
afterwards: the call that crosses a limit completes, and the next one is
refused. Calls whose usage is unknown do not count towards token limits.

Counters live in this process. Quotas survive restarts because they are
seeded from what the calls of the window added up to; the per-minute windows
simply start empty. Several gateway processes would each count on their own.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from api.model_gateway import errors
from api.model_gateway.errors import GatewayError

# Shortest first: the order they are shown and checked in.
QUOTA_WINDOWS = ("5h", "day", "week", "month")
# Windows that open with a call instead of with the calendar, and how long they stay open.
ROLLING_WINDOWS = {"5h": timedelta(hours=5)}
# How long a window lasts at most, for those who order and label them.
WINDOW_MINUTES = {"5h": 300, "day": 1440, "week": 10080, "month": 44640}


@dataclass(frozen=True, slots=True)
class Limits:
    """Per-minute rates and concurrency; ``None`` means unlimited."""

    rpm: int | None = None
    tpm: int | None = None
    max_parallel: int | None = None

    def __bool__(self) -> bool:
        return self.rpm is not None or self.tpm is not None or self.max_parallel is not None


NO_LIMITS = Limits()


@dataclass(frozen=True, slots=True)
class Quota:
    """A token budget for one window: ``5h``, or the UTC ``day``, ``week`` (from Monday) or ``month``."""

    tokens: int
    window: str

    @property
    def span(self) -> timedelta | None:
        """How long the window stays open once a call has opened it; ``None`` for a calendar period."""
        return ROLLING_WINDOWS.get(self.window)

    def period_start(self, now: datetime) -> datetime:
        """The start of the calendar period that holds ``now``."""
        start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        if self.window == "month":
            return start.replace(day=1)
        return start - timedelta(days=start.weekday()) if self.window == "week" else start

    def period_end(self, now: datetime) -> datetime:
        """When the calendar period that holds ``now`` is over: the next UTC midnight, Monday, or first of the month."""
        start = self.period_start(now)
        if self.window == "month":
            return (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        return start + timedelta(days=7 if self.window == "week" else 1)


@dataclass(frozen=True, slots=True)
class QuotaUse:
    """Where one quota stands: the tokens used in its current window and when that window ends."""

    quota: Quota
    used: int
    # ``None`` for a rolling window that is not open: it opens, full, with the next call.
    resets_at: datetime | None

    @property
    def spent(self) -> bool:
        return self.used >= self.quota.tokens

    def view(self) -> dict[str, object]:
        resets = self.resets_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if self.resets_at is not None else None
        return {"window": self.quota.window, "tokens": self.quota.tokens, "used": self.used, "remaining": max(self.quota.tokens - self.used, 0), "resets_at": resets}


@dataclass(frozen=True, slots=True)
class Subject:
    """One thing being limited: a key, or a published model across all keys."""

    kind: str
    id: str
    label: str
    limits: Limits = NO_LIMITS
    quotas: tuple[Quota, ...] = ()


class QuotaSpent(GatewayError):
    """The refusal of a key whose quota is used up, with where each of its quotas stands."""

    def __init__(self, spent: QuotaUse, uses: Sequence[QuotaUse], now: datetime) -> None:
        refusal = errors.insufficient_quota(spent.quota.tokens, spent.quota.window, spent.resets_at, now)
        super().__init__(refusal.status_code, refusal.message, error_type=refusal.error_type, code=refusal.code, headers=refusal.headers, extra=refusal.extra)
        self.uses = tuple(uses)


@runtime_checkable
class Limiter(Protocol):
    async def admit(self, request_id: str, subjects: Sequence[Subject]) -> Sequence[QuotaUse]:
        """Admit the request against every subject, or raise a 429 GatewayError.

        Returns where the subjects' quotas stood before this call, in the order they are held.
        """
        ...

    async def settle(self, request_id: str, subjects: Sequence[Subject], tokens: int | None) -> None:
        """Release the request's concurrency slots and account for its tokens."""
        ...


# (key id, instant) -> tokens used since that instant.
UsageSince = Callable[[str, datetime], Awaitable[int]]
# (key id, window, its length, now) -> when the window that holds ``now`` opened. One that has closed, or never
# opened, opens now, for every process alike.
WindowStart = Callable[[str, str, timedelta, datetime], Awaitable[datetime]]
_SubjectKey = tuple[str, str]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Windows:
    """When each quota's current window began and when it ends.

    A calendar period follows from the clock. A rolling window is opened by
    ``opened`` (the store, so that every process and a restarted one agree);
    until it closes, this process remembers it and asks nobody.
    """

    def __init__(self, opened: WindowStart | None = None) -> None:
        self._opened = opened
        self._open: dict[tuple[str, str], tuple[datetime, datetime]] = {}

    async def of(self, key_id: str, quota: Quota, now: datetime) -> tuple[datetime, datetime]:
        span = quota.span
        if span is None:
            return quota.period_start(now), quota.period_end(now)
        known = self._open.get((key_id, quota.window))
        if known is not None and known[0] <= now < known[1]:
            return known
        start = await self._opened(key_id, quota.window, span, now) if self._opened is not None else now
        self._open[(key_id, quota.window)] = (start, start + span)
        return start, start + span

    def current(self, key_id: str, quota: Quota, now: datetime) -> tuple[datetime, datetime] | None:
        """The window that holds ``now`` as far as this process knows it; nothing is opened."""
        if quota.span is None:
            return quota.period_start(now), quota.period_end(now)
        known = self._open.get((key_id, quota.window))
        return known if known is not None and known[0] <= now < known[1] else None


class MemoryLimiter:
    """``Limiter`` with counters held in this process, in fixed one-minute windows."""

    def __init__(self, usage_since: UsageSince | None = None, *, window_start: WindowStart | None = None, clock: Callable[[], datetime] = _utc_now) -> None:
        self._usage_since = usage_since
        self._windows = Windows(window_start)
        self._clock = clock
        # Per subject: (minute, count). An entry for an older minute counts as zero.
        self._requests: dict[_SubjectKey, tuple[int, int]] = {}
        self._tokens: dict[_SubjectKey, tuple[int, int]] = {}
        self._running: dict[_SubjectKey, set[str]] = {}
        # Per key id and window: (window start, window end, tokens used in it).
        self._quota_used: dict[tuple[str, str], tuple[datetime, datetime, int]] = {}

    async def admit(self, request_id: str, subjects: Sequence[Subject]) -> Sequence[QuotaUse]:
        now = self._clock()
        for subject in subjects:
            for quota in subject.quotas:
                await self._seed_quota(subject.id, quota, now)
        # No awaits from here on: on the event loop the checks and the
        # bookkeeping below are one atomic step, and a refusal changes nothing.
        seconds = int(now.timestamp())
        minute, retry_after = seconds // 60, 60 - seconds % 60
        uses = [self._use(subject.id, quota) for subject in subjects for quota in subject.quotas]
        for subject in subjects:
            key, limits = (subject.kind, subject.id), subject.limits
            spent = next((use for use in (self._use(subject.id, quota) for quota in subject.quotas) if use.spent), None)
            if spent is not None:
                raise QuotaSpent(spent, uses, now)
            if limits.tpm is not None and self._window(self._tokens, key, minute) >= limits.tpm:
                raise errors.rate_limit_exceeded(subject.label, "tokens", limits.tpm, retry_after)
            if limits.rpm is not None and self._window(self._requests, key, minute) >= limits.rpm:
                raise errors.rate_limit_exceeded(subject.label, "requests", limits.rpm, retry_after)
            if limits.max_parallel is not None and len(self._running.get(key, ())) >= limits.max_parallel:
                raise errors.concurrency_limit_exceeded(subject.label, limits.max_parallel)
        for subject in subjects:
            key, limits = (subject.kind, subject.id), subject.limits
            if limits.rpm is not None:
                self._requests[key] = (minute, self._window(self._requests, key, minute) + 1)
            if limits.max_parallel is not None:
                self._running.setdefault(key, set()).add(request_id)
        return uses

    async def settle(self, request_id: str, subjects: Sequence[Subject], tokens: int | None) -> None:
        now = self._clock()
        minute = int(now.timestamp()) // 60
        for subject in subjects:
            key = (subject.kind, subject.id)
            running = self._running.get(key)
            if running is not None:
                running.discard(request_id)
                if not running:
                    del self._running[key]
            if not tokens:
                continue
            if subject.limits.tpm is not None:
                self._tokens[key] = (minute, self._window(self._tokens, key, minute) + tokens)
            for quota in subject.quotas:
                # A window nobody seeded picks this call up from the logs later.
                seeded = self._quota_used.get((subject.id, quota.window))
                if seeded is not None and seeded[0] <= now < seeded[1]:
                    self._quota_used[(subject.id, quota.window)] = (seeded[0], seeded[1], seeded[2] + tokens)

    async def _seed_quota(self, key_id: str, quota: Quota, now: datetime) -> None:
        start, end = await self._windows.of(key_id, quota, now)
        seeded = self._quota_used.get((key_id, quota.window))
        if seeded is not None and seeded[0] == start:
            return
        used = await self._usage_since(key_id, start) if self._usage_since is not None else 0
        self._quota_used[(key_id, quota.window)] = (start, end, used)

    def _use(self, key_id: str, quota: Quota) -> QuotaUse:
        _start, end, used = self._quota_used[(key_id, quota.window)]
        return QuotaUse(quota, used, end)

    @staticmethod
    def _window(table: dict[_SubjectKey, tuple[int, int]], key: _SubjectKey, minute: int) -> int:
        entry = table.get(key)
        return entry[1] if entry is not None and entry[0] == minute else 0

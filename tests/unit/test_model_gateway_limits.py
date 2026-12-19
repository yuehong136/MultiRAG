"""In-process admission limits: request rate, token rate, concurrency and quota."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from api.model_gateway.errors import GatewayError
from api.model_gateway.limits import NO_LIMITS, TOKENS, USD, Limits, MemoryLimiter, Quota, QuotaSpent, QuotaUse, Subject, nano_usd
from api.model_gateway.store import RequestLogEntry, daily_usage_upsert, quotas_of
from api.model_gateway.usage import Usage as GatewayUsage


class Clock:
    def __init__(self) -> None:
        # Five seconds into a minute, in the middle of a month.
        self.now = datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: int) -> None:
        self.now += timedelta(**delta)


class Usage:
    """Stands in for the request-log query that seeds a quota."""

    def __init__(self, used: int = 0, cost: int = 0) -> None:
        # Tokens, and what the calls cost in billionths of a dollar.
        self.used, self.cost = used, cost
        self.calls: list[tuple[str, datetime]] = []
        self.units: list[str] = []

    async def __call__(self, key_id: str, unit: str, since: datetime) -> int:
        self.calls.append((key_id, since))
        self.units.append(unit)
        return self.used if unit == TOKENS else self.cost


class Opened:
    """Stands in for the store that keeps where each key's rolling window began."""

    def __init__(self) -> None:
        self.starts: dict[tuple[str, str], datetime] = {}
        self.calls: list[tuple[str, str, datetime]] = []

    async def __call__(self, key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
        self.calls.append((key_id, window, now))
        start = self.starts.get((key_id, window))
        if start is None or not start <= now < start + span:
            start = self.starts[(key_id, window)] = now
        return start


def key(limits: Limits = NO_LIMITS, *quotas: Quota, key_id: str = "key-1") -> Subject:
    return Subject("key", key_id, "this API key", limits, quotas)


def model(limits: Limits, model_id: str = "model-1") -> Subject:
    return Subject("model", model_id, "the model 'chat-default'", limits)


async def refused(limiter: MemoryLimiter, request_id: str, subjects: list[Subject]) -> GatewayError:
    with pytest.raises(GatewayError) as raised:
        await limiter.admit(request_id, subjects)
    assert raised.value.status_code == 429
    return raised.value


async def test_image_admission_checks_entire_batch_once_without_debiting_a_refusal() -> None:
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    target = key(Limits(ipm=5, rpm=3))
    three = replace(target, requested_images=3)
    results = await asyncio.gather(limiter.admit("r1", [three]), limiter.admit("r2", [three]), return_exceptions=True)
    assert results[0] == []
    error = results[1]
    assert isinstance(error, GatewayError)
    assert (error.status_code, error.error_type) == (429, "images")
    assert error.headers == {"retry-after": "55", "x-ratelimit-limit-images": "5", "x-ratelimit-remaining-images": "2"}
    await limiter.settle("r1", [three], None)
    await limiter.admit("r3", [replace(target, requested_images=2)])
    await limiter.admit("text", [target])
    assert (await refused(limiter, "r4", [target])).error_type == "requests"
    clock.advance(seconds=55)
    await limiter.admit("r5", [replace(target, requested_images=5)])


async def test_requests_per_minute_refuses_until_the_window_ends():
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    subjects = [key(Limits(rpm=2))]
    await limiter.admit("r1", subjects)
    await limiter.admit("r2", subjects)

    error = await refused(limiter, "r3", subjects)

    assert (error.code, error.error_type) == ("rate_limit_exceeded", "requests")
    assert error.headers == {"retry-after": "55", "x-ratelimit-limit-requests": "2", "x-ratelimit-remaining-requests": "0"}
    assert "this API key" in error.message
    clock.advance(seconds=55)
    await limiter.admit("r4", subjects)


async def test_tokens_per_minute_is_settled_after_the_call_that_crosses_it():
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    subjects = [key(Limits(tpm=100))]
    await limiter.admit("r1", subjects)
    await limiter.settle("r1", subjects, 60)
    # 60 < 100: still admitted; this call takes the total past the limit and completes.
    await limiter.admit("r2", subjects)
    await limiter.settle("r2", subjects, 60)

    error = await refused(limiter, "r3", subjects)

    assert (error.code, error.error_type) == ("rate_limit_exceeded", "tokens")
    assert error.headers["x-ratelimit-limit-tokens"] == "100" and error.headers["retry-after"] == "55"
    clock.advance(minutes=1)
    await limiter.admit("r4", subjects)


@pytest.mark.parametrize("tokens", [None, 0])
async def test_calls_with_unknown_usage_do_not_count_towards_token_limits(tokens):
    limiter = MemoryLimiter(clock=Clock())
    subjects = [key(Limits(tpm=1), Quota(1, "day"))]
    for request_id in ("r1", "r2", "r3"):
        await limiter.admit(request_id, subjects)
        await limiter.settle(request_id, subjects, tokens)


async def test_concurrency_slots_are_held_until_settled():
    limiter = MemoryLimiter(clock=Clock())
    subjects = [key(Limits(max_parallel=1))]
    await limiter.admit("r1", subjects)

    error = await refused(limiter, "r2", subjects)

    assert (error.code, error.headers) == ("concurrency_limit_exceeded", {"retry-after": "1"})
    await limiter.settle("r1", subjects, 10)
    await limiter.admit("r2", subjects)
    # Settling twice, or settling a request that was never admitted, frees nothing extra.
    await limiter.settle("r1", subjects, None)
    await limiter.settle("never-admitted", subjects, None)
    await refused(limiter, "r3", subjects)


async def test_quota_is_seeded_from_usage_once_per_period_and_then_counted_here():
    clock, usage = Clock(), Usage(used=90)
    limiter = MemoryLimiter(usage, clock=clock)
    subjects = [key(NO_LIMITS, Quota(100, "day"))]
    await limiter.admit("r1", subjects)
    await limiter.settle("r1", subjects, 20)

    error = await refused(limiter, "r2", subjects)

    # OpenAI's code for a spent quota, under the type Codex reads together with ``resets_at`` to say when to come back.
    assert (error.code, error.error_type) == ("insufficient_quota", "usage_limit_reached")
    assert error.body()["error"]["resets_at"] == int(datetime(2026, 11, 16, tzinfo=UTC).timestamp())
    # Retrying cannot help before the reset: no wait is named in a header, the caller's SDK is told not to ask again,
    # and the message, which Claude Code shows as it is, says when the day is over.
    assert error.headers == {"x-should-retry": "false"}
    assert error.message == "This API key has used its quota of 100 tokens for the current day. The quota starts over in 14 h, at 2026-11-16 00:00 UTC."
    assert usage.calls == [("key-1", datetime(2026, 11, 15, tzinfo=UTC))]


async def test_quota_resets_at_the_next_period_and_is_seeded_again():
    clock, usage = Clock(), Usage(used=100)
    limiter = MemoryLimiter(usage, clock=clock)
    subjects = [key(NO_LIMITS, Quota(100, "day"))]
    await refused(limiter, "r1", subjects)

    clock.advance(days=1)
    usage.used = 0
    await limiter.admit("r2", subjects)

    assert [since for _, since in usage.calls] == [datetime(2026, 11, 15, tzinfo=UTC), datetime(2026, 11, 16, tzinfo=UTC)]


async def test_tokens_settled_before_the_period_was_seeded_are_left_to_the_logs():
    usage = Usage(used=0)
    limiter = MemoryLimiter(usage, clock=Clock())
    subjects = [key(NO_LIMITS, Quota(10, "month"))]
    # A call admitted by a previous process ends here: nothing is seeded yet.
    await limiter.settle("old-request", subjects, 500)
    assert usage.calls == []

    usage.used = 500
    await refused(limiter, "r1", subjects)

    assert usage.calls == [("key-1", datetime(2026, 11, 1, tzinfo=UTC))]


async def test_quota_without_a_usage_source_starts_from_zero():
    limiter = MemoryLimiter(clock=Clock())
    subjects = [key(NO_LIMITS, Quota(5, "day"))]
    await limiter.admit("r1", subjects)
    await limiter.settle("r1", subjects, 5)

    await refused(limiter, "r2", subjects)


async def test_the_five_hour_window_opens_with_a_call_and_closes_five_hours_later():
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    subjects = [key(NO_LIMITS, Quota(100, "5h"))]
    # Nothing was used before 10:00:05, so that is when the window opens.
    assert await limiter.admit("r1", subjects) == [QuotaUse(Quota(100, "5h"), 0, datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC))]
    await limiter.settle("r1", subjects, 100)

    clock.advance(hours=2, minutes=43)
    error = await refused(limiter, "r2", subjects)

    assert error.message == "This API key has used its quota of 100 tokens every 5 hours. The quota starts over in 2 h 17 min, at 2026-11-15 15:00 UTC."
    assert error.body()["error"]["resets_at"] == int(datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC).timestamp())
    clock.advance(hours=2, minutes=16)
    await refused(limiter, "r3", subjects)
    # The next window does not follow the last one on the clock: it opens with the first call after it, here an hour later.
    clock.advance(hours=1)
    assert [use.resets_at for use in await limiter.admit("r4", subjects)] == [datetime(2026, 11, 15, 20, 59, 5, tzinfo=UTC)]


async def test_a_rolling_window_is_opened_by_the_store_and_remembered_until_it_closes():
    clock, usage, opened = Clock(), Usage(used=40), Opened()
    # Another process opened the window an hour ago and 40 tokens were used in it since.
    opened.starts[("key-1", "5h")] = clock.now - timedelta(hours=1)
    limiter = MemoryLimiter(usage, window_start=opened, clock=clock)
    subjects = [key(NO_LIMITS, Quota(100, "5h"))]

    uses = await limiter.admit("r1", subjects)
    await limiter.admit("r2", subjects)

    assert uses == [QuotaUse(Quota(100, "5h"), 40, datetime(2026, 11, 15, 14, 0, 5, tzinfo=UTC))]
    assert usage.calls == [("key-1", datetime(2026, 11, 15, 9, 0, 5, tzinfo=UTC))]
    assert len(opened.calls) == 1
    # Once it has closed the store is asked again, and opens the next one.
    clock.advance(hours=4)
    usage.used = 0
    assert [use.used for use in await limiter.admit("r3", subjects)] == [0]
    assert [now for _key, _window, now in opened.calls] == [datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC), datetime(2026, 11, 15, 14, 0, 5, tzinfo=UTC)]


async def test_tokens_of_a_call_that_outlives_its_window_do_not_open_the_next_one():
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    subjects = [key(NO_LIMITS, Quota(100, "5h"))]
    await limiter.admit("slow", subjects)

    clock.advance(hours=5, minutes=1)
    await limiter.settle("slow", subjects, 100)

    assert [use.used for use in await limiter.admit("r2", subjects)] == [0]


async def test_a_key_holds_a_quota_per_window_and_the_spent_one_refuses():
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    five_hours, week = Quota(100, "5h"), Quota(150, "week")
    subjects = [key(NO_LIMITS, five_hours, week)]
    await limiter.admit("r1", subjects)
    await limiter.settle("r1", subjects, 100)

    with pytest.raises(QuotaSpent) as raised:
        await limiter.admit("r2", subjects)

    assert "every 5 hours" in raised.value.message
    # The refusal says where every quota stands; 2026-11-15 is a Sunday, so the week is over at midnight.
    assert raised.value.uses == (QuotaUse(five_hours, 100, datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC)), QuotaUse(week, 100, datetime(2026, 11, 16, tzinfo=UTC)))
    # A fresh five-hour window opens, and now the week is what runs out.
    clock.advance(hours=6)
    await limiter.admit("r3", subjects)
    await limiter.settle("r3", subjects, 60)
    error = await refused(limiter, "r4", subjects)
    assert error.message == "This API key has used its quota of 150 tokens for the current week. The quota starts over in 8 h, at 2026-11-16 00:00 UTC."


@pytest.mark.parametrize(
    ("period", "now", "start"),
    [
        ("day", datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC), datetime(2026, 11, 15, tzinfo=UTC)),
        ("month", datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)),
        # Weeks begin on Monday: Sunday the 15th belongs to the week of the 9th.
        ("week", datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC), datetime(2026, 11, 9, tzinfo=UTC)),
        ("week", datetime(2026, 11, 16, 0, 0, tzinfo=UTC), datetime(2026, 11, 16, tzinfo=UTC)),
        # 07:30 at UTC+8 is still the previous UTC day, and here the previous month.
        ("day", datetime(2026, 12, 1, 7, 30, tzinfo=timezone(timedelta(hours=8))), datetime(2026, 11, 30, tzinfo=UTC)),
        ("month", datetime(2026, 12, 1, 7, 30, tzinfo=timezone(timedelta(hours=8))), datetime(2026, 11, 1, tzinfo=UTC)),
    ],
)
def test_quota_periods_are_utc_calendar_periods(period, now, start):
    assert Quota(1, period).period_start(now) == start


def test_a_period_ends_where_the_next_one_starts():
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    assert [Quota(1, window).period_end(now) for window in ("day", "week", "month")] == [datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 1, 4, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)]


async def test_a_refusal_consumes_nothing_from_the_other_subjects():
    limiter = MemoryLimiter(clock=Clock())
    limited_key, busy_model = key(Limits(rpm=2, max_parallel=5)), model(Limits(max_parallel=1))
    await limiter.admit("holder", [busy_model])
    for attempt in range(5):
        error = await refused(limiter, f"blocked-{attempt}", [limited_key, busy_model])
        assert "the model 'chat-default'" in error.message

    await limiter.settle("holder", [busy_model], None)

    # The key's two requests per minute are all still available.
    await limiter.admit("r1", [limited_key, busy_model])
    await limiter.settle("r1", [limited_key, busy_model], None)
    await limiter.admit("r2", [limited_key, busy_model])
    await limiter.settle("r2", [limited_key, busy_model], None)
    assert (await refused(limiter, "r3", [limited_key, busy_model])).error_type == "requests"


async def test_model_limit_is_shared_by_keys_while_key_limits_are_separate():
    limiter = MemoryLimiter(clock=Clock())
    shared = model(Limits(rpm=2))
    await limiter.admit("r1", [key(Limits(rpm=1), key_id="key-a"), shared])
    await limiter.admit("r2", [key(Limits(rpm=1), key_id="key-b"), shared])

    assert "this API key" in (await refused(limiter, "r3", [key(Limits(rpm=1), key_id="key-a"), shared])).message
    assert "the model" in (await refused(limiter, "r4", [key(Limits(rpm=1), key_id="key-c"), shared])).message


def test_limits_are_falsy_only_when_nothing_is_set():
    assert not NO_LIMITS
    assert Limits(rpm=1) and Limits(tpm=1) and Limits(max_parallel=1)


# -- budgets: quotas counted in what the calls cost -------------------------------------------------------------------


def dollars(amount: str) -> int:
    counted = nano_usd(Decimal(amount))
    assert counted is not None
    return counted


async def test_a_budget_counts_what_the_calls_cost_and_is_settled_after_the_call_that_crosses_it():
    clock = Clock()
    limiter = MemoryLimiter(clock=clock)
    budget = Quota(dollars("1"), "day", USD)
    subjects = [key(NO_LIMITS, budget)]
    await limiter.admit("r1", subjects)
    await limiter.settle("r1", subjects, 100, dollars("0.6"))
    # $0.60 of $1: still admitted; this call takes the spend past the budget and completes.
    assert await limiter.admit("r2", subjects) == [QuotaUse(budget, dollars("0.6"), datetime(2026, 11, 16, tzinfo=UTC))]
    await limiter.settle("r2", subjects, 100, dollars("0.6"))

    error = await refused(limiter, "r3", subjects)

    assert (error.code, error.error_type, error.headers) == ("insufficient_quota", "usage_limit_reached", {"x-should-retry": "false"})
    assert error.message == "This API key has used its quota of $1.00 for the current day. The quota starts over in 14 h, at 2026-11-16 00:00 UTC."
    assert [use.view() for use in error.uses] == [{"window": "day", "unit": "usd", "limit": 1.0, "used": 1.2, "remaining": 0.0, "resets_at": "2026-11-16T00:00:00Z"}]


async def test_tokens_and_money_of_one_window_are_counted_apart_and_a_call_nobody_priced_costs_nothing():
    limiter = MemoryLimiter(clock=Clock())
    tokens, budget = Quota(1000, "week"), Quota(dollars("0.01"), "week", USD)
    subjects = [key(NO_LIMITS, tokens, budget)]
    await limiter.admit("r1", subjects)
    # A model without a price: the tokens are known, the cost is not.
    await limiter.settle("r1", subjects, 400, None)
    uses = await limiter.admit("r2", subjects)
    assert [(use.quota.unit, use.used) for use in uses] == [(TOKENS, 400), (USD, 0)]
    await limiter.settle("r2", subjects, 10, dollars("0.02"))

    error = await refused(limiter, "r3", subjects)

    # The budget is spent although the token quota is not.
    assert "$0.01 for the current week" in error.message
    assert [(use.quota.unit, use.spent) for use in error.uses] == [(TOKENS, False), (USD, True)]


async def test_each_quota_is_seeded_with_what_was_used_in_its_own_unit():
    usage = Usage(used=90, cost=dollars("2.5"))
    limiter = MemoryLimiter(usage, clock=Clock())
    subjects = [key(NO_LIMITS, Quota(100, "day"), Quota(dollars("5"), "day", USD))]

    uses = await limiter.admit("r1", subjects)

    assert [(use.quota.unit, use.used) for use in uses] == [(TOKENS, 90), (USD, dollars("2.5"))]
    assert usage.units == [TOKENS, USD]


async def test_a_rolling_window_is_one_window_for_its_tokens_and_its_budget():
    clock, opened = Clock(), Opened()
    limiter = MemoryLimiter(window_start=opened, clock=clock)
    subjects = [key(NO_LIMITS, Quota(100, "5h"), Quota(dollars("1"), "5h", USD))]

    uses = await limiter.admit("r1", subjects)

    # Opened once, and both quotas end with it.
    assert len(opened.calls) == 1
    assert {use.resets_at for use in uses} == {datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC)}


@pytest.mark.parametrize(
    "base,tool,expected",
    [
        (None, None, 0),
        (Decimal(0), None, 0),
        (Decimal("0.000000000499"), None, 0),
        (Decimal("0.000000000500"), None, 1),
        (Decimal("0.000000000250"), Decimal("0.000000000250"), 1),
        (Decimal("0.000000000500"), Decimal("0.000000000500"), 1),
    ],
)
def test_daily_budget_rounds_the_whole_call_once(base: Decimal | None, tool: Decimal | None, expected: int) -> None:
    entry = RequestLogEntry("id", "tenant", "key", "test", "responses", datetime.now(UTC), reported_cost=base, usage=GatewayUsage(hosted_image_cost=tool))
    amounts = daily_usage_upsert(entry).compile().params
    assert amounts["budget_nano_usd"] == expected
    assert amounts["spend"] == (base or 0) + (tool or 0)
    assert amounts["image_spend"] == (tool or 0)


def test_money_is_counted_in_whole_billionths_of_a_dollar() -> None:
    assert nano_usd(Decimal("0.0000001234")) == 123
    assert nano_usd(Decimal("0.0000000005")) == 1 and nano_usd(Decimal("0.0000000004")) == 0
    assert (nano_usd(12.5), nano_usd(0.1), nano_usd(3), nano_usd(None)) == (12_500_000_000, 100_000_000, 3_000_000_000, None)
    budget = Quota(dollars("1234.5"), "month", USD)
    # Told in dollars, to a millionth; tokens are told as they are counted.
    assert (budget.worded, budget.amount(1_234_567), Quota(20000, "5h").worded, Quota(20000, "5h").amount(7)) == ("$1,234.50", 0.001235, "20000 tokens", 7)


def test_stored_quotas_are_read_shortest_window_first_and_tokens_before_money_and_what_is_no_quota_is_left_out():
    stored = [
        {"window": "month", "unit": "usd", "limit": 50},
        {"window": "5h", "unit": "usd", "limit": 2.5},
        {"window": "5h", "unit": "tokens", "limit": 2000},
        # The shape of before quotas named their unit, tokens that are not whole, a limit that is no number,
        # a unit nobody counts in and a window nobody keeps.
        {"window": "day", "tokens": 100},
        {"window": "day", "unit": "tokens", "limit": 1.5},
        {"window": "week", "unit": "usd", "limit": True},
        {"window": "week", "unit": "requests", "limit": 5},
        {"window": "hour", "unit": "tokens", "limit": 5},
        "nonsense",
    ]

    assert quotas_of(stored) == (Quota(2000, "5h"), Quota(dollars("2.5"), "5h", USD), Quota(dollars("50"), "month", USD))
    assert quotas_of(None) == ()

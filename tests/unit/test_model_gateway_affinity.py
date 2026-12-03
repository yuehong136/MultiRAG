"""Which conversation a request belongs to, and how long its deployment is remembered; no network."""

from typing import Any

from api.model_gateway.affinity import Affinity, conversation_key
from api.model_gateway.redis_state import RedisAffinity


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _key(payload: dict[str, Any], *, session_id: str | None = None, key_id: str = "key-1", model: str = "chat-default") -> str | None:
    return conversation_key(tenant_id="tenant-1", key_id=key_id, model=model, session_id=session_id, payload=payload)


_OPENING = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]
_SECOND_TURN = [*_OPENING, {"role": "assistant", "content": "hello"}, {"role": "user", "content": "and then?"}]
_THIRD_TURN = [*_SECOND_TURN, {"role": "assistant", "content": "then this"}, {"role": "user", "content": "thanks"}]


async def test_a_request_that_opens_a_conversation_and_names_no_session_belongs_to_none():
    assert _key({"messages": _OPENING}) is None
    assert _key({"messages": [{"role": "user", "content": "hi"}]}) is None
    assert _key({"messages": []}) is None
    assert _key({"input": "hi"}) is None
    assert _key({"input": [{"role": "user", "content": "hi"}]}) is None
    assert _key({}) is None


async def test_later_turns_of_a_conversation_share_a_name_whatever_was_said_since():
    assert _key({"messages": _SECOND_TURN}) is not None
    assert _key({"messages": _SECOND_TURN}) == _key({"messages": _THIRD_TURN})


async def test_conversations_that_began_differently_are_told_apart():
    other_question = [_OPENING[0], {"role": "user", "content": "hello"}, *_SECOND_TURN[2:]]
    other_instructions = [{"role": "developer", "content": "be thorough"}, *_SECOND_TURN[1:]]

    assert len({_key({"messages": turns}) for turns in (_SECOND_TURN, other_question, other_instructions)}) == 3


async def test_the_messages_api_counts_its_system_field_as_the_beginning():
    turns = _SECOND_TURN[1:]

    assert _key({"system": "be brief", "messages": turns}) == _key({"system": "be brief", "messages": [*turns, *_THIRD_TURN[4:]]})
    assert _key({"system": "be brief", "messages": turns}) != _key({"system": "be thorough", "messages": turns})


async def test_a_responses_request_is_known_by_its_instructions_and_first_item():
    first = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    later = [first, {"type": "function_call", "name": "read", "arguments": "{}"}, {"type": "function_call_output", "output": "ok"}]

    assert _key({"instructions": "be brief", "input": later}) == _key({"instructions": "be brief", "input": [*later, first]})
    assert _key({"instructions": "be brief", "input": later}) != _key({"instructions": "be thorough", "input": later})


async def test_a_session_decides_before_a_cache_key_and_a_cache_key_before_the_beginning():
    by_session = _key({"prompt_cache_key": "thread-1", "messages": _SECOND_TURN}, session_id="s-1")
    by_cache_key = _key({"prompt_cache_key": "thread-1", "messages": _SECOND_TURN})

    # The same session is the same conversation whatever else the request says, from its first request on.
    assert by_session == _key({"messages": []}, session_id="s-1")
    assert by_cache_key == _key({"prompt_cache_key": "thread-1", "messages": []})
    assert len({by_session, by_cache_key, _key({"messages": _SECOND_TURN})}) == 3
    assert _key({"prompt_cache_key": "", "messages": []}) is None


async def test_the_same_session_under_another_key_or_model_is_another_conversation():
    assert len({_key({}, session_id="s-1"), _key({}, session_id="s-1", key_id="key-2"), _key({}, session_id="s-1", model="chat-large")}) == 3


async def test_a_conversation_is_remembered_from_its_last_answer_and_then_forgotten():
    clock = Clock()
    affinity = Affinity(seconds=600.0, clock=clock)

    assert await affinity.preferred("c1") is None
    await affinity.remember("c1", "deployment-a")
    clock.now += 500
    assert await affinity.preferred("c1") == "deployment-a"
    await affinity.remember("c1", "deployment-b")
    clock.now += 500
    # Counted from the last answer, not the first.
    assert await affinity.preferred("c1") == "deployment-b"
    clock.now += 101
    assert await affinity.preferred("c1") is None


async def test_nothing_is_remembered_when_affinity_is_off():
    affinity = Affinity(seconds=0.0)

    await affinity.remember("c1", "deployment-a")

    assert not affinity.enabled
    assert await affinity.preferred("c1") is None


async def test_the_conversations_answered_longest_ago_make_room():
    affinity = Affinity(seconds=600.0, capacity=2)

    await affinity.remember("c1", "a")
    await affinity.remember("c2", "a")
    await affinity.remember("c1", "a")
    await affinity.remember("c3", "a")

    # c2 was the one answered longest ago.
    assert [await affinity.preferred(key) for key in ("c1", "c2", "c3")] == ["a", None, "a"]


class Board:
    """What two processes share, counting what is written to it."""

    def __init__(self) -> None:
        self.kept: dict[str, str] = {}
        self.puts: list[tuple[str, str, float]] = []

    async def get(self, key: str) -> str | None:
        return self.kept.get(key)

    async def put(self, key: str, model_id: str, seconds: float) -> None:
        self.kept[key] = model_id
        self.puts.append((key, model_id, seconds))


async def test_processes_tell_each_other_without_writing_on_every_answer():
    board, clock = Board(), Clock()
    here, there = Affinity(seconds=600.0, shared=board, clock=clock), Affinity(seconds=600.0, shared=board, clock=clock)

    for _ in range(50):
        await here.remember("c1", "deployment-a")
        clock.now += 1
    assert await there.preferred("c1") == "deployment-a"
    # One record when the conversation settled, one renewal a minute later: not fifty.
    assert board.puts == [("c1", "deployment-a", 600)]

    clock.now += 20
    await here.remember("c1", "deployment-a")
    assert len(board.puts) == 2

    # A move is told at once.
    await here.remember("c1", "deployment-b")
    assert board.puts[-1] == ("c1", "deployment-b", 600)


class FakeRedis:
    def __init__(self, *, down: bool = False) -> None:
        self.values: dict[str, Any] = {}
        self.expiries: dict[str, int | None] = {}
        self.down = down

    def register_script(self, script: str) -> Any:
        raise NotImplementedError

    async def get(self, name: str) -> Any:
        if self.down:
            raise ConnectionError("redis is away")
        return self.values.get(name)

    async def set(self, name: str, value: Any, *, ex: int | None = None, nx: bool = False) -> Any:
        if self.down:
            raise ConnectionError("redis is away")
        self.values[name] = value.encode() if isinstance(value, str) else value
        self.expiries[name] = ex
        return True

    async def mget(self, keys: list[str]) -> list[Any]:
        return [self.values.get(key) for key in keys]


async def test_the_shared_record_lives_in_redis_under_the_gateways_prefix_with_an_expiry():
    redis = FakeRedis()
    shared = RedisAffinity(redis, prefix="gw")

    await shared.put("c1", "deployment-a", 599.2)

    assert redis.expiries == {"gw:affinity:c1": 600}
    # Redis answers in bytes unless told otherwise.
    assert await shared.get("c1") == "deployment-a"
    assert await shared.get("c2") is None


async def test_a_redis_that_is_away_only_costs_the_memory_of_other_processes():
    affinity = Affinity(seconds=600.0, shared=RedisAffinity(FakeRedis(down=True)))

    await affinity.remember("c1", "deployment-a")

    assert await affinity.preferred("c1") == "deployment-a"
    assert await affinity.preferred("unknown") is None

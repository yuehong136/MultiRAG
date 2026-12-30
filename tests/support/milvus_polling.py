"""Poll new Milvus indexes without the client's fixed half second per index."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

_INTERVAL = 0.02


def _wait_for_creating_index(self: Any, collection_name: str, index_name: str, timeout: float | None = None, context: Any = None, **kwargs: Any) -> tuple[bool, str]:
    from pymilvus.client.types import IndexState
    from pymilvus.exceptions import MilvusException

    timestamp = self.alloc_timestamp(context=context)
    start = time.monotonic()
    while True:
        state, reason = self.get_index_state(collection_name, index_name, timeout=timeout, timestamp=timestamp, context=context, **kwargs)
        if state in {IndexState.Finished, IndexState.Failed}:
            return state == IndexState.Finished, reason
        if timeout is not None and time.monotonic() - start > timeout:
            raise MilvusException(message=f"collection {collection_name} create index {index_name} timeout in {timeout}s")
        time.sleep(_INTERVAL)


@contextmanager
def quick_index_polling() -> Iterator[None]:
    """Still wait until each index is finished, but ask for its state at once.

    The client sleeps before its first look, once per index. Most tests create
    empty collections with up to ten indexes, which are finished by then.
    """
    from pymilvus.client.grpc_handler import GrpcHandler

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GrpcHandler, "wait_for_creating_index", _wait_for_creating_index)
        yield

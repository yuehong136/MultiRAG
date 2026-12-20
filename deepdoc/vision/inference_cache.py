"""Short-lived, model-local cache of immutable inference boundaries."""

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from copy import deepcopy
from typing import Any

import numpy as np


class InferenceCache:
    """Keep only digests and predictions. Never share data between model instances."""

    def __init__(self, capacity: int = 32, ttl: float = 3600.0) -> None:
        self._entries: OrderedDict[bytes, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self._capacity = capacity
        self._ttl = ttl

    def predict(self, stage: str, images: Sequence[Any], infer: Callable[[], Any]) -> Any:
        if not images or len(images) > 128:
            return infer()
        digest = hashlib.sha256(stage.encode())
        for image in images:
            array = np.ascontiguousarray(image)
            if array.dtype.hasobject:
                return infer()
            digest.update(str((array.shape, array.dtype.str)).encode())
            digest.update(array.data)
        key = digest.digest()
        with self._lock:
            cached = self._entries.get(key)
            if cached and cached[0] > time.monotonic():
                self._entries.move_to_end(key)
                return deepcopy(cached[1])

        # Never serialize concurrent model calls, nor cache failures.
        result = infer()
        if result is not None:
            with self._lock:
                self._entries[key] = (time.monotonic() + self._ttl, deepcopy(result))
                self._entries.move_to_end(key)
                if len(self._entries) > self._capacity:
                    self._entries.popitem(last=False)
        return result

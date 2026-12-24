"""Per-invocation VariableAssigner writes, published at the Canvas batch boundary."""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from common.variable_utils import normalize_variable_ref

if TYPE_CHECKING:
    from agent.canvas import Graph

_current: ContextVar[_VariableWrites | None] = ContextVar("variable_writes", default=None)
_MISSING = object()


def root_path(ref: str) -> tuple[str, tuple[str, ...]]:
    ref = normalize_variable_ref(ref)
    owner, sep, path = ref.partition("@")
    if not sep:
        return ref, ()
    name, _, rest = path.partition(".")
    return f"{owner}@{name}", tuple(rest.split(".")) if rest else ()


def _canvas_roots(canvas: Graph) -> Iterator[tuple[str, Any]]:
    yield from tuple(canvas.globals.items())
    for owner, component in canvas.components.items():
        outputs = component["obj"].get_param("outputs")
        if isinstance(outputs, dict):
            for name, field in tuple(outputs.items()):
                if isinstance(field, dict):
                    yield f"{owner}@{name}", field.get("value")


class _VariableWrites:
    """A node sees its own prior writes, even through an alias or a template."""

    def __init__(self, canvas: Graph) -> None:
        self.canvas = canvas
        self.roots: dict[str, Any] = {}
        self.replaced: dict[str, None] = {}
        self.copies: dict[int, tuple[Any, Any]] = {}

    def copy_value(self, value: Any) -> Any:
        # Only copy mutable Canvas data reached by this invocation. Lazy model
        # handles, credentials and SDK objects need not support deepcopy.
        if not isinstance(value, (dict, list, tuple)):
            return value
        if id(value) in self.copies:
            return self.copies[id(value)][1]
        if isinstance(value, tuple):
            items = tuple(self.copy_value(item) for item in value)
            self.copies[id(value)] = value, items
            return items
        local: Any = {} if isinstance(value, dict) else []
        self.copies[id(value)] = value, local
        if isinstance(value, dict):
            local.update((k, self.copy_value(v)) for k, v in value.items())
        else:
            local.extend(self.copy_value(v) for v in value)
        return local

    def check_result(self) -> None:
        # Cycles and non-finite numbers cannot survive a JSONB snapshot.
        # Fail the responsible node before joining successful siblings.
        active: set[int] = set()
        done: set[int] = set()

        def visit(value: Any, *, local: bool = True) -> None:
            if id(value) in self.copies:
                value = self.copies[id(value)][1]
                local = True
            if local and isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Non-finite variable assignment")
            if not isinstance(value, (dict, list, tuple)) or id(value) in done:
                return
            if id(value) in active:
                raise ValueError("Recursive variable assignment")
            active.add(id(value))
            for child in value.values() if isinstance(value, dict) else value:
                visit(child, local=local)
            active.remove(id(value))
            done.add(id(value))

        for value in self.roots.values():
            visit(value)
        # Replacing a root can still leave mutated objects reachable by
        # another, untouched alias. Validate those writes here as well.
        if any(id(local) not in done for _, local in self.copies.values()):
            for key, value in _canvas_roots(self.canvas):
                if key not in self.roots:
                    visit(value, local=False)


def assignment_root(canvas: Graph, key: str, value: Any) -> Any:
    writes = _current.get()
    if writes is None or writes.canvas is not canvas:
        return value
    if key not in writes.roots:
        writes.roots[key] = writes.copy_value(value)
    return writes.roots[key]


def stage_assignment(canvas: Graph, ref: str, value: Any) -> bool:
    writes = _current.get()
    if writes is None or writes.canvas is not canvas:
        return False
    key, children = root_path(ref)
    if children:
        root = writes.roots[key]
        if not root:
            root = {}
            writes.replaced[key] = None
        value = canvas.set_variable_param_value(root, ".".join(children), value)
    else:
        writes.replaced[key] = None
    writes.roots[key] = value
    return True


def _merge_key(dest: dict[str, Any], key: str, value: Any) -> None:
    # Two disjoint sibling paths can both have created a missing parent.
    if key not in dest:
        dest[key] = value
    elif isinstance(dest[key], dict) and isinstance(value, dict):
        for child, item in value.items():
            _merge_key(dest[key], child, item)
    else:
        raise ValueError("Conflicting variable assignments")


def changed_slots(original: Any, local: Any, aliases: dict[int, Any]) -> Any:
    """What one invocation changed in place. None for an untouched container."""
    if isinstance(original, tuple):
        return None
    if isinstance(original, list):
        # Append is the only in-place array operator.
        return local if len(local) != len(original) else None
    return {key: value for key, value in local.items() if aliases.get(id(value), value) is not original.get(key, _MISSING)} or None


def publish_assignments(canvas: Graph, completed: list[_VariableWrites]) -> None:
    """Merge changed slots only. A failed or timed-out node never enters this list."""
    if not completed:
        return
    roots: dict[str, Any] = {}
    aliases: dict[int, Any] = {}
    changes: dict[int, Any] = {}
    for writes in completed:
        aliases.update((id(local), original) for original, local in writes.copies.values())
        for key in writes.replaced:
            _merge_key(roots, key, writes.roots[key])
        for original, local in writes.copies.values():
            changed = changed_slots(original, local, aliases)
            if isinstance(changed, list):
                if id(original) in changes:
                    raise ValueError("Conflicting variable assignments")
                changes[id(original)] = changed
            elif changed is not None:
                for key, value in changed.items():
                    _merge_key(changes.setdefault(id(original), {}), key, value)

    resolved: dict[int, Any] = {}

    def resolve(value: Any) -> Any:
        if not isinstance(value, (list, dict, tuple)):
            return value
        original = aliases.get(id(value), value)
        ident = id(original)
        if ident in resolved:
            if resolved[ident] is _MISSING:
                raise ValueError("Recursive variable assignment")
            return resolved[ident]
        resolved[ident] = _MISSING
        # Copy only the paths affected by this batch. Earlier snapshots and
        # the unrelated keys of other successful nodes must stay intact.
        if isinstance(original, (list, tuple)):
            result: Any = [resolve(item) for item in changes.get(ident, original)]
            if ident not in changes and all(old is new for old, new in zip(original, result, strict=True)):
                result = original
            elif isinstance(original, tuple):
                result = tuple(result)
        else:
            source = original | changes[ident] if ident in changes else original
            result = {k: resolve(v) for k, v in source.items()}
            if ident not in changes and all(original[k] is v for k, v in result.items()):
                result = original
        resolved[ident] = result
        return result

    if changes:
        # An untouched output or global may point into a changed container.
        for key, value in _canvas_roots(canvas):
            if key not in roots and resolve(value) is not value:
                roots[key] = value

    pending: list[tuple[dict[str, Any], str, Any]] = []
    for key, candidate in roots.items():
        value = resolve(candidate)
        owner, sep, name = key.partition("@")
        if not sep:
            pending.append((canvas.globals, key, value))
        else:
            outputs = canvas.get_component_obj(owner).get_param("outputs")
            field = outputs.get(name, {"type": str(type(value))})
            pending.append((outputs, name, {**field, "value": value}))
    for destination, key, value in pending:
        destination[key] = value

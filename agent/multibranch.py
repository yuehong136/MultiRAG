"""Resolve Canvas control edges without executing or replaying a component."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent.canvas import Canvas

_CONTROLS = {"switch", "categorize"}
_LOOPS = {"iteration", "loop"}
_ITEMS = {"iterationitem", "loopitem"}


class MultiBranch:
    """The pending path records arrivals. Only unresolved routes can still delay a join."""

    def __init__(self, canvas: "Canvas") -> None:
        self.nodes = canvas.components
        self.kinds = {key: node["obj"].component_name.lower() for key, node in self.nodes.items()}
        self.parents: dict[str, str] = {key: node["parent_id"] for key, node in self.nodes.items() if node.get("parent_id")}
        self.edges: dict[str, list[str]] = {}
        self.interruptible = False

    def _valid(self, targets: Any) -> list[str]:
        return [key for key in targets if isinstance(key, str) and key in self.nodes]

    def _successors(self, node: str, *, selected: bool) -> list[str]:
        entry = self.nodes[node]
        obj = entry["obj"]
        handler = obj.exception_handler()
        on_error = (handler and handler["goto"]) or []
        if selected and obj.error() and on_error:
            return list(on_error)
        kind = self.kinds[node]
        if kind in _CONTROLS and selected:
            return self._valid(obj.output("_next") or [])
        if kind == "switch":
            targets = [target for condition in obj.get_param("conditions") for target in condition["to"]]
            targets.extend(obj.get_param("end_cpn_ids"))
            targets = self._valid(targets)
        elif kind == "categorize":
            targets = self._valid([target for category in obj.get_param("category_description").values() for target in category["to"]])
        else:
            targets = entry["downstream"]
        return targets if selected else [*targets, *on_error]

    def _ancestors(self, node: str) -> list[str]:
        parents: list[str] = []
        while node in self.parents:
            node = self.parents[node]
            if node in parents or node not in self.nodes:
                raise ValueError("Invalid loop parent")
            parents.append(node)
        return parents

    def completed_before_pause(self, pending: list[str]) -> set[str]:
        """Walk saved decisions up to the pending frontier, never a stale unchosen branch."""
        blocked = set(pending)
        open_loops = set(self.open_loops(pending))
        completed: set[str] = set()
        stack = ["begin"]
        visited: set[str] = set()
        while stack:
            node = stack.pop()
            if node in visited or node not in self.nodes:
                continue
            visited.add(node)
            obj = self.nodes[node]["obj"]
            if obj.output("_elapsed_time") in ("", None):
                continue
            if node in blocked:
                # An item can be pending for its next iteration. The body
                # that brought it back is still needed for collation.
                if self.kinds[node] in _ITEMS:
                    stack.extend(self._successors(node, selected=True))
                continue
            completed.add(node)
            if self.kinds[node] in _LOOPS:
                stack.append(obj.get_start())
            if node not in open_loops:
                stack.extend(self._successors(node, selected=True))
        return completed

    def open_loops(self, pending: list[str]) -> list[str]:
        return list(dict.fromkeys(parent for key in pending for parent in reversed(self._ancestors(key))))

    def prepare_next_tasks(self, pending: list[str], completed: set[str]) -> tuple[list[str], list[str]]:
        # As in the unconditional DAG, the last arrival determines terminal
        # order. A future *possible* path holds a join, but cannot activate it.
        ordered = list(reversed(dict.fromkeys(reversed(pending))))
        if any(key not in self.nodes for key in ordered):
            raise ValueError("Workflow has a missing component")
        if completed.intersection(ordered):
            raise ValueError("Workflow contains a cycle in its execution edges")
        blocked: set[str] = set()
        if len(ordered) > 1:
            stack = [node for key in ordered for node in (key, *self._ancestors(key))]
            while stack:
                node = stack.pop()
                if node not in self.edges:
                    self.edges[node] = self._successors(node, selected=False)
                for target in self.edges[node]:
                    if target in self.nodes and target not in blocked:
                        blocked.add(target)
                        stack.append(target)
        # A pause serializes only values, never a callable. A parallel
        # branch can reach its form before a lazy Message is opened. An
        # early exit can also suppress a sibling reader inside a loop.
        self.interruptible = any(self.kinds[key] in {"userfillup", "exitloop"} for key in blocked.union(ordered)) and len(ordered) > 1
        ready = [key for key in ordered if key not in blocked]
        if not ready:
            raise ValueError("Workflow contains a cycle in its execution edges")
        waiting = [key for key in ordered if key in blocked]
        return ready, waiting

    def advance(self, batch: list[str], waiting: list[str], completed: set[str]) -> tuple[list[str], list[str]]:
        """Finish a loop or re-enter its item only when its active body has drained."""
        following = list(waiting)
        finished: list[str] = []
        returns: dict[str, None] = {}
        completed.update(batch)
        for key in batch:
            obj = self.nodes[key]["obj"]
            kind = self.kinds[key]
            if not obj.error():
                if kind in _LOOPS:
                    following.append(obj.get_start())
                    continue
                if kind in _ITEMS:
                    if obj.end():
                        key = self.parents[key]
                        finished.append(key)
                    else:
                        # The marker has already collated the previous round.
                        # Only this body may legally run again.
                        parent = self.parents[key]
                        completed.difference_update([node for node in completed if node != key and parent in self._ancestors(node)])
                elif kind == "exitloop" and self.kinds.get(self.parents.get(key, "")) == "loop":
                    key = self.parents[key]
                    finished.append(key)
            targets = self._successors(key, selected=True)
            if targets:
                following.extend(targets)
            elif key in self.parents:
                returns[self.parents[key]] = None

        if finished:
            following = [key for key in following if not set(finished).intersection(self._ancestors(key))]
        active = {parent for key in following for parent in self._ancestors(key)}
        for parent in returns:
            if parent not in finished and parent not in active:
                start = self.nodes[parent]["obj"].get_start()
                completed.discard(start)
                following.append(start)
        return list(dict.fromkeys(finished)), following

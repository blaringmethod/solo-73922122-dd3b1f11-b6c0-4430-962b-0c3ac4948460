"""Deterministic planning for diorama lamp-panel work.

Physical rules encoded here:

* A ``blocks`` edge ``A -> B`` means shade ``A`` physically blocks item ``B``.
  Before any item ``B`` is touched (removed, replaced or reinstalled), every
  shade that blocks ``B`` must already be out of the way.
* With a stack of shades, the outermost shade must be removed first and must be
  reinstalled last.
* Only shades that transitively block a broken panel are ever removed.  After
  all broken panels are replaced, every removed shade is put back.
* The shade graph must be acyclic; panels are sinks.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Iterable, Literal, Sequence

Action = Literal["remove_shade", "replace_panel", "reinstall_shade"]
TargetType = Literal["shade", "panel"]


class PlanningError(Exception):
    """The recorded physical state or graph cannot support a valid plan."""


@dataclass(frozen=True)
class Shade:
    id: int
    name: str
    in_place: bool


@dataclass(frozen=True)
class Panel:
    id: int
    name: str
    status: Literal["ok", "broken", "replaced"]


@dataclass
class Graph:
    shades: dict[int, Shade] = field(default_factory=dict)
    panels: dict[int, Panel] = field(default_factory=dict)
    # shade id -> shades that block it (edges blocker -> this shade)
    shade_blockers: dict[int, set[int]] = field(default_factory=dict)
    # shade id -> shades it blocks
    shade_children: dict[int, set[int]] = field(default_factory=dict)
    # panel id -> shades that block it
    panel_blockers: dict[int, set[int]] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        shades: Iterable[Shade],
        panels: Iterable[Panel],
        blocks: Iterable[tuple[int, TargetType, int]],
    ) -> "Graph":
        graph = cls()
        for shade in shades:
            graph.shades[shade.id] = shade
            graph.shade_blockers[shade.id] = set()
            graph.shade_children[shade.id] = set()
        for panel in panels:
            graph.panels[panel.id] = panel
            graph.panel_blockers[panel.id] = set()

        for shade_id, target_type, target_id in blocks:
            if shade_id not in graph.shades:
                raise PlanningError(f"遮挡关系引用了不存在的罩件 id={shade_id}")
            if target_type == "shade":
                if target_id not in graph.shades:
                    raise PlanningError(f"遮挡关系引用了不存在的罩件 id={target_id}")
                graph.shade_blockers[target_id].add(shade_id)
                graph.shade_children[shade_id].add(target_id)
            elif target_type == "panel":
                if target_id not in graph.panels:
                    raise PlanningError(f"遮挡关系引用了不存在的灯片 id={target_id}")
                graph.panel_blockers[target_id].add(shade_id)
            else:  # pragma: no cover - guarded by DB constraint
                raise PlanningError(f"未知遮挡目标类型 {target_type!r}")
        return graph


@dataclass(frozen=True)
class PlannedInstruction:
    action: Action
    target_type: TargetType
    target_id: int


def find_cycle(graph: Graph) -> list[int] | None:
    """Return one cycle in the shade graph (ids), or None if it is a DAG."""
    result = _topo_ids(graph, set(graph.shades))
    if result is not None:
        return None
    # Kahn's algorithm stalled: the remainder lies on/reaches a cycle.
    remaining = set(graph.shades)
    indegree = {
        sid: len(graph.shade_blockers[sid] & remaining) for sid in remaining
    }
    queue = [sid for sid, deg in indegree.items() if deg == 0]
    removed: set[int] = set()
    while queue:
        sid = queue.pop()
        removed.add(sid)
        for child in graph.shade_children[sid]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    # Walk backwards along blockers within the stuck subgraph until an id
    # repeats. Every stuck node has at least one stuck blocker, so this always
    # closes a real cycle.
    stuck = remaining - removed
    start = min(stuck)
    path: list[int] = []
    seen_at: dict[int, int] = {}
    node = start
    while node not in seen_at:
        seen_at[node] = len(path)
        path.append(node)
        candidates = sorted(graph.shade_blockers[node] & stuck)
        if not candidates:  # pragma: no cover - every stuck node has a blocker
            return path + [start]
        node = candidates[0]
    return path[seen_at[node]:] + [node]


def _topo_ids(graph: Graph, subset: set[int]) -> list[int] | None:
    """Blockers-first order over ``subset``; None when the subset has a cycle."""
    if not subset:
        return []
    indegree = {
        sid: len(graph.shade_blockers[sid] & subset) for sid in subset
    }
    heap = [sid for sid, degree in indegree.items() if degree == 0]
    heapq.heapify(heap)
    order: list[int] = []
    while heap:
        sid = heapq.heappop(heap)
        order.append(sid)
        for child in sorted(graph.shade_children[sid]):
            if child not in subset:
                continue
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(heap, child)
    return order if len(order) == len(subset) else None


def _validate_state(graph: Graph) -> None:
    """Any already-removed shade must have all of its blockers removed."""
    for shade in graph.shades.values():
        if shade.in_place:
            continue
        for blocker_id in graph.shade_blockers[shade.id]:
            blocker = graph.shades[blocker_id]
            if blocker.in_place:
                raise PlanningError(
                    f"实物状态矛盾：罩件「{shade.name}」已取下，"
                    f"但挡着它的「{blocker.name}」仍在位"
                )


def _needed_shades(graph: Graph, broken: Sequence[Panel]) -> set[int]:
    """Shades that transitively block at least one broken panel."""
    needed: set[int] = set()
    stack: list[int] = []

    def add(shade_id: int) -> None:
        if shade_id not in needed:
            needed.add(shade_id)
            stack.append(shade_id)

    for panel in broken:
        for shade_id in graph.panel_blockers[panel.id]:
            add(shade_id)
    while stack:
        shade_id = stack.pop()
        for blocker_id in graph.shade_blockers[shade_id]:
            add(blocker_id)
    return needed


def build_plan(graph: Graph) -> list[PlannedInstruction]:
    """Turn the current physical state into the remaining ordered instructions."""
    _validate_state(graph)
    broken = sorted(
        (p for p in graph.panels.values() if p.status == "broken"),
        key=lambda p: p.id,
    )
    needed = _needed_shades(graph, broken)

    # 1. Remove only shades needed to expose a broken panel, blockers first.
    topo_needed = _topo_ids(graph, needed)
    if topo_needed is None:  # pragma: no cover - rejected at registration
        raise PlanningError("遮挡关系存在环，无法排出取下顺序")

    removals: list[PlannedInstruction] = []
    # Simulated physical state: shades removed earlier in this plan count as
    # already out of the way for every later instruction.
    in_place: dict[int, bool] = {
        sid: shade.in_place for sid, shade in graph.shades.items()
    }
    for shade_id in topo_needed:
        if not in_place[shade_id]:
            continue
        for blocker_id in graph.shade_blockers[shade_id]:
            if in_place[blocker_id]:
                raise PlanningError(
                    f"无法取下罩件「{graph.shades[shade_id].name}」：挡着它的"
                    f"「{graph.shades[blocker_id].name}」仍在位"
                )
        removals.append(PlannedInstruction("remove_shade", "shade", shade_id))
        in_place[shade_id] = False

    # 2. Replace every broken panel. All its blockers are gone after step 1.
    replacements: list[PlannedInstruction] = []
    for panel in broken:
        for blocker_id in graph.panel_blockers[panel.id]:
            if in_place[blocker_id]:
                raise PlanningError(
                    f"无法更换灯片「{panel.name}」：挡着它的"
                    f"「{graph.shades[blocker_id].name}」仍在位"
                )
        replacements.append(PlannedInstruction("replace_panel", "panel", panel.id))

    # 3. Reinstall every shade that is (or will be) removed, innermost first.
    removed_after = {sid for sid, present in in_place.items() if not present}
    topo_removed = _topo_ids(graph, removed_after)
    if topo_removed is None:  # pragma: no cover - state validation covers this
        raise PlanningError("无法排出装回顺序")
    reinstalls = [
        PlannedInstruction("reinstall_shade", "shade", shade_id)
        for shade_id in reversed(topo_removed)
    ]

    return removals + replacements + reinstalls

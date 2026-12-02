"""Minimum-change one-to-one spare-part allocation.

The repair bench keeps a *current provisional pairing* between lamp panels
(灯片) that need replacement and spare parts (备件) registered in the spare
table.  Whenever a new 申领 is made or the bench runs 调件, the pairing is
recomputed globally under these rules (see the task specification):

* every demanded panel must receive exactly one compatible part and every
  part is used by at most one panel (1:1 matching);
* pairs already picked up (领件, status ``claimed``) are frozen locks and
  can never be moved;
* among all complete matchings the number of old pairings that have to be
  changed is minimal (``改动的旧配对数要最少``);
* if the demanded panels cannot all be covered, the caller reports 缺料 and
  the previous pairing is left untouched (``原配对照留``).

The optimizer is a small min-cost max-flow.  An edge that keeps an existing
pair costs ``0`` (plus a deterministic tie-break); an edge that moves a panel
to a different part costs one whole ``CHANGE`` unit.  The integer encoding
``changed * SCALE + part_rank`` makes the primary objective (fewest changed
old pairs) lexicographically dominant over the deterministic tie-break.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

# A "changed old pair" outweighs every possible tie-break sum.  The scale is
# recomputed per problem as ``free_panels * free_parts + 1`` so this constant
# is only a fallback for the empty case.
DEFAULT_SCALE = 10_000


class MatchingImpossible(Exception):
    """The demanded panels cannot all be covered by compatible spare parts."""

    def __init__(self, missing_panel_ids: Sequence[int]) -> None:
        self.missing_panel_ids = list(missing_panel_ids)
        super().__init__(
            f"no complete 1:1 matching; uncovered panels: {self.missing_panel_ids}"
        )


@dataclass(frozen=True)
class PairChange:
    panel_id: int
    old_part_id: int | None
    new_part_id: int
    kind: str  # "moved" (old pair changed) | "new" (first pairing) | "kept"


@dataclass
class MatchingResult:
    #: panel id -> part id for every demanded panel (locked + recomputed)
    mapping: dict[int, int]
    #: the frozen claimed pairs that were supplied as constraints
    locked: dict[int, int]
    kept_panel_ids: list[int]
    changes: list[PairChange]
    moved_count: int
    new_count: int
    cost: int

    @property
    def changed_count(self) -> int:
        """Number of *old* pairings that were altered by this rematch."""
        return self.moved_count


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


class _MinCostFlow:
    """Tiny successive-shortest-path min-cost flow (SPFA for residual costs)."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: list[list[_Edge]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int, cost: int) -> _Edge:
        forward = _Edge(v, len(self.graph[v]), cap, cost)
        backward = _Edge(u, len(self.graph[u]), 0, -cost)
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def min_cost_flow(
        self, source: int, sink: int, required: int
    ) -> tuple[int, int]:
        """Send ``required`` units; return (flow, net cost).

        Raises ``MatchingImpossible``-style failure is decided by the caller
        via the returned flow count.  SPFA is used because residual edges carry
        negative costs; graphs here are tiny (a spare table per landscape).
        """
        flow = 0
        total_cost = 0
        INF = 10**30
        while flow < required:
            dist = [INF] * self.n
            prev_node = [-1] * self.n
            prev_edge = [-1] * self.n
            in_queue = [False] * self.n
            dist[source] = 0
            queue: list[int] = [source]
            in_queue[source] = True
            head = 0
            while head < len(queue):
                u = queue[head]
                head += 1
                in_queue[u] = False
                for i, edge in enumerate(self.graph[u]):
                    if edge.cap <= 0:
                        continue
                    nd = dist[u] + edge.cost
                    if nd < dist[edge.to]:
                        dist[edge.to] = nd
                        prev_node[edge.to] = u
                        prev_edge[edge.to] = i
                        if not in_queue[edge.to]:
                            queue.append(edge.to)
                            in_queue[edge.to] = True
            if dist[sink] == INF:
                break
            # All original capacities are 1, so each augmentation is one unit.
            v = sink
            while v != source:
                u = prev_node[v]
                edge = self.graph[u][prev_edge[v]]
                edge.cap -= 1
                rev = self.graph[v][edge.rev]
                rev.cap += 1
                total_cost += edge.cost
                v = u
            flow += 1
        return flow, total_cost


def minimum_change_matching(
    demand_panel_ids: Sequence[int],
    compatible: Mapping[int, set[int] | frozenset[int]],
    part_ids: Sequence[int],
    current: Mapping[int, int],
    locked: Mapping[int, int] | None = None,
) -> MatchingResult:
    """Compute the optimal 1:1 pairing for one rematch.

    Parameters
    ----------
    demand_panel_ids:
        Panels that currently need a spare (ordered; order only affects the
        deterministic tie-break / output ordering).
    compatible:
        panel id -> set of part ids that may replace it (the spare table's
        compatibility edges).
    part_ids:
        All registered spare part ids (locked parts are excluded from the
        free pool automatically).
    current:
        Current panel -> part pairing (includes provisional and claimed
        pairs).  Existing pairs are the "old pairings" to preserve.
    locked:
        Panel -> part pairs that have already been picked up (领件).  These
        are hard constraints and are never recomputed.

    Raises
    ------
    MatchingImpossible
        If some demanded panel cannot be covered.  The caller must keep the
        old pairing untouched.
    """
    locked_map = dict(locked or {})
    demand = list(dict.fromkeys(int(p) for p in demand_panel_ids))
    all_parts = list(dict.fromkeys(int(s) for s in part_ids))

    # Validate / normalise locks.
    locked_part_ids: set[int] = set()
    for panel_id, part_id in locked_map.items():
        if panel_id not in demand:
            # A lock for a panel that no longer demands a part is historical;
            # its part still must not be reused by the new matching.
            locked_part_ids.add(int(part_id))
            continue
        if part_id not in compatible.get(panel_id, set()):
            # Defensive: claimed pairs were valid when created and the
            # compatibility table is immutable, so this cannot happen.
            raise MatchingImpossible([panel_id])
        locked_part_ids.add(int(part_id))

    free_panels = [p for p in demand if p not in locked_map]
    free_parts = [s for s in all_parts if s not in locked_part_ids]
    part_rank = {part_id: i for i, part_id in enumerate(free_parts)}

    # Node layout: source=0, panels 1..Fp, parts after that, sink last.
    n_source = 0
    panel_base = 1
    part_base = panel_base + len(free_panels)
    sink = part_base + len(free_parts)
    n_nodes = sink + 1
    mcf = _MinCostFlow(n_nodes)

    panel_node = {p: panel_base + i for i, p in enumerate(free_panels)}
    part_node = {s: part_base + i for i, s in enumerate(free_parts)}

    scale = len(free_panels) * max(1, len(free_parts)) + 1
    if not free_panels:
        scale = DEFAULT_SCALE

    # source -> panel (cap 1)
    for p in free_panels:
        mcf.add_edge(n_source, panel_node[p], 1, 0)
    # panel -> compatible part with the change-aware cost.
    forward_edges: dict[tuple[int, int], _Edge] = {}
    for p in sorted(free_panels):
        old_part = current.get(p)
        for s in sorted(compatible.get(p, set()) & set(free_parts)):
            changed = 0 if old_part == s else 1
            cost = changed * scale + part_rank[s]
            edge = mcf.add_edge(panel_node[p], part_node[s], 1, cost)
            forward_edges[(p, s)] = edge
    # part -> sink (cap 1)
    for s in free_parts:
        mcf.add_edge(part_node[s], sink, 1, 0)

    flow, total_cost = mcf.min_cost_flow(
        n_source, sink, required=len(free_panels)
    )
    if flow < len(free_panels):
        missing = [
            p
            for p in free_panels
            if _source_edge_unused(mcf, n_source, panel_node[p])
        ]
        raise MatchingImpossible(missing or list(free_panels))

    # An original panel->part edge carries flow iff its capacity is exhausted.
    assignment: dict[int, int] = {}
    for (p, s), edge in forward_edges.items():
        if edge.cap == 0:
            assignment[p] = s

    mapping: dict[int, int] = {}
    changes: list[PairChange] = []
    kept: list[int] = []
    moved = 0
    new_count = 0

    for p in demand:
        if p in locked_map and p in demand:
            s = locked_map[p]
            mapping[p] = s
            old = current.get(p)
            if old == s:
                kept.append(p)
                changes.append(PairChange(p, old, s, "kept"))
            else:  # pragma: no cover - locks always reflect current pairs
                moved += 1
                changes.append(PairChange(p, old, s, "moved"))
            continue

        s = assignment[p]
        mapping[p] = s
        old = current.get(p)
        if old is None:
            new_count += 1
            changes.append(PairChange(p, None, s, "new"))
        elif old == s:
            kept.append(p)
            changes.append(PairChange(p, old, s, "kept"))
        else:
            moved += 1
            changes.append(PairChange(p, old, s, "moved"))

    return MatchingResult(
        mapping=mapping,
        locked={p: locked_map[p] for p in demand if p in locked_map},
        kept_panel_ids=kept,
        changes=changes,
        moved_count=moved,
        new_count=new_count,
        cost=total_cost,
    )


def _source_edge_unused(mcf: _MinCostFlow, source: int, panel_node: int) -> bool:
    """True when the source->panel edge still has its full capacity (no flow)."""
    for edge in mcf.graph[source]:
        if edge.to == panel_node and edge.cap == 1:
            return True
    return False

"""Core matching logic for the costume-panel re-labelling service.

Terminology
-----------
* A **piece** (裁片) is a detached costume panel with a temporary number and
  two seam-length measurements (整毫米, integer millimetres).
* A **slot** (片位) is a paper-pattern position with the same two seam lengths
  taken from the pattern.
* A pair is *compatible* when **both** measurement differences are within the
  batch-wide tolerance (inclusive).
* The batch must be a **full matching**: every piece is assigned to exactly
  one slot and every slot receives one piece.

Issuing rule (发签)
-------------------
A piece is issued a tag only if it lands on the **same slot in every full
matching** of the batch.  Equivalently: in every perfect matching of the
bipartite compatibility graph, the piece's partner is identical.  If no full
matching exists, nothing may be issued (停发).

The forced partners are computed with a maximum matching from which a
Dulmage-Mendelsohn style decomposition is derived: after finding one perfect
matching, build the directed graph ``piece -> slot`` for non-matching
compatible edges and ``slot -> piece`` for matching edges.  A piece can be
paired with another slot in some perfect matching iff that slot lies in the
same strongly connected component (the edge closes an alternating cycle).
Hence the piece is forced iff its only possible partner is its current one.
This is polynomial and safe for the 40-piece limit.

Evidence correction (复测)
--------------------------
A re-measure corrects a piece's dimensions.  Tags whose slot is no longer
forced by the corrected evidence become pending (待揭) rather than being
silently re-pointed.

Pending tags reserve their piece and slot until they are explicitly revealed
(揭签), which releases both.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Piece:
    id: int
    temp_no: str
    length_a: int
    length_b: int


@dataclass(frozen=True)
class Slot:
    id: int
    slot_no: str
    length_a: int
    length_b: int


@dataclass
class Analysis:
    """Result of a whole-batch matching analysis."""

    matchable: bool
    # piece index -> slot index, only for pieces forced in every full matching
    forced: dict[int, int]
    # piece index -> every slot that piece can take in some full matching
    possible: dict[int, list[int]]


def compatible(piece: Piece, slot: Slot, tolerance_mm: int) -> bool:
    """Both seam lengths must be within tolerance (inclusive, integer mm)."""
    return (
        abs(piece.length_a - slot.length_a) <= tolerance_mm
        and abs(piece.length_b - slot.length_b) <= tolerance_mm
    )


def adjacency(
    pieces: list[Piece], slots: list[Slot], tolerance_mm: int
) -> dict[int, list[int]]:
    """Map piece index -> list of compatible slot indices."""
    return {
        pi: [
            si for si, slot in enumerate(slots) if compatible(piece, slot, tolerance_mm)
        ]
        for pi, piece in enumerate(pieces)
    }


def _maximum_matching(adj: dict[int, list[int]], n_pieces: int, n_slots: int) -> list[int] | None:
    """Kuhn's augmenting-path algorithm.

    Returns ``match_piece`` (piece index -> slot index) for a matching that
    saturates every piece, or ``None`` when no full matching exists.
    """
    match_slot = [-1] * n_slots
    match_piece = [-1] * n_pieces

    def augment(pi: int, seen: list[bool]) -> bool:
        for si in adj[pi]:
            if seen[si]:
                continue
            seen[si] = True
            if match_slot[si] == -1 or augment(match_slot[si], seen):
                match_slot[si] = pi
                match_piece[pi] = si
                return True
        return False

    for pi in range(n_pieces):
        if not augment(pi, [False] * n_slots):
            return None
    return match_piece


def _strongly_connected_components(n_nodes: int, edges: list[tuple[int, int]]) -> list[int]:
    """Iterative Kosaraju SCC labelling (no recursion-depth risk)."""
    adj: list[list[int]] = [[] for _ in range(n_nodes)]
    radj: list[list[int]] = [[] for _ in range(n_nodes)]
    for u, v in edges:
        adj[u].append(v)
        radj[v].append(u)

    visited = [False] * n_nodes
    order: list[int] = []
    for start in range(n_nodes):
        if visited[start]:
            continue
        visited[start] = True
        stack: list[tuple[int, int]] = [(start, 0)]
        while stack:
            u, idx = stack[-1]
            if idx < len(adj[u]):
                v = adj[u][idx]
                stack[-1] = (u, idx + 1)
                if not visited[v]:
                    visited[v] = True
                    stack.append((v, 0))
            else:
                order.append(u)
                stack.pop()

    comp = [-1] * n_nodes
    cid = 0
    for start in reversed(order):
        if comp[start] != -1:
            continue
        comp[start] = cid
        stack = [start]
        while stack:
            u = stack.pop()
            for v in radj[u]:
                if comp[v] == -1:
                    comp[v] = cid
                    stack.append(v)
        cid += 1
    return comp


def analyze(pieces: list[Piece], slots: list[Slot], tolerance_mm: int) -> Analysis:
    """Find whether the batch can be completed and which pairings are forced."""
    n_pieces = len(pieces)
    n_slots = len(slots)
    if n_pieces == 0 or n_pieces != n_slots:
        return Analysis(matchable=False, forced={}, possible={})

    adj = adjacency(pieces, slots, tolerance_mm)
    match_piece = _maximum_matching(adj, n_pieces, n_slots)
    if match_piece is None:
        return Analysis(matchable=False, forced={}, possible={})

    # Directed graph over nodes [pieces 0..n-1, slots n..n+m-1].
    n_nodes = n_pieces + n_slots
    edges: list[tuple[int, int]] = []
    for pi in range(n_pieces):
        for si in adj[pi]:
            if si == match_piece[pi]:
                edges.append((n_pieces + si, pi))  # matching edge reversed
            else:
                edges.append((pi, n_pieces + si))  # non-matching edge
    comp = _strongly_connected_components(n_nodes, edges)

    forced: dict[int, int] = {}
    possible: dict[int, list[int]] = {}
    for pi in range(n_pieces):
        own = match_piece[pi]
        partners = [own]
        for si in adj[pi]:
            if si != own and comp[pi] == comp[n_pieces + si]:
                partners.append(si)
        possible[pi] = sorted(partners)
        if len(partners) == 1:
            forced[pi] = own

    return Analysis(matchable=True, forced=forced, possible=possible)


def enumerate_full_matchings(
    pieces: list[Piece], slots: list[Slot], tolerance_mm: int
) -> list[tuple[int, ...]]:
    """Brute-force oracle for small batches (used by tests, not by the API).

    Each tuple maps piece index -> slot index.  Returns ``[]`` when the batch
    cannot be fully matched.  Exponential; intended for tiny verification
    fixtures only.
    """
    if len(pieces) != len(slots) or not pieces:
        return []
    adj = adjacency(pieces, slots, tolerance_mm)
    result: list[tuple[int, ...]] = []

    def backtrack(pi: int, used: frozenset[int], assigned: list[int]) -> None:
        if pi == len(pieces):
            result.append(tuple(assigned))
            return
        for si in adj[pi]:
            if si in used:
                continue
            assigned.append(si)
            backtrack(pi + 1, used | {si}, assigned)
            assigned.pop()

    backtrack(0, frozenset(), [])
    return result


def brute_forced(
    pieces: list[Piece], slots: list[Slot], tolerance_mm: int
) -> dict[int, int]:
    """Forced partners derived by exhaustive enumeration (test oracle)."""
    matchings = enumerate_full_matchings(pieces, slots, tolerance_mm)
    if not matchings:
        return {}
    first = matchings[0]
    return {
        pi: si
        for pi, si in enumerate(first)
        if all(m[pi] == si for m in matchings)
    }

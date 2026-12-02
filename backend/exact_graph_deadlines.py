"""Propagate month-end closing times over the realized schedule graph."""

from collections import deque
from dataclasses import dataclass
from math import inf, nextafter


@dataclass(frozen=True)
class ClosingTimes:
    latest_block_start: tuple
    latest_release: tuple


def closing_times(graph, witness):
    """Return upper clocks for preserving monthly routes in the current order.

    A route edge uses lot release from the preceding operation, while a
    resource edge includes its cooldown. The propagation uses the current
    operation durations including CP preparation, ignores calendar holes and
    holds fixed-WIP resource operations at their realized times. Callers may
    use a predecessor's changed setup to estimate a replacement block start
    from ``latest_release``. New resource orders still need real evaluation.
    ``None`` denotes a node with no path to a protected completion or clock.
    """
    size = len(graph.operations)
    outgoing = [dict() for _ in range(size)]
    for before, after in graph.edges:
        outgoing[before][after] = 0
    for chain in graph.chains:
        for before, after in zip(chain, chain[1:]):
            outgoing[before][after] = max(outgoing[before].get(after, 0), graph.operations[before].cooldown)
    incoming = [[] for _ in range(size)]
    for before, following in enumerate(outgoing):
        for after, cooldown in following.items():
            incoming[after].append((before, cooldown))

    release = [None] * size
    begin = [None] * size
    month_end = nextafter(graph.cutoff, -inf)
    for _, route in graph.lot_routes:
        if route and graph.start <= witness.end[route[-1]] < graph.cutoff:
            release[route[-1]] = month_end
    for node, resource in enumerate(graph.assigned):
        if resource in graph.locked_cp:
            release[node] = witness.end[node]

    pending = [len(edges) for edges in outgoing]
    ready = deque(node for node, count in enumerate(pending) if not count)
    visited = 0
    while ready:
        node = ready.popleft()
        visited += 1
        if release[node] is not None:
            begin[node] = release[node] - (witness.end[node] - witness.begin[node])
        for predecessor, cooldown in incoming[node]:
            if begin[node] is not None:
                limit = begin[node] - cooldown
                if release[predecessor] is None or limit < release[predecessor]:
                    release[predecessor] = limit
            pending[predecessor] -= 1
            if not pending[predecessor]:
                ready.append(predecessor)
    if visited != size:
        raise ValueError('Closing times require an acyclic realized schedule graph')
    return ClosingTimes(tuple(begin), tuple(release))

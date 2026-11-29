"""Exact coordinator shared by the framed TCP runtime and the network model."""
from bisect import bisect_right
from dataclasses import dataclass, field
import heapq
import math

from topk.native import Record

from . import MODES
from .cost import Cost
from .model import MAX_K, MAX_SOURCES, ProtocolError, Request, quality


class Heap:
    def __init__(self, k):
        self.k = k
        self.entries = []

    @property
    def cutoff(self):
        return self.entries[0][1] if self.k and len(self.entries) == self.k else None

    def add(self, rows):
        for row in rows:
            item = quality(row), row
            if len(self.entries) < self.k:
                heapq.heappush(self.entries, item)
            elif item[0] > self.entries[0][0]:
                heapq.heapreplace(self.entries, item)

    def result(self):
        return [row for _, row in sorted(self.entries, reverse=True)]


@dataclass(slots=True)
class Cursor:
    total: int | None = None
    offset: int = 0
    frontier: Record | None = None
    tail: Record | None = None
    ids: set[int] = field(default_factory=set)

    @property
    def remaining(self):
        return self.total - self.offset

    def accept(self, source, request, response):
        if (response.source != source or response.query != request.query
                or response.step != request.step or response.offset != self.offset
                or not self.offset + len(response.rows) <= response.total <= request.k
                or (self.total is not None and self.total != response.total)
                or len(response.rows) > request.grant):
            raise ProtocolError("invalid response identity, total, or cursor")
        new_offset = self.offset + len(response.rows)
        remaining = response.total - new_offset
        if bool(response.frontier is not None) != bool(remaining):
            raise ProtocolError("frontier does not match remaining count")
        if ((response.tail is not None) != (request.hint and remaining > 1)):
            raise ProtocolError("missing or unexpected tail")
        if self.frontier is not None:
            if (response.rows and response.rows[0] != self.frontier
                    or not response.rows and response.frontier != self.frontier):
                raise ProtocolError("source did not honor its preceding frontier")
        last = None
        for row in response.rows:
            if (row.source != source or row.id in self.ids
                    or last is not None and quality(row) >= quality(last)
                    or request.cutoff is not None and quality(row) < quality(request.cutoff)):
                raise ProtocolError("duplicate, wrong owner, order, or cutoff violation")
            self.ids.add(row.id)
            last = row
        if response.frontier is not None:
            front = response.frontier
            if (front.source != source or front.id in self.ids
                    or last is not None and quality(front) >= quality(last)):
                raise ProtocolError("invalid frontier rank or owner")
            if len(response.rows) < request.grant and (
                    request.cutoff is None or quality(front) >= quality(request.cutoff)):
                raise ProtocolError("source stopped before finishing its grant")
        if response.tail is not None:
            tail = response.tail
            if (tail.source != source or tail.id in self.ids or tail.id == response.frontier.id
                    or quality(tail) >= quality(response.frontier)):
                raise ProtocolError("invalid tail rank or owner")
        if self.tail is not None:
            now_last = response.tail or response.frontier or last
            if now_last != self.tail:
                raise ProtocolError("advertised tail changed")
        self.total = response.total
        self.offset = new_offset
        self.frontier = response.frontier
        self.tail = response.tail


def certified_cutoff(heap, cursors):
    """Lower bound on global kth rank using disjoint, weighted suffix witnesses."""
    cutoff = heap.cutoff
    weights = {}
    for state in cursors.values():
        if state.frontier is not None:
            weights[quality(state.frontier)] = (state.frontier, 1)
        if state.tail is not None:
            weights[quality(state.tail)] = (state.tail, state.remaining - 1)
    keys = sorted(weights)
    if not keys:
        return cutoff
    buckets = [0] * (len(keys) + 1)
    for key, _ in heap.entries:
        buckets[bisect_right(keys, key)] += 1
    count = 0
    for index in range(len(keys) - 1, -1, -1):
        bound, weight = weights[keys[index]]
        count += weight + buckets[index + 1]
        if count >= heap.k:
            return bound if cutoff is None or quality(bound) > quality(cutoff) else cutoff
    return cutoff


@dataclass(slots=True)
class Outcome:
    rows: list
    plan: str
    rounds: int
    candidates: int
    requests: int
    pruned_sources: int
    seeded_rows: int


def solve(exchange, sources, k, mode="hybrid", *, cost=None, chunk=32, query=1):
    if (mode not in MODES or not 0 <= k <= MAX_K or chunk <= 0
            or not 0 <= len(sources) <= MAX_SOURCES or len(set(sources)) != len(sources)):
        raise ValueError("invalid coordinator configuration")
    if not k or not sources:
        return Outcome([], "empty", 0, 0, 0, 0, 0)
    cost = Cost() if cost is None else cost
    sources = sorted(sources)
    heap = Heap(k)
    cursors = {source: Cursor() for source in sources}
    hint = mode in ("adaptive", "hybrid", "certified")
    if mode == "tree":
        plan = dict.fromkeys(sources, k)
    elif mode == "merge":
        plan = dict.fromkeys(sources, min(k, chunk))
    elif mode in ("adaptive", "hybrid"):
        plan = cost.prefix_plan(sources, k, permit_tree=mode == "hybrid")
    else:
        plan = dict.fromkeys(sources, math.ceil(k / len(sources)))
    eager = sum(grant == k for grant in plan.values())
    label = ("tree" if eager == len(sources) else "mixed" if eager else
             "chunked" if mode == "merge" else "seeded")
    hint = hint and label != "tree"
    rounds = candidates = requests = 0

    def advance(grants, cutoff=None):
        nonlocal rounds, candidates, requests
        wanted = {source: Request(query, rounds, k, cursors[source].offset, grant, cutoff, hint)
                  for source, grant in grants.items()}
        received = exchange(wanted)
        if set(received) != set(wanted):
            raise ProtocolError("missing or unexpected source response")
        for source, request in wanted.items():
            response = received[source]
            cursors[source].accept(source, request, response)
            heap.add(response.rows)
            candidates += len(response.rows)
        requests += len(wanted)
        rounds += 1

    advance(plan)
    seeded_rows = candidates
    pruned = set()
    while True:
        cutoff = certified_cutoff(heap, cursors) if hint else heap.cutoff
        pending = {source: state for source, state in cursors.items()
                   if state.frontier is not None}
        active = {source: state for source, state in pending.items() if cutoff is None
                  or quality(state.frontier) >= quality(cutoff)}
        if mode == "progressive" and rounds == 1:
            # The v2 strategy broadcasts a cutoff to all still-unexhausted sources.
            active = pending
        pruned.update(set(pending) - set(active))
        if not active:
            actual = heap.cutoff
            if pending and (actual is None
                            or any(quality(s.frontier) >= quality(actual) for s in pending.values())):
                raise ProtocolError("result is not materially certified")
            break
        if mode == "merge":
            source = max(active, key=lambda s: quality(active[s].frontier))
            advance({source: min(chunk, active[source].remaining)})
        else:
            advance({source: state.remaining for source, state in active.items()}, cutoff)
    return Outcome(heap.result(), label, rounds, candidates, requests, len(pruned), seeded_rows)

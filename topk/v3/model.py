"""Validated ranks, partition preparation, and the source-side cursor."""
from bisect import bisect_right
from dataclasses import dataclass

from topk.native import Record, rank

MAX_K = 1_000_000
MAX_SOURCES = 128


class ProtocolError(ValueError):
    """A peer violated the query protocol."""


def quality(row):
    return row.score, -row.source, -row.id


@dataclass(frozen=True, slots=True)
class Request:
    query: int
    step: int
    k: int
    offset: int
    grant: int
    cutoff: Record | None = None
    hint: bool = False

    def validate(self):
        if (not 0 <= self.query < 2**64 or not 0 <= self.step < 2**32
                or not 0 <= self.k <= MAX_K or not 0 <= self.offset <= self.k
                or not 0 <= self.grant <= self.k - self.offset):
            raise ProtocolError("invalid request bounds")
        if self.step == 0 and (self.offset or self.cutoff is not None):
            raise ProtocolError("initial request cannot resume or filter")


@dataclass(frozen=True, slots=True)
class Response:
    query: int
    step: int
    source: int
    total: int
    offset: int
    rows: tuple[Record, ...]
    frontier: Record | None
    tail: Record | None = None


class Partition:
    def __init__(self, source, rows, selector=None):
        records = tuple(rows)
        if (not 0 <= source < 2**32
                or any(row.source != source or not 0 <= row.id < 2**32
                       or not -(2**63) <= row.score < 2**63 for row in records)
                or len({row.id for row in records}) != len(records)):
            raise ValueError("invalid partition identity, duplicate ID, or score")
        self.source = source
        self.selector = selector
        self.data = selector.prepare(records) if selector is not None else records

    def lookup(self, k):
        if self.selector is not None:
            return self.selector.select_prepared(self.data, k)
        return sorted(self.data, key=rank)[:k]


class Worker:
    """One immutable local Top-K per query, plus a monotonically advancing cursor."""

    def __init__(self, partition):
        self.partition = partition
        self.rows = ()
        self.next_offset = 0
        self.last_request = None
        self.last_response = None

    def answer(self, request):
        request.validate()
        previous = self.last_request
        if previous is None:
            if request.step != 0:
                raise ProtocolError("query has no initial request")
            self.rows = self.partition.lookup(request.k) if request.k else ()
        elif request == previous:
            return self.last_response
        elif (request.query != previous.query or request.k != previous.k
              or request.step <= previous.step or request.offset != self.next_offset):
            raise ProtocolError("stale request, query mismatch, or invalid cursor")
        total = len(self.rows)
        if request.offset > total:
            raise ProtocolError("cursor exceeds local Top-K")
        begin = request.offset
        end = min(total, begin + request.grant)
        if request.cutoff is not None:
            end = bisect_right(self.rows, rank(request.cutoff), lo=begin, hi=end, key=rank)
        batch = tuple(self.rows[begin:end])
        frontier = self.rows[end] if end < total else None
        tail = self.rows[-1] if request.hint and total - end > 1 else None
        response = Response(request.query, request.step, self.partition.source, total,
                            begin, batch, frontier, tail)
        self.next_offset = end
        self.last_request = request
        self.last_response = response
        return response

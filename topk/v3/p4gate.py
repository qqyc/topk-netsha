"""Control-plane helpers for the isolated, non-TCP P4 gate."""
from struct import Struct

from topk.native import Record
from .engine import Heap
from .model import quality

ETHERTYPE = 0x88B5
CANDIDATE = Struct("!BBQqII")
VERSION = 3


def encode_candidate(epoch, row, *, version=VERSION, flags=0):
    return CANDIDATE.pack(version, flags, epoch, row.score, row.source, row.id)


def decode_candidate(raw):
    version, flags, epoch, score, source, item_id = CANDIDATE.unpack_from(raw)
    return version, flags, epoch, Record(source, item_id, score)


def certified_rule(epoch, k, received, *, discard=False):
    if not 1 <= k or not 0 <= epoch < 2**64:
        raise ValueError("invalid epoch or K")
    heap = Heap(k)
    keys = set()
    for row in received:
        key = row.source, row.id
        if key in keys:
            raise ValueError("duplicate cutoff witness")
        keys.add(key)
        heap.add((row,))
    cutoff = heap.cutoff
    if cutoff is None:
        raise ValueError("fewer than K materialized witnesses")
    score = cutoff.score & (2**64 - 1)
    return f"table_add IngressPipe.cutoffs IngressPipe.enforce_cutoff {epoch} => " \
        f"{score} {cutoff.source} {cutoff.id} {int(discard)}"


def would_prune(row, cutoff, *, version=VERSION):
    return version == VERSION and quality(row) < quality(cutoff)

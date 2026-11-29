from itertools import chain, islice
from struct import Struct

from .native import Accumulator, Record, rank
from .transport import Kind, MAX_BATCH, WIRE_RECORD

MODES = ("central", "switch", "tree", "progressive")
REQUEST = Struct("!I")


def _send_rows(link, query, start, end, kind, rows, length, batch):
    rows = iter(rows)
    count = max(1, (length + batch - 1) // batch)
    chunks = (b"".join(WIRE_RECORD.pack(row.source, row.id, row.score)
                       for row in islice(rows, batch)) for _ in range(count))
    for payload in link.iter_transfer(query, start, end, kind, chunks, count):
        for fields in WIRE_RECORD.iter_unpack(payload):
            yield Record(*fields)


def prefix_size(k, sources, seed_size):
    if seed_size is not None:
        return min(k, seed_size)
    sources = max(sources, 1)
    return (k + sources - 1) // sources


def qualifying_suffix(rows, width, threshold):
    cutoff = rank(threshold) if threshold is not None else None
    stop = width
    while stop < len(rows) and (cutoff is None or rank(rows[stop]) < cutoff):
        stop += 1
    return rows[width:stop]


def run(selector, link, groups, *, mode, k, batch, seed_size=None, query=1):
    """Run a query using only records delivered by each logical hop."""
    if (mode not in MODES or not 0 <= k < 2**32 or not 1 <= batch <= MAX_BATCH
            or (seed_size is not None and seed_size < 0)):
        raise ValueError("invalid query configuration")
    sources = [f"source-{index}" for index in range(len(groups))]
    request = link.transfer(query, "receiver", "switch", Kind.REQUEST, [REQUEST.pack(k)])
    (target,) = REQUEST.unpack(request[0])
    reducer = Accumulator(selector, min(target, sum(map(len, groups))))
    local = []
    for worker, rows in zip(sources, groups, strict=True):
        command = link.transfer(query, "switch", worker, Kind.REQUEST, request)
        (worker_k,) = REQUEST.unpack(command[0])
        local.append(selector.select(rows, worker_k) if mode in ("tree", "progressive")
                     else rows)

    if mode == "progressive":
        width = prefix_size(target, len(sources), seed_size)
        for worker, rows in zip(sources, local, strict=True):
            prefix = rows[:width]
            link.stats["seed_records"] += len(prefix)
            link.stats["input_records"] += len(prefix)
            reducer.add(_send_rows(link, query, worker, "switch", Kind.SEED,
                                   prefix, len(prefix), batch))
        initial = reducer.result()
        threshold = initial[-1] if len(initial) == target and target else None
        wire = (WIRE_RECORD.pack(threshold.source, threshold.id, threshold.score)
                if threshold is not None else b"")
        for worker, rows in zip(sources, local, strict=True):
            reply = link.transfer(query, "switch", worker, Kind.THRESHOLD, [wire])
            bound = Record(*WIRE_RECORD.unpack(reply[0])) if reply[0] else None
            suffix = qualifying_suffix(rows, width, bound)
            link.stats["suffix_records"] += len(suffix)
            link.stats["input_records"] += len(suffix)
            reducer.add(_send_rows(link, query, worker, "switch", Kind.SUFFIX,
                                   suffix, len(suffix), batch))
    else:
        for worker, rows in zip(sources, local, strict=True):
            link.stats["input_records"] += len(rows)
            incoming = _send_rows(link, query, worker, "switch", Kind.DATA,
                                  rows, len(rows), batch)
            if mode == "central":
                link.stats["output_records"] += len(rows)
                incoming = _send_rows(link, query, "switch", "receiver", Kind.RESULT,
                                      incoming, len(rows), batch)
            reducer.add(incoming)

    output = reducer.result()
    if mode == "central":
        return output
    link.stats["output_records"] += len(output)
    return list(_send_rows(link, query, "switch", "receiver", Kind.RESULT,
                           output, len(output), batch))


def oracle(groups, k):
    return sorted(chain.from_iterable(groups), key=rank)[:k]

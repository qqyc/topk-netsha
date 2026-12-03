import ctypes as ct
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from time import perf_counter_ns

from build import LIBRARY

METHODS = {"heap": 0, "slots": 1, "sort": 2}


@dataclass(frozen=True, slots=True)
class Record:
    source: int
    id: int
    score: int


def rank(row):
    return -row.score, row.source, row.id


class NativeRecord(ct.Structure):
    _fields_ = [("score", ct.c_int64), ("source", ct.c_uint32), ("id", ct.c_uint32)]


def _unpack(data):
    return [Record(row.source, row.id, row.score) for row in data]


class Selector:
    def __init__(self):
        path = Path(__file__).resolve().parents[1] / "build" / LIBRARY
        if not path.is_file():
            raise RuntimeError("native library missing: run python build.py")
        library = ct.CDLL(str(path))
        self._select = library.topk_select
        self.offer = library.topk_offer
        self.snapshot = library.topk_snapshot
        pointer = ct.POINTER(NativeRecord)
        size = ct.c_size_t
        self._select.argtypes = [pointer, size, size, ct.c_int, pointer]
        self._select.restype = ct.c_int
        self.offer.argtypes = [pointer, size, size, pointer, size]
        self.offer.restype = size
        self.snapshot.argtypes = [pointer, size, pointer]
        self.snapshot.restype = None

    @staticmethod
    def prepare(rows):
        data = (NativeRecord * len(rows))()
        for index, row in enumerate(rows):
            data[index] = NativeRecord(row.score, row.source, row.id)
        return data

    def _run(self, data, output, method):
        if self._select(data, len(data), len(output), METHODS[method], output):
            raise RuntimeError("native Top-K failed")

    def select(self, rows, k, method="heap"):
        data = self.prepare(rows)
        output = (NativeRecord * min(len(data), k))()
        self._run(data, output, method)
        return _unpack(output)

    def time(self, data, k, method):
        output = (NativeRecord * min(len(data), k))()
        start = perf_counter_ns()
        self._run(data, output, method)
        elapsed = perf_counter_ns() - start
        return elapsed, _unpack(output)


class Accumulator:
    def __init__(self, selector, k):
        self.selector = selector
        self.heap = (NativeRecord * k)()
        self.used = 0

    def add(self, rows):
        iterator = iter(rows)
        while chunk := list(islice(iterator, 256)):
            data = self.selector.prepare(chunk)
            self.used = self.selector.offer(self.heap, self.used, len(self.heap),
                                            data, len(data))

    def result(self):
        output = (NativeRecord * self.used)()
        self.selector.snapshot(self.heap, self.used, output)
        return _unpack(output)

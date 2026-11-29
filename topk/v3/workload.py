"""Seeded, local synthetic workloads for protocol and network experiments."""
import random

from topk.native import Record


DISTRIBUTIONS = ("uniform", "ties", "dominant", "heavy-tail", "ascending", "anti-seed")


def generate(sources, rows_per_source, distribution, seed, *, skew=1):
    if not 1 <= sources <= 128 or not 0 <= rows_per_source < 2**32 // max(1, skew):
        raise ValueError("invalid workload dimensions")
    if distribution not in DISTRIBUTIONS or not 1 <= skew <= 100:
        raise ValueError("invalid distribution or partition skew")
    rng = random.Random(seed)
    groups = {}
    for source in range(sources):
        size = rows_per_source * (skew if source == 0 else 1)
        if distribution == "uniform":
            score = lambda i: rng.randrange(1_000_000_000)
        elif distribution == "ties":
            score = lambda i: rng.randrange(-4, 4)
        elif distribution == "dominant":
            score = lambda i: rng.randrange(1_000_000) + (2_000_000 if source == 0 else 0)
        elif distribution == "heavy-tail":
            score = lambda i: int(min(10**16, 1000 * rng.paretovariate(1.2)))
        elif distribution == "ascending":
            score = lambda i: i * sources + source
        else:
            # Similar heads, disjoint middle ranks. Coarse suffix bounds are weak here.
            score = lambda i: (1_000_000 if i % 17 == 0 else (100 - source) * 1000
                               + rng.randrange(500))
        groups[source] = [Record(source, i, score(i)) for i in range(size)]
    return groups

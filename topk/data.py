import csv
import random

from .native import Record

DISTRIBUTIONS = ("uniform", "skewed", "ties", "increasing")


def generate(sources, rows_per_source, distribution, seed):
    rng = random.Random(seed)
    if distribution == "uniform":
        score = lambda source, index: rng.randrange(1_000_000_000)
    elif distribution == "skewed":
        score = lambda source, index: rng.randrange(10_000) + (
            1_000_000 if source == 0 else 0
        )
    elif distribution == "ties":
        score = lambda source, index: rng.randrange(16) - 8
    elif distribution == "increasing":
        score = lambda source, index: index * sources + source
    else:
        raise ValueError(f"unknown distribution: {distribution}")
    return [[Record(source, index, score(source, index))
             for index in range(rows_per_source)] for source in range(sources)]


def read_csv(path):
    groups = {}
    seen = set()
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != ["source", "id", "score"]:
            raise ValueError("CSV header must be source,id,score")
        for row in reader:
            try:
                if None in row:
                    raise ValueError("too many columns")
                source, item_id, score = (int(row[key]) for key in reader.fieldnames)
                if not (0 <= source < 2**32 and 0 <= item_id < 2**32
                        and -(2**63) <= score < 2**63):
                    raise ValueError("field outside wire range")
                if (source, item_id) in seen:
                    raise ValueError("duplicate (source,id)")
            except (ValueError, TypeError) as err:
                raise ValueError(f"{path}:{reader.line_num}: {err}") from err
            seen.add((source, item_id))
            groups.setdefault(source, []).append(Record(source, item_id, score))
    return [groups[source] for source in sorted(groups)]

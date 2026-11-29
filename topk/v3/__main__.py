import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from time import perf_counter

from topk.data import read_csv
from topk.native import rank

from . import MODES
from .benchmark import benchmark, make_cost, run_trial
from .model import Partition
from .native import PreparedSelector
from .tcp import endpoint, request, serve_coordinator, serve_source
from .workload import DISTRIBUTIONS, generate


def _config(path):
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else {}


def _sources(values):
    result = {}
    for value in values:
        key, sep, raw_endpoint = value.partition("=")
        if not sep or not key.isascii() or not key.isdecimal():
            raise ValueError("upstream is SOURCE_ID=HOST:PORT")
        key = int(key)
        if key >= 2**32 or key in result:
            raise ValueError("invalid or duplicate source ID")
        result[key] = endpoint(raw_endpoint)
    return result


def _add_mode(parser):
    parser.add_argument("--mode", choices=MODES, default="hybrid")
    parser.add_argument("--k", type=int, default=128)
    parser.add_argument("--chunk", type=int, default=32)


def _selector(enabled):
    return None if enabled else PreparedSelector()


def main():
    parser = argparse.ArgumentParser(description="TopK-NetSHA v3")
    commands = parser.add_subparsers(dest="command", required=True)
    sim = commands.add_parser("simulate", help="run one modeled, oracle-checked query")
    _add_mode(sim)
    sim.add_argument("--profile")
    sim.add_argument("--sources", type=int, default=8)
    sim.add_argument("--rows", type=int, default=2048)
    sim.add_argument("--distribution", choices=DISTRIBUTIONS, default="uniform")
    sim.add_argument("--seed", type=int, default=300)
    sim.add_argument("--attempts", type=int, default=6)
    sim.add_argument("--python-selector", action="store_true")
    source = commands.add_parser("source", help="serve an immutable CSV partition")
    source.add_argument("--bind", type=endpoint, default=("127.0.0.1", 9201))
    source.add_argument("--id", type=int, required=True)
    source.add_argument("--input", type=Path, required=True)
    source.add_argument("--python-selector", action="store_true")
    coordinator = commands.add_parser("coordinator", help="serve distributed queries")
    coordinator.add_argument("--bind", type=endpoint, default=("127.0.0.1", 9200))
    coordinator.add_argument("--upstream", action="append", required=True)
    coordinator.add_argument("--profile")
    coordinator.add_argument("--workers", type=int, default=32)
    client = commands.add_parser("query", help="query a running coordinator")
    _add_mode(client)
    client.add_argument("--connect", type=endpoint, default=("127.0.0.1", 9200))
    client.add_argument("--verify", type=Path)
    for cmd in (source, coordinator, client):
        cmd.add_argument("--timeout", type=float, default=15)
    bench = commands.add_parser("bench", help="execute the network experiment matrix")
    bench.add_argument("--config", default="configs/v3/matrix.json")
    bench.add_argument("--out", required=True)
    bench.add_argument("--limit-seeds", type=int)
    bench.add_argument("--python-selector", action="store_true")
    a = parser.parse_args()
    try:
        if a.command == "source":
            groups = {rows[0].source: rows for rows in read_csv(a.input)}
            if groups and a.id not in groups:
                raise ValueError("source ID not present in CSV")
            serve_source(a.bind, a.timeout, Partition(a.id, groups.get(a.id, ()),
                                                       _selector(a.python_selector)))
            return 0
        if a.command == "coordinator":
            serve_coordinator(a.bind, a.timeout, _sources(a.upstream), make_cost(_config(a.profile)),
                              max_workers=a.workers)
            return 0
        if a.command == "query":
            start = perf_counter()
            outcome, wire = request(a.connect, a.mode, a.k, timeout=a.timeout, chunk=a.chunk)
            elapsed_ms = (perf_counter() - start) * 1000
            if a.verify is not None:
                expected = sorted((r for group in read_csv(a.verify) for r in group), key=rank)[:a.k]
                if outcome.rows != expected:
                    raise ValueError("query disagrees with the full-sort oracle")
            print(json.dumps(dict(**asdict(outcome), worker_application_bytes=wire,
                                  wall_ms=round(elapsed_ms, 6), verified=a.verify is not None)))
            return 0
        if a.command == "bench":
            result = benchmark(_config(a.config), a.out, _selector(a.python_selector),
                               limit=a.limit_seeds, progress=lambda line: print(line, flush=True))
            print(json.dumps(result))
            return 0
        cost = make_cost(_config(a.profile))
        groups = generate(a.sources, a.rows, a.distribution, a.seed)
        selector = _selector(a.python_selector)
        partitions = {source: Partition(source, rows, selector) for source, rows in groups.items()}
        expected = sorted((row for rows in groups.values() for row in rows), key=rank)[:a.k]
        trial = run_trial(partitions, expected, cost, a.seed, a.k, a.mode, chunk=a.chunk,
                          attempts=a.attempts)
        print(json.dumps(trial, indent=2))
        return 0 if trial["ok"] else 2
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"v3: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

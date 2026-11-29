import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from time import perf_counter

from .bench import benchmark, query_trial
from .data import DISTRIBUTIONS, generate, read_csv
from .legacy import receiver_view, replay
from .live import LIVE_MAX_K, address, request, serve_source, serve_switch
from .native import Selector
from .query import MODES, oracle
from .transport import MAX_BATCH


def bounded(lower, upper):
    def parse(value):
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"expected integer: {value}") from exc
        if not lower <= number <= upper:
            raise argparse.ArgumentTypeError(f"expected {lower}..{upper}: {value}")
        return number
    return parse


def probability(value):
    number = float(value)
    if not 0.0 <= number <= 1.0:
        raise argparse.ArgumentTypeError("expected probability 0..1")
    return number


def _solve(args):
    selector = Selector()
    groups = (read_csv(args.input) if args.input else
              generate(args.sources, args.rows, args.distribution, args.seed))
    result, metrics = query_trial(
        selector, groups, args.k, args.mode, seed_size=args.seed_size,
        batch=args.batch, backend=args.backend, seed=args.seed, loss=args.loss,
        duplicate=args.duplicate, window=args.window, attempts=args.attempts,
    )
    print(json.dumps(dict(mode=args.mode, backend=args.backend, k=args.k,
                          sources=len(groups), rows=sum(map(len, groups)),
                          metrics=metrics,
                          result=[asdict(row) for row in result] if result is not None else None),
                     indent=2))
    return 0 if metrics["exact"] else 2


def _legacy():
    traces = []
    for values in ([1, 2, 3, 4, 0, 98, 99, 100], [7]):
        expected = sorted(enumerate(values), key=lambda row: (-row[1], row[0]))[:4]
        forwarded = replay(values, p=2, q=0, k=4)
        traces.append(dict(scores=values, p=2, q=0, k=4, exact=expected,
                           bypass=receiver_view(replay(values, p=2, q=0, k=4, bypass=True), 4),
                           forwarded=forwarded, receiver=receiver_view(forwarded, 4)))
    print(json.dumps(traces, indent=2))
    return 0


def _live(args):
    selector = Selector()
    if args.command == "source":
        groups = read_csv(args.input)
        rows = next((group for group in groups if group[0].source == args.id), [])
        if groups and not rows:
            raise ValueError(f"source ID {args.id} absent from {args.input}")
        serve_source(selector, args.id, rows, address(args.bind), args.timeout)
    elif args.command == "switch":
        serve_switch(selector, [address(peer) for peer in args.upstream],
                     address(args.bind), args.timeout)
    else:
        start = perf_counter()
        rows = request(selector, address(args.connect), args.mode, args.k,
                       args.seed_size, args.timeout)
        wall_ms = (perf_counter() - start) * 1000
        report = dict(mode=args.mode, k=args.k, wall_ms=round(wall_ms, 6),
                      result=[asdict(row) for row in rows])
        if args.verify:
            if rows != oracle(read_csv(args.verify), args.k):
                raise ValueError("TCP query disagrees with the full-sort oracle")
            report["exact"] = True
        print(json.dumps(report, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description="Exact distributed Top-K")
    commands = parser.add_subparsers(dest="command", required=True)
    solve = commands.add_parser("solve", help="run and verify a query with simulated or loopback UDP")
    solve.add_argument("--input", type=Path, help="CSV file with source,id,score columns")
    solve.add_argument("--sources", type=bounded(1, 65535), default=4)
    solve.add_argument("--rows", type=bounded(0, 2**32 - 1), default=4096,
                       help="generated rows per source")
    solve.add_argument("--distribution", choices=DISTRIBUTIONS, default="uniform")
    solve.add_argument("--seed", type=int, default=42)
    solve.add_argument("--mode", choices=MODES, default="progressive")
    solve.add_argument("--k", type=bounded(0, 2**32 - 1), default=100)
    solve.add_argument("--seed-size", type=bounded(0, 2**32 - 1))
    solve.add_argument("--batch", type=bounded(1, MAX_BATCH), default=64)
    solve.add_argument("--backend", choices=("sim", "udp"), default="sim")
    solve.add_argument("--loss", type=probability, default=0.0)
    solve.add_argument("--duplicate", type=probability, default=0.0)
    solve.add_argument("--window", type=bounded(1, 65535), default=32)
    solve.add_argument("--attempts", type=bounded(1, 1000), default=8)
    bench = commands.add_parser("bench", help="run a benchmark matrix")
    bench.add_argument("--config", type=Path, default=Path("configs/benchmark.json"))
    bench.add_argument("--out", type=Path, required=True, help="new output directory")
    commands.add_parser("legacy-demo", help="replay the original lossless control flow")
    source = commands.add_parser("source", help="start one TCP source")
    source.add_argument("--bind", default="127.0.0.1:9101")
    source.add_argument("--input", type=Path, required=True)
    source.add_argument("--id", type=bounded(0, 2**32 - 1), required=True)
    switch = commands.add_parser("switch", help="start a TCP software switch")
    switch.add_argument("--bind", default="127.0.0.1:9100")
    switch.add_argument("--upstream", action="append", required=True)
    client = commands.add_parser("request", help="query a running TCP switch")
    client.add_argument("--connect", default="127.0.0.1:9100")
    client.add_argument("--mode", choices=MODES, default="progressive")
    client.add_argument("--k", type=bounded(0, LIVE_MAX_K), default=100)
    client.add_argument("--seed-size", type=bounded(0, LIVE_MAX_K))
    client.add_argument("--verify", type=Path, help="full CSV for oracle cross-check")
    for role in (source, switch, client):
        role.add_argument("--timeout", type=float, default=10)
    args = parser.parse_args()
    try:
        if args.command == "solve":
            return _solve(args)
        if args.command == "legacy-demo":
            return _legacy()
        if args.command in ("source", "switch", "request"):
            return _live(args)
        config = json.loads(args.config.read_text(encoding="utf-8"))
        print(json.dumps(benchmark(Selector(), config, args.out), indent=2))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(f"topk: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

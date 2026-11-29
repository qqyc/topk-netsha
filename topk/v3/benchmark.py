"""Matched-seed matrix with separate network and local execution measurements."""
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import platform
from statistics import median
from time import perf_counter_ns, process_time_ns
import tracemalloc

from topk.native import rank

from . import MODES
from .cost import Cost, Route
from .engine import solve
from .model import Partition
from .simulation import LinkFailure, SimulatedExchange
from .workload import generate

COUNTERS = ("sent_bytes", "worker_bytes", "client_bytes", "packets", "ack_packets",
            "dropped", "retries")


def make_cost(spec):
    return Cost(Route(**spec.get("route", {})),
                {int(source): Route(**{**spec.get("route", {}), **override})
                 for source, override in spec.get("peers", {}).items()},
                float(spec.get("fabric_mbps", 100)), float(spec.get("wire_price_ms_per_kib", .05)))


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def run_trial(partitions, expected, cost, seed, k, mode, *, attempts=6, window=16,
              chunk=32, backoff=True):
    exchange = SimulatedExchange(partitions, cost, seed=seed, attempts=attempts,
                                 window=window, backoff=backoff)
    wall_start, cpu_start = perf_counter_ns(), process_time_ns()
    outcome = None
    error = ""
    try:
        exchange.open()
        result = solve(exchange, list(partitions), k, mode, cost=cost, chunk=chunk)
        exchange.finish(len(result.rows))
        outcome = result
    except LinkFailure as exc:
        error = str(exc)
    wall_ms = (perf_counter_ns() - wall_start) / 1_000_000
    cpu_ms = (process_time_ns() - cpu_start) / 1_000_000
    if outcome is not None and outcome.rows != expected:
        raise AssertionError(f"query mismatch: {mode=} {seed=} {k=}")
    net = exchange.net
    meta = (dict(plan=outcome.plan, source_rounds=outcome.rounds, candidates=outcome.candidates,
                 requests=outcome.requests, pruned_sources=outcome.pruned_sources,
                 seeded_rows=outcome.seeded_rows) if outcome is not None else
            dict.fromkeys(("plan", "source_rounds", "candidates", "requests", "pruned_sources",
                           "seeded_rows"), ""))
    return dict(ok=int(outcome is not None), error=error, model_ms=round(net.time_ms, 6),
                cpu_ms=round(cpu_ms, 6), wall_ms=round(wall_ms, 6),
                **{key: net.stats[key] for key in COUNTERS}, **meta)


def summaries(rows, mem):
    cases = defaultdict(list)
    for row in rows:
        cases[row["scenario"], row["mode"]].append(row)
    results = []
    for (name, mode), trials in cases.items():
        successful = [row for row in trials if row["ok"]]
        latency = [row["model_ms"] for row in successful]
        total = sum(row["model_ms"] for row in trials)
        actual_wall = sum(row["wall_ms"] for row in trials)
        entry = dict(scenario=name, mode=mode, trials=len(trials), success=len(successful),
                     failed=len(trials) - len(successful),
                     model_qps_serial=round(len(successful) * 1000 / total, 3) if total else 0,
                     host_qps_serial=round(len(successful) * 1000 / actual_wall, 3)
                     if actual_wall else 0,
                     python_peak_bytes=mem.get((name, mode)))
        for p in (50, 95, 99):
            entry[f"p{p}_model_ms"] = percentile(latency, p / 100)
        for name in ("sent_bytes", "worker_bytes", "source_rounds", "candidates", "requests",
                     "pruned_sources", "cpu_ms", "wall_ms"):
            entry[f"median_{name}"] = median(row[name] for row in successful) if successful else None
        entry["mean_cpu_ms"] = (sum(row["cpu_ms"] for row in successful) / len(successful)
                                if successful else None)
        results.append(entry)
    return results


def benchmark(config, out, selector, *, limit=None, progress=print):
    directory = Path(out)
    directory.mkdir(parents=True, exist_ok=False)
    cases = config["scenarios"]
    rows = []
    memory = {}
    with (directory / "trials.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = None
        for scenario in cases:
            name = scenario["name"]
            count = min(limit, scenario["trials"]) if limit else scenario["trials"]
            modes = scenario.get("modes", config.get("modes", MODES))
            if not count or set(modes) - set(MODES) or not modes:
                raise ValueError(f"invalid mode or sample count: {name}")
            cost = make_cost(scenario)
            k = scenario["k"]
            opts = dict(attempts=scenario.get("attempts", 6), window=scenario.get("window", 16),
                        chunk=scenario.get("chunk", 32), backoff=scenario.get("backoff", True))
            for index in range(count):
                seed = scenario.get("first_seed", 300) + index
                groups = generate(scenario["sources"], scenario["rows_per_source"],
                                  scenario["distribution"], seed, skew=scenario.get("skew", 1))
                expected = sorted((row for group in groups.values() for row in group), key=rank)[:k]
                partitions = {source: Partition(source, group, selector)
                              for source, group in groups.items()}
                rotation = index % len(modes)
                ordered_modes = [*modes[rotation:], *modes[:rotation]]
                for mode in ordered_modes:
                    trial = run_trial(partitions, expected, cost, seed, k, mode, **opts)
                    row = dict(scenario=name, seed=seed, mode=mode, k=k, sources=len(groups),
                               records=sum(map(len, groups.values())),
                               distribution=scenario["distribution"], **trial)
                    rows.append(row)
                    if writer is None:
                        writer = csv.DictWriter(handle, fieldnames=row.keys(), lineterminator="\n")
                        writer.writeheader()
                    writer.writerow(row)
                if index == 0:
                    for mode in modes:
                        tracemalloc.start()
                        try:
                            run_trial(partitions, expected, cost, seed, k, mode, **opts)
                            memory[name, mode] = tracemalloc.get_traced_memory()[1]
                        finally:
                            tracemalloc.stop()
            handle.flush()
            progress(f"{name}: {count * len(modes)} queries")
    output = dict(platform=platform.platform(), python=platform.python_version(),
                  selector="python" if selector is None else "cpp", config=config,
                  limit=limit, results=summaries(rows, memory))
    (directory / "summary.json").write_text(json.dumps(output, indent=2) + "\n",
                                            encoding="utf-8", newline="\n")
    return dict(trials=len(rows), verified=sum(row["ok"] for row in rows),
                failed=sum(not row["ok"] for row in rows))

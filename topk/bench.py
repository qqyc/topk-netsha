import csv
from itertools import chain
import json
from pathlib import Path
import platform
from statistics import median
from time import perf_counter_ns

from .data import generate
from .native import METHODS, rank
from .query import MODES, oracle, run
from .transport import Medium, TransferError

STATS = (
    "messages", "control_messages", "input_records", "output_records", "seed_records",
    "suffix_records", "datagrams", "acks", "dropped", "retries", "duplicate_sends",
    "duplicates_received", "wire_bytes", "ingress_wire_bytes", "egress_wire_bytes",
    "rounds", "socket_errors",
)


def query_trial(selector, groups, k, mode, *, expected=None, seed_size=None, batch=64,
                **medium):
    with Medium(**medium) as link:
        start = perf_counter_ns()
        result, error = None, None
        try:
            result = run(selector, link, groups, mode=mode, k=k,
                         batch=batch, seed_size=seed_size)
        except TransferError as exc:
            error = str(exc)
        elapsed = (perf_counter_ns() - start) / 1_000_000
        stats = {key: link.stats[key] for key in STATS}
    if expected is None:
        expected = oracle(groups, k)
    exact = result == expected
    if result is not None and not exact:
        raise AssertionError(f"{mode}: successful query disagrees with oracle")
    metrics = dict(status="error" if error else "ok", exact=int(exact), error=error or "",
                   wall_ms=round(elapsed, 6), **stats)
    return result, metrics


def _network_runs(selector, config):
    for scenario in config:
        spec = dict(scenario)
        name = spec.pop("name")
        sources, rows = spec.pop("sources"), spec.pop("rows_per_source")
        seeds = spec.pop("seeds")
        modes = spec.pop("modes", list(MODES))
        widths = spec.pop("widths", [None])
        distribution = spec.pop("distribution")
        k = spec.pop("k")
        for seed in seeds:
            groups = generate(sources, rows, distribution, seed)
            expected = oracle(groups, k)
            # Rotate mode order by seed to avoid always timing the same mode first.
            runs = [(mode, width) for mode in modes
                    for width in (widths if mode == "progressive" else [None])]
            offset = seed % len(runs)
            for mode, width in runs[offset:] + runs[:offset]:
                _, metrics = query_trial(selector, groups, k, mode, expected=expected,
                                         seed_size=width, seed=seed, **spec)
                yield dict(scenario=name, sources=sources, rows_per_source=rows,
                           distribution=distribution, k=k, seed=seed, mode=mode,
                           width="auto" if width is None else width,
                           backend=spec.get("backend", "sim"),
                           batch=spec.get("batch", 64), window=spec.get("window", 32),
                           loss=spec.get("loss", 0), duplicate=spec.get("duplicate", 0),
                           attempts=spec.get("attempts", 8), **metrics)


def _cpu_runs(selector, config):
    for spec in config:
        rows = list(chain.from_iterable(generate(
            1, spec["n"], spec["distribution"], spec["seed"]
        )))
        expected = sorted(rows, key=rank)[:spec["k"]]
        data = selector.prepare(rows)
        methods = list(METHODS)
        for method in methods:
            _, warmup = selector.time(data, spec["k"], method)
            if warmup != expected:
                raise AssertionError(f"{method}: warm-up mismatch")
        for repeat in range(spec["repeats"]):
            offset = repeat % len(methods)
            for method in methods[offset:] + methods[:offset]:
                elapsed, actual = selector.time(data, spec["k"], method)
                if actual != expected:
                    raise AssertionError(f"{method}: CPU benchmark mismatch")
                yield dict(**spec, repeat=repeat, method=method,
                           cpu_ms=round(elapsed / 1_000_000, 6))


def _write_csv(path, rows):
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def _summary(network, cpu):
    network_groups, cpu_groups = {}, {}
    for row in network:
        network_groups.setdefault((row["scenario"], row["mode"], row["width"]), []).append(row)
    for row in cpu:
        cpu_groups.setdefault((row["name"], row["method"]), []).append(row)
    net_summary = []
    for (scenario, mode, width), rows in sorted(network_groups.items(), key=lambda item: str(item[0])):
        success = [row for row in rows if row["exact"]]
        entry = dict(scenario=scenario, mode=mode, width=width, trials=len(rows),
                     exact_trials=len(success))
        for key in ("wall_ms", "wire_bytes", "ingress_wire_bytes", "egress_wire_bytes",
                    "input_records", "output_records", "datagrams", "retries", "rounds"):
            entry[f"median_{key}"] = median([row[key] for row in success]) if success else None
        net_summary.append(entry)
    return {
        "network": net_summary,
        "cpu": [dict(scenario=name, method=method, trials=len(rows),
                     median_cpu_ms=median(row["cpu_ms"] for row in rows))
                for (name, method), rows in sorted(cpu_groups.items())],
    }


def benchmark(selector, config, out):
    out = Path(out)
    # The three files form one run. A new directory avoids mixing across runs.
    out.mkdir(parents=True, exist_ok=False)
    network = list(_network_runs(selector, config.get("network", [])))
    cpu = list(_cpu_runs(selector, config.get("cpu", [])))
    summary = _summary(network, cpu)
    _write_csv(out / "network.csv", network)
    _write_csv(out / "cpu.csv", cpu)
    (out / "run.json").write_text(json.dumps(
        dict(platform=platform.platform(), processor=platform.processor(),
             python=platform.python_version(), config=config, **summary),
        indent=2,
    ) + "\n", encoding="utf-8")
    return dict(directory=str(out.resolve()), network_trials=len(network), cpu_trials=len(cpu),
                exact_queries=sum(row["exact"] for row in network))

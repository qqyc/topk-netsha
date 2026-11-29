"""Measure TCP queries over two disposable Linux namespaces and bidirectional netem."""
from contextlib import ExitStack, contextmanager
import argparse
import csv
import json
import os
from pathlib import Path
import platform
import selectors
import shlex
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter, sleep

from topk.data import read_csv
from topk.native import rank
from topk.v3.benchmark import percentile
from topk.v3.model import ProtocolError
from topk.v3.tcp import endpoint, request
from topk.v3.workload import generate

ROOT = Path(__file__).resolve().parents[1]
CLOCK = os.sysconf("SC_CLK_TCK") if sys.platform.startswith("linux") else 100


def checked(*cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def namespaced(namespace, *cmd):
    return ("ip", "netns", "exec", namespace, *cmd)


@contextmanager
def network():
    suffix = str(os.getpid())
    hub, edge = "topk3-hub-" + suffix, "topk3-edge-" + suffix
    near, far = "th" + suffix, "te" + suffix
    with ExitStack() as cleanup:
        for ns in (hub, edge):
            checked("ip", "netns", "add", ns)
            cleanup.callback(checked, "ip", "netns", "del", ns)
            checked(*namespaced(ns, "ip", "link", "set", "lo", "up"))
        checked("ip", "link", "add", near, "netns", hub, "type", "veth",
                "peer", "name", far, "netns", edge)
        for namespace, device, address in ((hub, near, "10.249.3.1/30"),
                                           (edge, far, "10.249.3.2/30")):
            checked(*namespaced(namespace, "ip", "addr", "add", address, "dev", device))
            checked(*namespaced(namespace, "ip", "link", "set", "dev", device, "up"))
        yield hub, edge, near, far


def setup_qdisc(hub, edge, near, far, spec):
    for index, (ns, device) in enumerate(((hub, near), (edge, far))):
        params = ["limit", "4096", "delay", f"{spec['rtt_ms']/2:g}ms",
                  "rate", f"{spec['mbps']:g}mbit"]
        if spec.get("loss"):
            params += ["loss", *spec["loss"]]
        params += ["seed", str(spec.get("net_seed", 5150) + index)]
        checked(*namespaced(ns, "tc", "qdisc", "replace", "dev", device, "root", "netem", *params))


def qdisc(hub, edge, near, far):
    total = dict(bytes=0, packets=0, drops=0)
    for ns, device in ((hub, near), (edge, far)):
        entries = json.loads(checked(*namespaced(ns, "tc", "-s", "-j", "qdisc", "show", "dev", device)))
        item = next(entry for entry in entries if entry["kind"] == "netem")
        for key in total:
            total[key] += item.get(key, 0)
    return total


def proc_metrics(processes):
    ticks = current_kib = hwm_kib = 0
    for p in processes:
        table = Path("/proc", str(p.pid), "stat").read_text().rsplit(")", 1)[1].split()
        ticks += int(table[11]) + int(table[12])
        status = Path("/proc", str(p.pid), "status").read_text().splitlines()
        for line in status:
            if line.startswith("VmRSS:"):
                current_kib += int(line.split()[1])
            if line.startswith("VmHWM:"):
                hwm_kib += int(line.split()[1])
    return ticks * 1000 / CLOCK, current_kib, hwm_kib


def readline(process, timeout=30):
    with selectors.DefaultSelector() as poll:
        poll.register(process.stdout, selectors.EVENT_READ)
        if not poll.select(timeout):
            raise TimeoutError("waiting for child output")
    raw = process.stdout.readline()
    if not raw:
        raise RuntimeError(f"child exited ({process.poll()})")
    return raw.strip()


def stop(p):
    if p.poll() is None:
        p.terminate()
    try:
        p.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()


def start(stack, namespace, module, *args, stdin=False):
    p = subprocess.Popen(namespaced(namespace, sys.executable, "-m", module, *args),
                         cwd=ROOT, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, text=True, bufsize=1)
    stack.callback(stop, p)
    ready = readline(p)
    if not ready.startswith("READY "):
        raise RuntimeError(ready)
    return p, ready.split()[1]


def write_dataset(path, groups):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(("source", "id", "score"))
        writer.writerows((row.source, row.id, row.score)
                         for group in groups.values() for row in group)


def client_loop(path, coordinator):
    rows = sorted((r for group in read_csv(path) for r in group), key=rank)
    print("READY client", flush=True)
    for raw in sys.stdin:
        spec = json.loads(raw)
        start = perf_counter()
        try:
            result, application_bytes = request(coordinator, spec["mode"], spec["k"],
                                                timeout=15, chunk=spec["chunk"])
        except (ProtocolError, OSError) as exc:
            data = dict(ok=0, error=str(exc), worker_application_bytes=0,
                        source_rounds=None, plan="")
            wall = (perf_counter() - start) * 1000
        else:
            wall = (perf_counter() - start) * 1000
            if result.rows != rows[:spec["k"]]:
                raise AssertionError("TCP result disagrees with oracle")
            data = dict(ok=1, error="", worker_application_bytes=application_bytes,
                        source_rounds=result.rounds, plan=result.plan)
        print(json.dumps(dict(wall_ms=round(wall, 6), **data)), flush=True)


def one_profile(net, tmp, spec, *, limit, python_selector):
    hub, edge = net[:2]
    setup_qdisc(*net, spec)
    n, k = spec["sources"], spec["k"]
    groups = generate(n, spec["rows_per_source"], spec["distribution"], spec.get("seed", 981))
    dataset = tmp / "dataset.csv"
    write_dataset(dataset, groups)
    profile = tmp / "cost.json"
    profile.write_text(json.dumps(dict(
        route=dict(rtt_ms=spec["rtt_ms"], mbps=spec["mbps"], loss=spec.get("expected_loss", 0)),
        fabric_mbps=spec["mbps"],
    )), encoding="utf-8")
    with ExitStack() as services:
        processes = []
        upstreams = []
        for source in range(n):
            extra = ("--python-selector",) if python_selector else ()
            p, address = start(services, edge, "topk.v3", "source", "--bind", "10.249.3.2:0",
                               "--id", str(source), "--input", str(dataset), *extra)
            processes.append(p)
            upstreams.extend(("--upstream", f"{source}={address}"))
        workloads = [(mode, workers) for workers in spec["workers"] for mode in spec["modes"]]
        coordinators = {}
        for workers in spec["workers"]:
            p, address = start(services, hub, "topk.v3", "coordinator", "--bind", "127.0.0.1:0",
                               "--workers", str(workers), "--profile", str(profile), *upstreams)
            coordinators[workers] = (p, address)
        clients = {w: start(services, hub, "scripts.netem_v3", "--client", str(dataset),
                            "--connect", addr, stdin=True)[0]
                   for w, (_, addr) in coordinators.items()}
        trials = min(spec["trials"], limit) if limit else spec["trials"]
        for repeat in range(trials):
            shift = repeat % len(workloads)
            for mode, workers in workloads[shift:] + workloads[:shift]:
                peer = clients[workers]
                server_pids = [*processes, coordinators[workers][0]]
                cpu_start, _, _ = proc_metrics(server_pids)
                before = qdisc(*net)
                peer.stdin.write(json.dumps(dict(mode=mode, k=k, chunk=32)) + "\n")
                peer.stdin.flush()
                data = json.loads(readline(peer, timeout=35))
                cpu_end, rss, hwm = proc_metrics(server_pids)
                sleep(max(.015, spec["rtt_ms"] / 1000))
                after = qdisc(*net)
                yield dict(scenario=spec["name"], repeat=repeat, mode=mode, workers=workers,
                           server_cpu_ms=round(cpu_end - cpu_start, 4), server_rss_kib=rss,
                           server_hwm_kib_sum=hwm,
                           **{f"qdisc_{key}": after[key] - before[key] for key in after}, **data)


def benchmark(config, out, *, limit, python_selector):
    out.mkdir(parents=True, exist_ok=False)
    trials = []
    with tempfile.TemporaryDirectory(prefix="topk3-netem-") as tmp, network() as net:
        with (out / "trials.csv").open("w", encoding="utf-8", newline="") as f:
            writer = None
            for profile in config["profiles"]:
                for row in one_profile(net, Path(tmp), profile, limit=limit,
                                       python_selector=python_selector):
                    if writer is None:
                        writer = csv.DictWriter(f, fieldnames=row.keys(), lineterminator="\n")
                        writer.writeheader()
                    writer.writerow(row)
                    trials.append(row)
                f.flush()
                print(f"{profile['name']}: finished", flush=True)

    summary = []
    for key in sorted({(r["scenario"], r["mode"], r["workers"]) for r in trials}):
        rows = [r for r in trials if (r["scenario"], r["mode"], r["workers"]) == key]
        good = [r for r in rows if r["ok"]]
        dwell = [r["wall_ms"] for r in good]
        entry = dict(scenario=key[0], mode=key[1], workers=key[2], n=len(rows), ok=len(good),
                     qps_serial=round(len(good) * 1000 / sum(r["wall_ms"] for r in rows), 3))
        entry.update({f"p{p}_ms": percentile(dwell, p / 100) for p in (50, 95, 99)})
        if good:
            for metric in ("worker_application_bytes", "qdisc_bytes", "qdisc_drops",
                           "source_rounds", "server_cpu_ms", "server_rss_kib", "server_hwm_kib_sum"):
                entry[f"median_{metric}"] = median(r[metric] for r in good)
            entry["mean_server_cpu_ms"] = sum(r["server_cpu_ms"] for r in good) / len(good)
        summary.append(entry)
    result = dict(platform=platform.platform(), python=platform.python_version(), proc_clock=CLOCK,
                  selector="python" if python_selector else "cpp", config=config, limit=limit,
                  profiles=summary)
    (out / "summary.json").write_text(json.dumps(result, indent=2) + "\n",
                                      encoding="utf-8", newline="\n")
    print(f"{sum(row['ok'] for row in trials)}/{len(trials)} oracle-verified queries")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/v3/live.json"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--python-selector", action="store_true")
    parser.add_argument("--client", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--connect", type=endpoint, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.client:
        client_loop(args.client, args.connect)
        return
    if not sys.platform.startswith("linux") or os.geteuid() != 0 or args.out is None:
        parser.error("netem requires Linux, network administration privileges, and --out")
    benchmark(json.loads(args.config.read_text(encoding="utf-8")), args.out, limit=args.limit,
              python_selector=args.python_selector)


if __name__ == "__main__":
    main()

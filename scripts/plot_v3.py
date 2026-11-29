"""Render the completed network-model and TCP/netem measurements."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
from matplotlib import pyplot as plt
from matplotlib.ticker import MaxNLocator
import numpy as np

PALETTE = {
    "tree": "#365680", "progressive": "#d18143", "merge": "#8172a5",
    "bounded": "#68a4bd", "adaptive": "#5e9169", "hybrid": "#176353",
}


def label(value):
    return value.replace("-", " ").title().replace("Rtt", "RTT")


def model_figure(path, output):
    metadata = json.loads(path.read_text(encoding="utf-8"))
    cases = ("reference", "high-rtt", "low-bandwidth", "heterogeneous",
             "dominant-source", "anti-seed")
    results = metadata["results"]
    fig, axes = plt.subplots(2, 3, figsize=(11.5, 6.8), layout="constrained")
    axes = axes.ravel()
    for ax, case in zip(axes, cases, strict=True):
        for row in results:
            if row["scenario"] != case or not row["success"]:
                continue
            ax.scatter(row["median_worker_bytes"] / 1024, row["p50_model_ms"], s=58,
                       facecolor="none" if row["mode"] == "hybrid" else PALETTE[row["mode"]],
                       marker="D" if row["mode"] == "hybrid" else "o",
                       edgecolor=PALETTE["hybrid"] if row["mode"] == "hybrid" else "white",
                       linewidth=1.2 if row["mode"] == "hybrid" else .6, alpha=.95)
        ax.set_title(label(case), loc="left", fontsize=11, weight="bold")
        ax.yaxis.set_major_locator(MaxNLocator(5))
        ax.set_xlabel("Worker traffic (KiB)")
        ax.set_ylabel("Modeled P50 (ms)")
        ax.grid(color="#e4e8ed", axis="both", alpha=.65)
        ax.set_axisbelow(True)
    handles = [plt.Line2D([], [], color=c, marker="D" if m == "hybrid" else "o",
                          linestyle="", label=m.title()) for m, c in PALETTE.items()]
    fig.suptitle("Latency and traffic across modeled workloads", fontsize=15, weight="bold")
    fig.legend(handles=handles, loc="outside lower center", ncol=len(handles), frameon=False)
    fig.savefig(output, dpi=180, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def live_figure(path, output):
    data = json.loads(path.read_text(encoding="utf-8"))["profiles"]
    scenarios = list(dict.fromkeys(row["scenario"] for row in data))
    strategies = ("tree", "progressive", "merge", "hybrid")
    bars = np.arange(len(scenarios))
    fig, (left, right) = plt.subplots(1, 2, figsize=(12, 4.4), layout="constrained")
    for index, strategy in enumerate(strategies):
        entries = {(row["scenario"], row["workers"]): row for row in data if row["mode"] == strategy}
        rows = [next((entries[(name, w)] for w in (8, 4) if (name, w) in entries), {})
                for name in scenarios]
        x = bars + (index - 1.5) * .20
        mid = [r.get("p50_ms") for r in rows]
        high = [r.get("p95_ms") for r in rows]
        traffic = [r.get("median_qdisc_bytes") for r in rows]
        visible = [n for n, value in enumerate(mid) if value is not None]
        left.bar(x[visible], [mid[n] for n in visible], width=.18, color=PALETTE[strategy],
                 label=strategy.title())
        left.scatter(x[visible], [high[n] for n in visible], color=PALETTE[strategy],
                     edgecolor="white", s=34, zorder=3)
        right.bar(x[visible], [traffic[n] / 1024 for n in visible], width=.18,
                  color=PALETTE[strategy])
    for ax in (left, right):
        ax.set_xticks(bars, [label(s) for s in scenarios], rotation=25, ha="right")
        ax.grid(axis="y", color="#e4e8ed", alpha=.75)
        ax.set_axisbelow(True)
    left.set_yscale("log")
    left.set_ylabel("Query duration (ms, log scale)")
    left.set_title("Bars show P50, dots show P95", loc="left", fontsize=11)
    right.set_ylabel("Median netem egress bytes (KiB)")
    right.set_title("Both directions of the worker link", loc="left", fontsize=11)
    fig.suptitle("TCP query measurements with Linux netem", fontsize=15, weight="bold")
    legend, labels = left.get_legend_handles_labels()
    fig.legend(legend, labels, loc="outside lower center", ncol=len(labels), frameon=False)
    fig.savefig(output, dpi=180, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=Path("reports/v3/model/summary.json"))
    parser.add_argument("--live", type=Path, default=Path("reports/v3/netem/summary.json"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not args.model.is_file() and not args.live.is_file():
        parser.error("provide a completed model or netem summary")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.model.is_file():
        model_figure(args.model, args.out / "model_tradeoffs.png")
    if args.live.is_file():
        live_figure(args.live, args.out / "netem_latency.png")


if __name__ == "__main__":
    main()

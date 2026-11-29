"""Expected round latency and weighted communication costs for plan selection."""
from dataclasses import dataclass, field
import math

from .wire import request_bytes, response_bytes

MSS = 1152
DATA_OVERHEAD = 48
ACK_BYTES = 48


@dataclass(frozen=True, slots=True)
class Route:
    rtt_ms: float = 1
    mbps: float = 100
    loss: float = 0
    burst_enter: float = 0
    burst_leave: float = 0.5
    burst_loss: float = 0.9

    def __post_init__(self):
        if (not math.isfinite(self.rtt_ms) or self.rtt_ms < 0
                or not math.isfinite(self.mbps) or self.mbps <= 0
                or any(not 0 <= p <= 1 for p in
                       (self.loss, self.burst_enter, self.burst_leave, self.burst_loss))):
            raise ValueError("invalid route profile")


def payloads(length):
    full, tail = divmod(length, MSS)
    return [MSS] * full + ([tail] if tail else []) or [0]


def framed_bytes(size):
    return size + max(1, math.ceil(size / MSS)) * (DATA_OVERHEAD + ACK_BYTES)


@dataclass(frozen=True, slots=True)
class Cost:
    default: Route = field(default_factory=Route)
    peers: dict[int, Route] = field(default_factory=dict)
    fabric_mbps: float = 100
    wire_price_ms_per_kib: float = 0.05

    def __post_init__(self):
        if (not math.isfinite(self.fabric_mbps) or self.fabric_mbps <= 0
                or not math.isfinite(self.wire_price_ms_per_kib)
                or self.wire_price_ms_per_kib < 0):
            raise ValueError("invalid cost profile")

    def route(self, source):
        return self.peers.get(source, self.default)

    def estimate(self, widths, *, hint=False, cutoff=False):
        total_wire = 0.0
        critical_path = 0.0
        for source, width in widths.items():
            route = self.route(source)
            success = max(0.01, (1 - route.loss) ** 2)
            wire = (framed_bytes(request_bytes(cutoff))
                    + framed_bytes(response_bytes(width, hint, hint))) / success
            total_wire += wire
            critical_path = max(critical_path, route.rtt_ms / success
                                + wire * 0.008 / route.mbps)
        return (max(critical_path, total_wire * 0.008 / self.fabric_mbps)
                + self.wire_price_ms_per_kib * total_wire / 1024)

    def prefix_plan(self, sources, k, *, permit_tree):
        tree = dict.fromkeys(sources, k)
        if k <= 1 or len(sources) <= 1:
            return tree
        base = math.ceil(k / len(sources))
        expected = min(k, math.ceil(1.5 * base))
        # Prefer eager transfer when its extra serialization costs less than a
        # second wait for this route. A high-RTT, high-rate peer can rank first.
        eager_order = sorted(sources, key=lambda s: (
            (k - expected) * 0.128 / self.route(s).mbps - self.route(s).rtt_ms, s))
        options = []
        seeds = {base, min(k - 1, base * 2), min(k - 1, max(base, 32))}
        if not permit_tree:
            # Experimental ablation: let certificate hints compensate for
            # the deliberately smaller first-round record budget.
            seeds.add(max(1, base // 2))
        for seed in sorted(seeds - {k}):
            plan = dict.fromkeys(sources, seed)
            for count in range(len(eager_order)):
                if count:
                    plan[eager_order[count - 1]] = k
                remainder = {source: max(0, expected - grant)
                             for source, grant in plan.items() if grant < k}
                cost = self.estimate(plan, hint=True) + self.estimate(remainder, cutoff=True)
                options.append((cost, sum(plan.values()), dict(plan)))
        best, _, plan = min(options, key=lambda item: (item[0], item[1]))
        if permit_tree and self.estimate(tree) <= best:
            return tree
        return plan

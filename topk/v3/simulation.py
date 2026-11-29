"""Discrete-event transport model with per-route and shared directional queues."""
from collections import Counter
from dataclasses import dataclass
import heapq
from itertools import count
import random

from .cost import ACK_BYTES, DATA_OVERHEAD, payloads
from .model import Worker
from .wire import request_bytes, response_bytes

CLIENT = -1


class LinkFailure(RuntimeError):
    """A transfer exceeded its bounded retry budget."""


@dataclass(slots=True)
class Loss:
    route: object
    rng: random.Random
    bad: bool = False

    def dropped(self):
        probability = self.route.burst_loss if self.bad else self.route.loss
        dropped = self.rng.random() < probability
        if self.bad:
            self.bad = self.rng.random() >= self.route.burst_leave
        else:
            self.bad = self.rng.random() < self.route.burst_enter
        return dropped


class Network:
    def __init__(self, cost, *, seed, attempts=6, window=16, backoff=True):
        if not 1 <= attempts <= 32 or not 1 <= window <= 1024:
            raise ValueError("invalid window or retry count")
        self.cost = cost
        self.seed = seed
        self.attempts = attempts
        self.window = window
        self.backoff = backoff
        self.stats = Counter()
        self.time_ms = 0.0
        self._events = []
        self._sequence = count()
        self._queues = {}
        self._losses = {}
        self.error = None

    def at(self, time, callback, *args):
        heapq.heappush(self._events, (time, next(self._sequence), callback, args))

    def progress(self, complete):
        while not self.error and not complete():
            if not self._events:
                raise RuntimeError("network stalled with pending transfers")
            self.time_ms, _, callback, args = heapq.heappop(self._events)
            callback(*args)
        if self.error:
            raise LinkFailure(self.error)

    def drop(self, peer, direction):
        key = peer, direction
        if key not in self._losses:
            seed = self.seed ^ ((peer + 2) * 0x9E3779B1) ^ (int(direction) << 41)
            self._losses[key] = Loss(self.cost.route(peer), random.Random(seed))
        return self._losses[key].dropped()

    def packet(self, peer, up, byte_count, receive, *, ack=False, depart=None):
        link = self.cost.route(peer)
        leaf = (peer, up), link.mbps
        shared = ("fabric", up), self.cost.fabric_mbps
        first, second = (leaf, shared) if up else (shared, leaf)
        self.stats["sent_bytes"] += byte_count
        self.stats["packets"] += 1
        self.stats["ack_packets"] += int(ack)
        self.stats["client_bytes" if peer == CLIENT else "worker_bytes"] += byte_count

        def enqueue(resource):
            identity, rate = resource
            start = max(self.time_ms, self._queues.get(identity, 0.0))
            finish = start + byte_count * 0.008 / rate
            self._queues[identity] = finish
            return finish

        def second_queue():
            finish = enqueue(second)
            if depart is not None:
                depart(finish)
            if self.drop(peer, up):
                self.stats["dropped"] += 1
            else:
                self.at(finish + link.rtt_ms / 2, receive)

        self.at(enqueue(first), second_queue)

    def transfer(self, peer, up, length, callback):
        Flight(self, peer, up, payloads(length), callback).open_window()


class Flight:
    """Ordered delivery of a message after every sequence in a window is ACKed."""

    def __init__(self, net, peer, up, sizes, callback):
        self.net = net
        self.peer = peer
        self.up = up
        self.sizes = sizes
        self.callback = callback
        self.base = 0
        self.pending = {}
        rate = min(net.cost.route(peer).mbps, net.cost.fabric_mbps)
        self.rto = max(0.5, 2 * net.cost.route(peer).rtt_ms + 2 * ACK_BYTES * 0.008 / rate)
        if net.backoff:
            self.rto = max(8.0, self.rto)

    def open_window(self):
        end = min(self.base + self.net.window, len(self.sizes))
        self.pending = dict.fromkeys(range(self.base, end), 1)
        for seq in self.pending:
            self.send(seq, 1)

    def send(self, seq, attempt):
        self.net.stats["retries"] += int(attempt > 1)

        def departed(finished):
            factor = 2 ** min(attempt - 1, 4) if self.net.backoff else 1
            self.net.at(finished + self.rto * factor, self.timeout, seq, attempt)

        def delivered():
            self.net.packet(self.peer, not self.up, ACK_BYTES, lambda: self.ack(seq), ack=True)

        self.net.packet(self.peer, self.up, self.sizes[seq] + DATA_OVERHEAD,
                        delivered, depart=departed)

    def timeout(self, seq, attempt):
        if self.pending.get(seq) != attempt:
            return
        if attempt >= self.net.attempts:
            self.net.error = f"retry budget exhausted for peer {self.peer}"
            return
        self.pending[seq] += 1
        self.send(seq, attempt + 1)

    def ack(self, seq):
        if seq not in self.pending:
            return
        del self.pending[seq]
        if self.pending:
            return
        self.base += self.net.window
        if self.base >= len(self.sizes):
            self.callback()
        else:
            self.open_window()


class SimulatedExchange:
    def __init__(self, partitions, cost, *, seed=0, attempts=6, window=16, backoff=True):
        self.workers = {source: Worker(partition) for source, partition in partitions.items()}
        self.net = Network(cost, seed=seed, attempts=attempts, window=window, backoff=backoff)

    def _client(self, up, length):
        done = []

        def arrived():
            done.append(True)

        self.net.transfer(CLIENT, up, length, arrived)
        self.net.progress(lambda: bool(done))

    def open(self):
        from .tcp import QUERY
        self._client(True, QUERY.size)

    def finish(self, rows):
        from .tcp import RESULT
        from .wire import ROW_BYTES
        self._client(False, RESULT.size + rows * ROW_BYTES)

    def __call__(self, requests):
        completed = {}

        def respond(peer, request):
            response = self.workers[peer].answer(request)
            size = response_bytes(len(response.rows), response.frontier is not None,
                                  response.tail is not None)

            def arrived():
                completed[peer] = response

            self.net.transfer(peer, True, size, arrived)

        for peer, request in requests.items():
            self.net.transfer(peer, False, request_bytes(request.cutoff is not None),
                              lambda peer=peer, request=request: respond(peer, request))
        self.net.progress(lambda: len(completed) == len(requests))
        return completed

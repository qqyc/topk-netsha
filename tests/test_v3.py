from contextlib import ExitStack, contextmanager
from dataclasses import replace
from io import BytesIO
from itertools import product
import random
import socketserver
import threading
import unittest

from topk.native import Record, rank
from topk.query import run as run_v2
from topk.transport import Medium

from topk.v3 import MODES
from topk.v3.benchmark import run_trial
from topk.v3.cost import Cost, Route
from topk.v3.engine import Cursor, Heap, certified_cutoff, solve
from topk.v3.model import Partition, ProtocolError, Request, Worker
from topk.v3.native import PreparedSelector
from topk.v3.p4gate import certified_rule, decode_candidate, encode_candidate, would_prune
from topk.v3.simulation import LinkFailure, Network
from topk.v3.tcp import request, coordinator_session
from topk.v3.wire import (RESPONSE, RESPONSE_MAGIC, decode_request, decode_response,
                           encode_request, encode_response)
from topk.v3.workload import generate


def oracle(groups, k):
    return sorted((row for part in groups.values() for row in part), key=rank)[:k]


def local(groups, k, mode, *, chunk=2, cost=None):
    workers = {source: Worker(Partition(source, rows)) for source, rows in groups.items()}
    return solve(lambda req: {s: workers[s].answer(r) for s, r in req.items()},
                 list(workers), k, mode, chunk=chunk, cost=cost)


@contextmanager
def service(session):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            session(self.request, self.rfile)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02},
                                  daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()


class Exactness(unittest.TestCase):
    def test_exhaustive_small_multisets_and_k(self):
        for scores in product((-1, 0, 1), repeat=5):
            groups = {
                0: [Record(0, i, value) for i, value in enumerate(scores[:2])],
                1: [],
                2: [Record(2, i, value) for i, value in enumerate(scores[2:4])],
                7: [Record(7, 0, scores[4])],
            }
            for k in range(7):
                expected = oracle(groups, k)
                for mode in MODES:
                    self.assertEqual(local(groups, k, mode).rows, expected,
                                     (scores, k, mode))

    def test_random_partition_permutation_and_sparse_signed_ids(self):
        rng = random.Random(621953)
        for case in range(240):
            sources = rng.sample(range(100), rng.randrange(1, 10))
            groups = {s: [Record(s, j, rng.choice((-2**63, 2**63 - 1, rng.randrange(-8, 9))))
                          for j in range(rng.randrange(25))] for s in sources}
            k = rng.randrange(80)
            cost = Cost(Route(rng.choice((.1, 1, 20)), rng.choice((1, 10, 200))),
                        fabric_mbps=rng.choice((1, 20, 200)))
            expected = oracle(groups, k)
            shuffled = {s: rng.sample(groups[s], len(groups[s])) for s in reversed(sources)}
            for mode in MODES:
                result = local(shuffled, k, mode, cost=cost, chunk=rng.randrange(1, 10))
                self.assertEqual(result.rows, expected, (case, mode))

    def test_legacy_v2_proof_small_cases(self):
        selector = PreparedSelector()
        for scores in product((0, 1), repeat=4):
            groups = [list(group) for group in
                      [[Record(1, 9, scores[0]), Record(1, 2, scores[1])],
                       [Record(4, 7, scores[2]), Record(4, 3, scores[3])], []]]
            for k in (0, 1, 2, 4, 9):
                expected = oracle(dict(enumerate(groups)), k)
                for mode in ("tree", "progressive"):
                    with Medium() as link:
                        actual = run_v2(selector, link, groups, mode=mode, k=k, batch=2)
                    self.assertEqual(actual, expected)

    def test_virtual_cutoff_equality_fetches_unmaterialized_kth(self):
        groups = {0: [Record(0, i, 100 - i) for i in range(5)],
                  1: [Record(1, i, 10 - i) for i in range(5)]}
        workers = {source: Worker(Partition(source, part)) for source, part in groups.items()}
        active = {source: Cursor() for source in groups}
        top = Heap(5)
        for source in groups:
            req = Request(1, 0, 5, 0, 1, hint=True)
            msg = workers[source].answer(req)
            active[source].accept(source, req, msg)
            top.add(msg.rows)
        self.assertIsNone(top.cutoff)
        self.assertEqual(certified_cutoff(top, active), oracle(groups, 5)[-1])
        self.assertEqual(local(groups, 5, "adaptive").rows, oracle(groups, 5))

    def test_tail_cutoff_prunes_dominant_partition(self):
        groups = generate(8, 256, "dominant", 4)
        cost = Cost(Route(1, 4), fabric_mbps=4)
        bound = local(groups, 64, "bounded", cost=cost)
        certified = local(groups, 64, "certified", cost=cost)
        adaptive = local(groups, 64, "adaptive", cost=cost)
        self.assertEqual(adaptive.rows, bound.rows)
        self.assertEqual(certified.rows, bound.rows)
        self.assertEqual(certified.seeded_rows, bound.seeded_rows)
        self.assertLess(certified.candidates, bound.candidates)
        self.assertLess(adaptive.candidates, bound.candidates)
        self.assertEqual(adaptive.pruned_sources, 7)

    def test_cost_switches_and_can_mix(self):
        sources = list(range(8))
        high_rtt = Cost(Route(90, 1000), fabric_mbps=1000)
        narrow = Cost(Route(1, 4), fabric_mbps=4)
        self.assertEqual(set(high_rtt.prefix_plan(sources, 128, permit_tree=True).values()),
                         {128})
        self.assertLess(min(narrow.prefix_plan(sources, 128, permit_tree=True).values()), 128)
        mixed_cost = Cost(Route(.1, 1000), {0: Route(3, .15), 1: Route(40, 1000)},
                          fabric_mbps=1000)
        mixed = mixed_cost.prefix_plan(sources, 128, permit_tree=True)
        self.assertIn(128, mixed.values())
        self.assertLess(mixed[0], 128)

    def test_result_requires_every_initial_source(self):
        with self.assertRaisesRegex(ProtocolError, "missing"):
            solve(lambda req: {}, [10], 1, "tree")


class WireTests(unittest.TestCase):
    def setUp(self):
        self.rows = [Record(7, 1, 3), Record(7, 2, -1), Record(7, 3, -5)]
        self.req = Request(17, 0, 3, 0, 1, hint=True)
        self.worker = Worker(Partition(7, self.rows))
        self.answer = self.worker.answer(self.req)

    def test_round_trip_and_duplicate_request(self):
        self.assertEqual(decode_request(BytesIO(encode_request(self.req))), self.req)
        self.assertEqual(decode_response(BytesIO(encode_response(self.answer)), self.req, 7),
                         self.answer)
        self.assertIs(self.worker.answer(self.req), self.answer)
        fetch = Request(17, 3, 3, 1, 2, self.rows[-1], True)
        self.assertEqual(self.worker.answer(fetch).rows, tuple(self.rows[1:]))
        with self.assertRaises(ProtocolError):
            self.worker.answer(self.req)

    def test_invalid_wire_header_and_truncation(self):
        malformed = [
            RESPONSE.pack(b"WRNG", 17, 0, 7, 3, 0, 1, 3),
            RESPONSE.pack(RESPONSE_MAGIC, 18, 0, 7, 3, 0, 1, 3),
            RESPONSE.pack(RESPONSE_MAGIC, 17, 0, 8, 3, 0, 1, 3),
            RESPONSE.pack(RESPONSE_MAGIC, 17, 0, 7, 3, 0, 2**32 - 1, 3),
            RESPONSE.pack(RESPONSE_MAGIC, 17, 0, 7, 3, 0, 1, 4),
            encode_response(self.answer)[:-1],
        ]
        for raw in malformed:
            with self.assertRaises(ProtocolError):
                decode_response(BytesIO(raw), self.req, 7)
        for raw in (b"\x00", encode_request(self.req)[:-1],
                    encode_request(self.req)[:-1] + b"\x80"):
            with self.assertRaises(ProtocolError):
                decode_request(BytesIO(raw))

    def test_tampered_bounds_and_cursor(self):
        for msg in (replace(self.answer, frontier=None), replace(self.answer, tail=None),
                    replace(self.answer, frontier=Record(7, 8, 999)),
                    replace(self.answer, tail=Record(8, 3, -5)),
                    replace(self.answer, rows=(Record(8, 1, 3),))):
            with self.assertRaises(ProtocolError):
                Cursor().accept(7, self.req, msg)
        cursor = Cursor()
        cursor.accept(7, self.req, self.answer)
        fetch = Request(17, 1, 3, 1, 2, hint=True)
        following = self.worker.answer(fetch)
        for msg in (replace(following, offset=0), replace(following, rows=tuple(reversed(following.rows))),
                    replace(following, rows=(self.rows[1], Record(7, 1, -6)))):
            with self.assertRaises(ProtocolError):
                bad = Cursor()
                bad.accept(7, self.req, self.answer)
                bad.accept(7, fetch, msg)
        cursor.accept(7, fetch, following)
        self.assertIsNone(cursor.frontier)


class Transport(unittest.TestCase):
    def test_ack_loss_recovers_and_outage_fails(self):
        class DropFirstAck(Network):
            def __init__(self, cost, attempts=3):
                super().__init__(cost, seed=0, attempts=attempts)
                self.first_ack = True

            def drop(self, peer, up):
                if not up and self.first_ack:
                    self.first_ack = False
                    return True
                return False

        for attempts in (1, 3):
            net = DropFirstAck(Cost(), attempts)
            done = []
            net.transfer(0, True, 11, lambda: done.append(True))
            if attempts == 1:
                with self.assertRaises(LinkFailure):
                    net.progress(lambda: bool(done))
                self.assertFalse(done)
            else:
                net.progress(lambda: bool(done))
                self.assertEqual(net.stats["retries"], 1)

    def test_simulated_burst_and_iid_exact_or_fail(self):
        groups = generate(8, 128, "ties", 193)
        partitions = {s: Partition(s, g) for s, g in groups.items()}
        expected = oracle(groups, 17)
        seen_retry = False
        for seed in range(8):
            cost = Cost(Route(2, 20, .03, .05, .3, .9), fabric_mbps=10)
            for mode in MODES:
                trial = run_trial(partitions, expected, cost, seed, 17, mode, attempts=5)
                self.assertEqual(trial["sent_bytes"], trial["worker_bytes"] + trial["client_bytes"])
                seen_retry |= trial["retries"] > 0
        self.assertTrue(seen_retry)
        outage = run_trial(partitions, expected, Cost(peers={0: Route(loss=1)}),
                           41, 17, "hybrid", attempts=2)
        self.assertEqual(outage["ok"], 0)
        self.assertIn("retry budget", outage["error"])

    def test_backoff_preserves_lossless_fan_in(self):
        groups = generate(48, 512, "uniform", 300)
        cost = Cost(Route(1, 40), fabric_mbps=12)
        partitions = {source: Partition(source, group) for source, group in groups.items()}
        expected = oracle(groups, 128)
        revised = run_trial(partitions, expected, cost, 300, 128, "tree")
        stress = run_trial(partitions, expected, cost, 300, 128, "tree", backoff=False)
        self.assertEqual(revised["ok"], 1)
        self.assertEqual(stress["ok"], 0)
        self.assertEqual(stress["dropped"], 0)

    def test_real_tcp_parallel_fanout_and_validation(self):
        groups = generate(3, 25, "ties", 117)
        barrier = threading.Barrier(len(groups), timeout=3)

        def source(partition):
            def session(peer, reader):
                worker = Worker(partition)
                while (req := decode_request(reader, eof_ok=True)) is not None:
                    if req.step == 0:
                        barrier.wait()
                    peer.sendall(encode_response(worker.answer(req)))
            return session

        with ExitStack() as stack:
            addresses = {s: stack.enter_context(service(source(Partition(s, group))))
                         for s, group in groups.items()}
            address = stack.enter_context(service(lambda peer, reader:
                coordinator_session(addresses, Cost(), 4, 3, peer, reader)))
            for mode in MODES:
                result, wire = request(address, mode, 7, timeout=4, chunk=2)
                self.assertEqual(result.rows, oracle(groups, 7))
                self.assertGreater(wire, 0)


class P4Policy(unittest.TestCase):
    def test_binary_candidate_and_materialized_cutoff(self):
        lowest = Record(0, 0, -2**63)
        cutoff = Record(3, 2, -1)
        winner = Record(4, 0, 2**63 - 1)
        self.assertEqual(decode_candidate(encode_candidate(18, lowest)), (3, 0, 18, lowest))
        self.assertEqual(certified_rule(18, 2, [lowest, winner, cutoff]),
                         "table_add IngressPipe.cutoffs IngressPipe.enforce_cutoff 18 => "
                         "18446744073709551615 3 2 0")
        self.assertTrue(would_prune(lowest, cutoff))
        self.assertTrue(would_prune(Record(3, 3, -1), cutoff))
        self.assertFalse(would_prune(cutoff, cutoff))
        self.assertFalse(would_prune(lowest, cutoff, version=1))
        with self.assertRaises(ValueError):
            certified_rule(18, 3, [winner, cutoff])
        with self.assertRaises(ValueError):
            certified_rule(18, 2, [winner, winner])


if __name__ == "__main__":
    unittest.main()

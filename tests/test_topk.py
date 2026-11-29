from itertools import chain, permutations
from pathlib import Path
import tempfile
import unittest

from topk.bench import query_trial
from topk.data import generate, read_csv
from topk.legacy import receiver_view, replay
from topk.native import Accumulator, METHODS, Record, Selector
from topk.query import MODES, oracle, run
from topk.transport import Frame, Kind, MAX_BATCH, Medium, TransferError, WIRE_RECORD


class SelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.selector = Selector()

    def test_total_order_and_boundaries(self):
        rows = [
            Record(2, 3, 5), Record(1, 9, 5), Record(1, 7, 5),
            Record(1, 2, -(2**63)), Record(0, 0, 2**63 - 1),
            Record(2**32 - 1, 2**32 - 1, 2**32 - 1),
        ]
        for arrangement in permutations(rows[:3]):
            values = list(arrangement) + rows[3:]
            for k in (0, 1, 3, 6, 20):
                for method in METHODS:
                    self.assertEqual(self.selector.select(values, k, method),
                                     oracle([values], k))

    def test_streaming_heap_snapshot_can_continue(self):
        groups = generate(3, 291, "ties", 93)
        heap = Accumulator(self.selector, 12)
        for index, rows in enumerate(groups):
            heap.add(iter(rows))
            self.assertEqual(heap.result(), oracle(groups[:index + 1], 12))
            self.assertEqual(heap.result(), oracle(groups[:index + 1], 12))

    def test_query_matrix_matches_full_sort(self):
        samples = [[], [[], []], [[Record(0, 0, 10)], [], [Record(2, 0, 10)]]]
        samples.extend(generate(4, 17, dist, seed) for seed in (1, 2, 3)
                       for dist in ("uniform", "ties", "skewed", "increasing"))
        for groups in samples:
            for k in (0, 1, 5, 100):
                expected = oracle(groups, k)
                for mode in MODES:
                    widths = (None, 0, 1, 25) if mode == "progressive" else (None,)
                    for width in widths:
                        with self.subTest(mode=mode, k=k, width=width):
                            with Medium(window=3) as link:
                                actual = run(self.selector, link, groups, mode=mode,
                                             k=k, batch=3, seed_size=width)
                            self.assertEqual(actual, expected)

    def test_threshold_prunes_a_skewed_dataset(self):
        groups = generate(8, 100, "skewed", 42)
        base, tree = query_trial(self.selector, groups, 20, "tree", batch=4)
        actual, progressive = query_trial(self.selector, groups, 20, "progressive", batch=4)
        self.assertEqual(base, actual)
        self.assertEqual(tree["input_records"], 160)
        self.assertLess(progressive["input_records"], tree["input_records"])
        self.assertEqual(progressive["output_records"], 20)

    def test_retry_exhaustion_returns_no_result(self):
        groups = generate(2, 8, "uniform", 0)
        result, info = query_trial(self.selector, groups, 4, "progressive", loss=1,
                                   attempts=3)
        self.assertIsNone(result)
        self.assertEqual(info["status"], "error")
        self.assertEqual(info["exact"], 0)
        self.assertEqual(info["retries"], 2)

    def test_real_udp_fault_injection(self):
        groups = generate(4, 25, "ties", 58)
        for mode in MODES:
            actual, info = query_trial(self.selector, groups, 12, mode, backend="udp",
                                       batch=4, loss=0.15, duplicate=0.3,
                                       seed=123, attempts=10)
            self.assertEqual(actual, oracle(groups, 12))
            self.assertGreater(info["retries"], 0)
            self.assertGreater(info["duplicates_received"], 0)
            self.assertEqual(info["socket_errors"], 0)

    def test_transport_can_reuse_endpoints_across_queries(self):
        with Medium(backend="udp") as link:
            for query, distribution in [(1, "ties"), (2, "increasing")]:
                groups = generate(3, 50, distribution, 42)
                self.assertEqual(run(self.selector, link, groups, mode="progressive",
                                     k=5, batch=7, query=query), oracle(groups, 5))
        self.assertEqual(link.stats["output_records"], 10)


class ProtocolTests(unittest.TestCase):
    def test_endian_wire_and_decode_errors(self):
        frame = Frame(1, 2, 0, 1, Kind.DATA, WIRE_RECORD.pack(7, 9, -1))
        self.assertEqual(frame, Frame.decode(frame.encode()))
        self.assertEqual(frame.payload.hex(), "0000000700000009ffffffffffffffff")
        for data in (b"", b"BAD!" + frame.encode()[4:], frame.encode() + bytes(1200),
                     Frame(1, 2, 1, 1, Kind.DATA).encode(),
                     Frame(1, 2, 0, 1, Kind.ACK, b"x").encode()):
            with self.assertRaises(TransferError):
                Frame.decode(data)

    def test_ack_loss_only_retransmits_unconfirmed_frame(self):
        class DropAckOnce(Medium):
            def __init__(self):
                super().__init__(seed=5)
                self.dropped_ack = False

            def _deliver(self, raw, start, end, link, *, ack=False):
                result = super()._deliver(raw, start, end, link, ack=ack)
                if ack and not self.dropped_ack:
                    self.dropped_ack = True
                    return None
                return result

        with DropAckOnce() as link:
            self.assertEqual(link.transfer(1, "source-0", "switch", Kind.DATA,
                                           [b"a", b"b", b"c"]), [b"a", b"b", b"c"])
            self.assertEqual(link.stats["retries"], 1)
            self.assertEqual(link.stats["duplicates_received"], 1)

    def test_windowing_and_datagram_cap(self):
        class RecordingMedium(Medium):
            def __init__(self):
                super().__init__(seed=13, window=4)
                self.sequence = []

            def _deliver(self, raw, start, end, link, *, ack=False):
                if not ack:
                    self.sequence.append(Frame.decode(raw).seq)
                return super()._deliver(raw, start, end, link, ack=ack)

        max_records = WIRE_RECORD.pack(1, 0, -8) * MAX_BATCH
        chunks = [max_records, b"a", b"b", b"c", b"d"]
        with RecordingMedium() as link:
            self.assertEqual(link.transfer(9, "source-0", "switch", Kind.DATA, chunks), chunks)
            self.assertNotEqual(link.sequence, list(range(5)))
            self.assertEqual(link.stats["rounds"], 2)

    def test_csv_rejects_duplicate_and_overflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "records.csv"
            path.write_text("source,id,score\n1,0,9\n0,0,-1\n", encoding="utf-8")
            self.assertEqual(list(chain.from_iterable(read_csv(path))),
                             [Record(0, 0, -1), Record(1, 0, 9)])
            for bad_csv in ("0,1,0\n0,1,1", f"0,1,{2**63}", "0,1,4,5", "0,1"):
                path.write_text(f"source,id,score\n{bad_csv}\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_csv(path)

    def test_legacy_wrong_direction_and_tail_loss(self):
        values = [1, 2, 3, 4, 0, 98, 99, 100]
        forwarded = replay(values, p=2, q=0, k=4)
        self.assertEqual(receiver_view(forwarded, 4), list(enumerate(values[:4])))
        self.assertEqual(replay([7], p=2, q=0, k=4), [])
        self.assertEqual(receiver_view([(0, 7), (100003, 111)], 2), [(0, 7)])


if __name__ == "__main__":
    unittest.main()

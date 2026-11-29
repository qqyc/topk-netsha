"""Framed UDP messages with per-frame acknowledgement and bounded retries."""
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from enum import IntEnum
import random
import socket
from struct import Struct

HEADER = Struct("!4sQIIIB")
WIRE_RECORD = Struct("!IIq")
MAGIC = b"TKV2"
MAX_UDP_PAYLOAD = 1200
MAX_BATCH = (MAX_UDP_PAYLOAD - HEADER.size) // WIRE_RECORD.size
IP_UDP_OVERHEAD = 28


class Kind(IntEnum):
    ACK = 0
    REQUEST = 1
    DATA = 2
    SEED = 3
    THRESHOLD = 4
    SUFFIX = 5
    RESULT = 6


class TransferError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Frame:
    query: int
    message: int
    seq: int
    count: int
    kind: Kind
    payload: bytes = b""

    def encode(self):
        return HEADER.pack(MAGIC, self.query, self.message, self.seq,
                           self.count, self.kind) + self.payload

    @classmethod
    def decode(cls, data):
        if not HEADER.size <= len(data) <= MAX_UDP_PAYLOAD:
            raise TransferError("invalid packet length")
        magic, query, message, seq, count, code = HEADER.unpack_from(data)
        if magic != MAGIC or not count or seq >= count:
            raise TransferError("invalid frame header")
        try:
            kind = Kind(code)
        except ValueError as exc:
            raise TransferError("invalid frame type") from exc
        payload = data[HEADER.size:]
        if kind == Kind.ACK and payload:
            raise TransferError("ACK with payload")
        return cls(query, message, seq, count, kind, payload)

    @property
    def identity(self):
        return self.query, self.message, self.seq, self.count


class Medium:
    def __init__(self, *, backend="sim", seed=0, loss=0, duplicate=0, window=32,
                 attempts=8, timeout=0.25):
        if (backend not in ("sim", "udp") or not 0 <= loss <= 1
                or not 0 <= duplicate <= 1 or window < 1 or attempts < 1
                or timeout <= 0):
            raise ValueError("invalid transport configuration")
        self.backend = backend
        self.random = random.Random(seed)
        self.loss = loss
        self.duplicate = duplicate
        self.window = window
        self.attempts = attempts
        self.timeout = timeout
        self.stats = Counter()
        self._connections = {}
        self._stack = ExitStack()
        self._message = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    def _endpoint(self, role):
        if role not in self._connections:
            sock = self._stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(self.timeout)
            self._connections[role] = sock
        return self._connections[role]

    def _deliver(self, raw, start, end, link, *, ack=False):
        self.stats["datagrams"] += 1
        self.stats["wire_bytes"] += len(raw) + IP_UDP_OVERHEAD
        self.stats[f"{link}_wire_bytes"] += len(raw) + IP_UDP_OVERHEAD
        if ack:
            self.stats["acks"] += 1
        if self.random.random() < self.loss:
            self.stats["dropped"] += 1
            return None
        if self.backend == "sim":
            return raw
        source, receiver = self._endpoint(start), self._endpoint(end)
        try:
            count = source.sendto(raw, receiver.getsockname())
            data, peer = receiver.recvfrom(MAX_UDP_PAYLOAD + 1)
        except OSError:
            self.stats["socket_errors"] += 1
            return None
        if count != len(raw) or peer != source.getsockname():
            raise TransferError("UDP endpoint mismatch")
        return data

    def transfer(self, query, start, end, kind, chunks):
        chunks = chunks or [b""]
        return list(self.iter_transfer(query, start, end, kind, iter(chunks), len(chunks)))

    def iter_transfer(self, query, start, end, kind, chunks, count):
        if not 0 < count < 2**32:
            raise TransferError("invalid message size")
        self._message += 1
        message = self._message
        self.stats["messages"] += 1
        link = "egress" if "receiver" in (start, end) else "ingress"
        if kind in (Kind.REQUEST, Kind.THRESHOLD):
            self.stats["control_messages"] += 1
        for base in range(0, count, self.window):
            end_seq = min(base + self.window, count)
            pending = list(range(base, end_seq))
            frames = {seq: Frame(query, message, seq, count, kind, next(chunks))
                      for seq in pending}
            received = {}
            for attempt in range(self.attempts):
                self.stats["rounds"] += 1
                self.random.shuffle(pending)
                retry = []
                for seq in pending:
                    if attempt:
                        self.stats["retries"] += 1
                    data = frames[seq]
                    raw = data.encode()
                    if len(raw) > MAX_UDP_PAYLOAD:
                        raise TransferError("payload exceeds configured datagram cap")
                    copies = 2 if self.duplicate and self.random.random() < self.duplicate else 1
                    accepted = False
                    for copy in range(copies):
                        if copy:
                            self.stats["duplicate_sends"] += 1
                        frame_bytes = self._deliver(raw, start, end, link)
                        if frame_bytes is None:
                            continue
                        frame = Frame.decode(frame_bytes)
                        if frame.identity != data.identity or frame.kind != kind:
                            raise TransferError("unexpected data frame")
                        if frame.seq in received:
                            if received[frame.seq] != frame.payload:
                                raise TransferError("conflicting duplicate frame")
                            self.stats["duplicates_received"] += 1
                        else:
                            received[frame.seq] = frame.payload
                        ack = Frame(*frame.identity, Kind.ACK)
                        ack_bytes = self._deliver(ack.encode(), end, start, link, ack=True)
                        if ack_bytes is not None:
                            confirmed = Frame.decode(ack_bytes)
                            accepted = accepted or confirmed == ack
                    if not accepted:
                        retry.append(seq)
                pending = retry
                if not pending:
                    break
            if pending:
                raise TransferError(
                    f"{kind.name} {start}->{end}: missing ACK for {len(pending)} frames "
                    f"after {self.attempts} attempts"
                )
            for seq in range(base, end_seq):
                yield received[seq]

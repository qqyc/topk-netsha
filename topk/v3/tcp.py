"""Independent source and coordinator services with concurrent upstream TCP."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass
import secrets
import socket
import socketserver
from struct import Struct
import sys

from . import MODES
from .engine import Outcome, solve
from .model import MAX_K, MAX_SOURCES, ProtocolError, Worker, quality
from .wire import (decode_request, decode_response, encode_request, encode_response,
                   pack_rows, read_exact, read_rows, response_bytes)

QUERY = Struct("!4sQBII")
RESULT = Struct("!4sQIIIIIIIB")
PLANS = ("empty", "tree", "mixed", "seeded", "chunked")


def endpoint(value):
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isascii() or not port.isdecimal() or int(port) > 65535:
        raise ValueError("expected address such as 127.0.0.1:9200")
    return host, int(port)


def connect(address, timeout):
    sock = socket.create_connection(address, timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        sock.close()
        raise
    return sock


@dataclass(slots=True)
class Peer:
    socket: object
    reader: object


class TCPExchange:
    def __init__(self, addresses, *, timeout, max_workers=32):
        self.addresses = addresses
        self.timeout = timeout
        self.pool = ThreadPoolExecutor(max_workers=min(len(addresses), max_workers))
        self.peers = {}
        self.request_bytes = self.response_bytes = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown(wait=True, cancel_futures=True)
        for peer in self.peers.values():
            with ExitStack() as stack:
                stack.enter_context(peer.socket)
                stack.enter_context(peer.reader)

    def _round_trip(self, source, request):
        peer = self.peers.get(source)
        if peer is None:
            with ExitStack() as stack:
                sock = stack.enter_context(connect(self.addresses[source], self.timeout))
                reader = stack.enter_context(sock.makefile("rb"))
                peer = self.peers[source] = Peer(sock, reader)
                stack.pop_all()
        raw = encode_request(request)
        peer.socket.sendall(raw)
        response = decode_response(peer.reader, request, source)
        return response, len(raw)

    def __call__(self, requests):
        pending = {self.pool.submit(self._round_trip, source, request): source
                   for source, request in requests.items()}
        responses = {}
        for future in as_completed(pending):
            source = pending[future]
            try:
                response, request_size = future.result()
            except (OSError, ValueError) as exc:
                for job in pending:
                    job.cancel()
                raise ProtocolError(f"source {source} failed: {exc}") from exc
            responses[source] = response
            self.request_bytes += request_size
            self.response_bytes += response_bytes(len(response.rows), response.frontier is not None,
                                                  response.tail is not None)
        return responses


def source_session(partition, peer, reader):
    worker = Worker(partition)
    while (request := decode_request(reader, eof_ok=True)) is not None:
        peer.sendall(encode_response(worker.answer(request)))


def coordinator_session(addresses, cost, timeout, max_workers, peer, reader):
    initial = reader.read(1)
    if not initial:
        return
    magic, query, mode, k, chunk = QUERY.unpack(initial + read_exact(reader, QUERY.size - 1))
    if magic != b"T3QS" or mode >= len(MODES) or k > MAX_K or not 1 <= chunk <= MAX_K:
        raise ProtocolError("invalid client query")
    with TCPExchange(addresses, timeout=timeout, max_workers=max_workers) as exchange:
        outcome = solve(exchange, list(addresses), k, MODES[mode], cost=cost, chunk=chunk,
                        query=query)
        wire = exchange.request_bytes + exchange.response_bytes
    peer.sendall(RESULT.pack(b"T3RS", query, len(outcome.rows), outcome.rounds,
                             outcome.candidates, outcome.requests, outcome.pruned_sources,
                             outcome.seeded_rows, wire, PLANS.index(outcome.plan)))
    if outcome.rows:
        peer.sendall(pack_rows(outcome.rows))


def serve(bind, timeout, session, *, ready=None):
    if not timeout > 0:
        raise ValueError("timeout must be positive")

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(timeout)
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                session(self.request, self.rfile)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"v3 query failed: {exc}", file=sys.stderr, flush=True)

    with socketserver.ThreadingTCPServer(bind, Handler) as server:
        server.daemon_threads = True
        host, port = server.server_address
        if ready is not None:
            ready(server.server_address)
        else:
            print(f"READY {host}:{port}", flush=True)
        server.serve_forever()


def serve_source(bind, timeout, partition):
    serve(bind, timeout, lambda peer, reader: source_session(partition, peer, reader))


def serve_coordinator(bind, timeout, addresses, cost, *, max_workers=32):
    if (not 1 <= len(addresses) <= MAX_SOURCES or len(set(addresses.values())) != len(addresses)
            or not 1 <= max_workers <= MAX_SOURCES):
        raise ValueError("invalid or duplicate upstream endpoints")
    serve(bind, timeout, lambda peer, reader:
          coordinator_session(addresses, cost, timeout, max_workers, peer, reader))


def request(address, mode, k, *, timeout, chunk=32):
    if not 0 <= k <= MAX_K or mode not in MODES or not 1 <= chunk <= MAX_K:
        raise ValueError("invalid client query")
    query = secrets.randbits(64)
    with connect(address, timeout) as sock, sock.makefile("rb") as reader:
        sock.sendall(QUERY.pack(b"T3QS", query, MODES.index(mode), k, chunk))
        values = RESULT.unpack(read_exact(reader, RESULT.size))
        magic, echoed, count, rounds, candidates, requests, pruned, seeded, wire, plan = values
        if magic != b"T3RS" or echoed != query or count > k or plan >= len(PLANS):
            raise ProtocolError("invalid result header")
        rows = list(read_rows(reader, count))
        if (len({(row.source, row.id) for row in rows}) != count
                or any(quality(a) <= quality(b) for a, b in zip(rows, rows[1:]))):
            raise ProtocolError("invalid result order or repeated identity")
        return Outcome(rows, PLANS[plan], rounds, candidates, requests, pruned, seeded), wire

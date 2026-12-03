"""TCP services for independent source, software switch, and client processes."""
from contextlib import ExitStack
from itertools import islice
import socket
import socketserver
from struct import Struct
import sys

from .native import Accumulator, Record
from .query import MODES, prefix_size, qualifying_suffix
from .transport import WIRE_RECORD

REQUEST = Struct("!4sBII")
COUNT = Struct("!I")
MAGIC = b"TKS2"
AUTO_WIDTH = 2**32 - 1
LIVE_MAX_K = 1_000_000
BLOCK = 256


def address(value):
    host, sep, port = value.rpartition(":")
    if not sep or not host or ":" in host or not port.isdecimal() or int(port) > 65535:
        raise ValueError("expected a hostname or IPv4 address and port, e.g. 127.0.0.1:9001")
    return host, int(port)


def _read(reader, length):
    data = reader.read(length)
    if len(data) != length:
        raise OSError("incomplete TCP message")
    return data


def _request(reader):
    magic, mode, k, width = REQUEST.unpack(_read(reader, REQUEST.size))
    if magic != MAGIC or mode >= len(MODES) or k > LIVE_MAX_K:
        raise ValueError("invalid TCP query")
    return MODES[mode], k, None if width == AUTO_WIDTH else width


def _send_request(sock, mode, k, width):
    if not 0 <= k <= LIVE_MAX_K:
        raise ValueError(f"TCP K must be between 0 and {LIVE_MAX_K}")
    sock.sendall(REQUEST.pack(MAGIC, MODES.index(mode), k,
                              AUTO_WIDTH if width is None else min(k, width)))


def _read_rows(reader, count):
    for offset in range(0, count, BLOCK):
        block = min(BLOCK, count - offset)
        raw = _read(reader, block * WIRE_RECORD.size)
        yield from (Record(*item) for item in WIRE_RECORD.iter_unpack(raw))


def _send_rows(sock, rows, count):
    sock.sendall(COUNT.pack(count))
    rows = iter(rows)
    for offset in range(0, count, BLOCK):
        block = list(islice(rows, min(BLOCK, count - offset)))
        if len(block) != min(BLOCK, count - offset):
            raise OSError("record stream shorter than announced")
        sock.sendall(b"".join(WIRE_RECORD.pack(row.source, row.id, row.score) for row in block))


def _take_count(reader):
    return COUNT.unpack(_read(reader, COUNT.size))[0]


def _send_threshold(sock, row):
    if row is None:
        sock.sendall(b"\x00")
    else:
        sock.sendall(b"\x01" + WIRE_RECORD.pack(row.source, row.id, row.score))


def _read_threshold(reader):
    flag = _read(reader, 1)
    if flag == b"\x00":
        return None
    if flag == b"\x01":
        return Record(*WIRE_RECORD.unpack(_read(reader, WIRE_RECORD.size)))
    raise ValueError("invalid threshold flag")


def _source_session(selector, source_id, rows, peer, reader):
    mode, k, width = _request(reader)
    peer.sendall(COUNT.pack(source_id))
    if mode in ("tree", "progressive"):
        rows = selector.select(rows, k)
    if mode == "progressive":
        width = prefix_size(k, 1, width)
        prefix = rows[:width]
        _send_rows(peer, prefix, len(prefix))
        suffix = qualifying_suffix(rows, width, _read_threshold(reader))
        _send_rows(peer, suffix, len(suffix))
    else:
        _send_rows(peer, rows, len(rows))


def _open(stack, upstream, timeout):
    sock = stack.enter_context(socket.create_connection(upstream, timeout=timeout))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock, stack.enter_context(sock.makefile("rb"))


def _switch_session(selector, upstreams, timeout, peer, reader):
    mode, k, width = _request(reader)
    width = prefix_size(k, len(upstreams), width)
    seen = set()

    def register(source, inbound):
        _send_request(source, mode, k, width)
        source_id = _take_count(inbound)
        if source_id in seen:
            raise ValueError(f"duplicate upstream source ID {source_id}")
        seen.add(source_id)

    if mode == "central":
        peer.sendall(COUNT.pack(len(upstreams)))
        for upstream in upstreams:
            with ExitStack() as stack:
                source, inbound = _open(stack, upstream, timeout)
                register(source, inbound)
                count = _take_count(inbound)
                _send_rows(peer, _read_rows(inbound, count), count)
        return

    reducer = Accumulator(selector, k)
    with ExitStack() as stack:
        active = []
        for upstream in upstreams:
            with ExitStack() as connection:
                source, inbound = _open(connection, upstream, timeout)
                register(source, inbound)
                reducer.add(_read_rows(inbound, _take_count(inbound)))
                if mode == "progressive":
                    stack.enter_context(connection.pop_all())
                    active.append((source, inbound))
        if mode == "progressive":
            prefix = reducer.result()
            threshold = prefix[-1] if k and len(prefix) == k else None
            for source, _ in active:
                _send_threshold(source, threshold)
            for _, inbound in active:
                reducer.add(_read_rows(inbound, _take_count(inbound)))
    result = reducer.result()
    peer.sendall(COUNT.pack(1))
    _send_rows(peer, result, len(result))


def _serve(bind, timeout, session):
    if not timeout > 0:
        raise ValueError("timeout must be positive")

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(timeout)
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                session(self.request, self.rfile)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"query failed: {exc}", file=sys.stderr, flush=True)

    with socketserver.ThreadingTCPServer(bind, Handler) as server:
        server.daemon_threads = True
        host, port = server.server_address
        print(f"READY {host}:{port}", flush=True)
        server.serve_forever()


def serve_source(selector, source_id, rows, bind, timeout):
    _serve(bind, timeout, lambda peer, reader:
           _source_session(selector, source_id, rows, peer, reader))


def serve_switch(selector, upstreams, bind, timeout):
    if not upstreams or len(set(upstreams)) != len(upstreams):
        raise ValueError("provide distinct upstream endpoints")
    _serve(bind, timeout, lambda peer, reader:
           _switch_session(selector, upstreams, timeout, peer, reader))


def request(selector, dest, mode, k, width, timeout):
    with ExitStack() as stack:
        sock, reader = _open(stack, dest, timeout)
        _send_request(sock, mode, k, width)
        segments = _take_count(reader)
        if segments == 0 or (mode != "central" and segments != 1):
            raise ValueError("invalid TCP result segment count")
        reducer = Accumulator(selector, k)
        for _ in range(segments):
            count = _take_count(reader)
            if mode != "central" and count > k:
                raise ValueError("TCP result exceeds K")
            reducer.add(_read_rows(reader, count))
        return reducer.result()

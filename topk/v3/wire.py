"""Versioned binary TCP messages and size accounting for the network model."""
from struct import Struct

from topk.native import Record
from topk.transport import WIRE_RECORD

from .model import MAX_K, ProtocolError, Request, Response

REQUEST = Struct("!4sQIIIIB")
RESPONSE = Struct("!4sQIIIIIB")
REQUEST_MAGIC = b"T3RQ"
RESPONSE_MAGIC = b"T3RP"
ROW_BYTES = WIRE_RECORD.size


def request_bytes(cutoff):
    return REQUEST.size + ROW_BYTES * int(cutoff)


def response_bytes(count, frontier, tail):
    return RESPONSE.size + ROW_BYTES * (count + int(frontier) + int(tail))


def read_exact(reader, length):
    raw = reader.read(length)
    if len(raw) != length:
        raise ProtocolError("truncated message")
    return raw


def read_record(reader):
    return Record(*WIRE_RECORD.unpack(read_exact(reader, ROW_BYTES)))


def pack_rows(rows):
    data = bytearray(len(rows) * ROW_BYTES)
    for index, row in enumerate(rows):
        WIRE_RECORD.pack_into(data, index * ROW_BYTES, row.source, row.id, row.score)
    return data


def read_rows(reader, count):
    raw = read_exact(reader, count * ROW_BYTES)
    return tuple(Record(*row) for row in WIRE_RECORD.iter_unpack(raw))


def encode_request(request):
    request.validate()
    flags = int(request.cutoff is not None) | (2 * int(request.hint))
    data = REQUEST.pack(REQUEST_MAGIC, request.query, request.step, request.k,
                        request.offset, request.grant, flags)
    return data + pack_rows((request.cutoff,)) if request.cutoff is not None else data


def decode_request(reader, *, eof_ok=False):
    first = reader.read(1)
    if not first and eof_ok:
        return None
    if not first:
        raise ProtocolError("truncated request")
    magic, query, step, k, offset, grant, flags = REQUEST.unpack(
        first + read_exact(reader, REQUEST.size - 1))
    if magic != REQUEST_MAGIC or flags & ~3:
        raise ProtocolError("invalid request header")
    cutoff = read_record(reader) if flags & 1 else None
    request = Request(query, step, k, offset, grant, cutoff, bool(flags & 2))
    request.validate()
    return request


def encode_response(response):
    flags = int(response.frontier is not None) | (2 * int(response.tail is not None))
    header = RESPONSE.pack(RESPONSE_MAGIC, response.query, response.step, response.source,
                           response.total, response.offset, len(response.rows), flags)
    extras = tuple(row for row in (response.frontier, response.tail) if row is not None)
    buffer = bytearray(len(header) + ROW_BYTES * (len(response.rows) + len(extras)))
    buffer[:len(header)] = header
    for index, row in enumerate(response.rows):
        WIRE_RECORD.pack_into(buffer, len(header) + index * ROW_BYTES,
                              row.source, row.id, row.score)
    start = len(header) + len(response.rows) * ROW_BYTES
    for index, row in enumerate(extras):
        WIRE_RECORD.pack_into(buffer, start + index * ROW_BYTES, row.source, row.id, row.score)
    return buffer


def decode_response(reader, request, source):
    magic, query, step, peer, total, offset, count, flags = RESPONSE.unpack(
        read_exact(reader, RESPONSE.size))
    if (magic != RESPONSE_MAGIC or flags & ~3 or (flags & 2 and not flags & 1)
            or (flags & 2 and not request.hint)
            or (query, step, peer, offset) != (request.query, request.step, source, request.offset)
            or not count <= request.grant or not offset + count <= total <= min(request.k, MAX_K)
            or bool(flags & 1) != (offset + count < total)):
        raise ProtocolError("invalid response header or length")
    rows = read_rows(reader, count)
    frontier = read_record(reader) if flags & 1 else None
    tail = read_record(reader) if flags & 2 else None
    return Response(query, step, peer, total, offset, rows, frontier, tail)

"""Verify P4 gate semantics inside a disposable Linux network namespace."""
import argparse
from contextlib import ExitStack
import os
import socket
import subprocess
import sys
import time

from topk.native import Record
from topk.v3.p4gate import ETHERTYPE, certified_rule, encode_candidate, would_prune

ETH = b"\x02\0\0\0\0\x01\x02\0\0\0\0\x02"
ETH_HEADER = 14


def until_thrift(proc):
    for _ in range(80):
        if proc.poll() is not None:
            raise RuntimeError("simple_switch exited before the control plane was ready")
        try:
            with socket.create_connection(("127.0.0.1", 9090), timeout=.1):
                return
        except OSError:
            time.sleep(.05)
    raise TimeoutError("BMv2 Thrift endpoint did not become ready")


def frame(epoch, row, *, version=3):
    return (ETH + ETHERTYPE.to_bytes(2, "big") +
            encode_candidate(epoch, row, version=version)).ljust(60, b"\0")


def probe(raw_in, raw_out, message, expected):
    raw_in.send(message)
    deadline = time.monotonic() + .4
    while time.monotonic() < deadline:
        raw_out.settimeout(max(.001, deadline - time.monotonic()))
        try:
            answer = raw_out.recv(2048)
        except TimeoutError:
            break
        if answer[:12] == ETH:
            if expected is None or answer != expected:
                raise AssertionError(f"unexpected egress bytes: {answer.hex()}")
            return
    if expected is not None:
        raise AssertionError("expected egress packet did not arrive")


def tests(args):
    cutoff = Record(1, 5, 0)
    witnesses = [Record(2, 0, 100), cutoff]
    rules = "\n".join((certified_rule(11, 2, witnesses),
                       certified_rule(12, 2, witnesses, discard=True))) + "\n"
    with subprocess.Popen([args.switch, "-i", "0@swleft", "-i", "1@swright", args.json],
                          stdout=subprocess.DEVNULL) as proc:
        try:
            until_thrift(proc)
            time.sleep(.25)
            setup = subprocess.run([args.cli, "--thrift-ip", "127.0.0.1",
                                    "--thrift-port", "9090"], input=rules,
                                   capture_output=True, text=True)
            if setup.returncode or "error" in (setup.stdout + setup.stderr).lower():
                raise RuntimeError(setup.stdout + setup.stderr)
            cases = [
                (11, Record(0, 0, -(2**63)), 3), (11, Record(1, 6, 0), 3),
                (11, Record(2, 5, 0), 3), (11, Record(0, 100, 0), 3),
                (11, cutoff, 3), (11, Record(2, 1, 2**63 - 1), 3),
                (99, Record(2, 1, -2), 3), (11, Record(2, 1, -2), 2),
                (12, Record(2, 1, -2), 3), (12, Record(2, 1, 1), 3),
            ]
            with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as send, \
                    socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as recv:
                send.bind(("inject", 0))
                recv.bind(("observe", 0))
                for epoch, row, version in cases:
                    raw = frame(epoch, row, version=version)
                    pruned = epoch in (11, 12) and would_prune(row, cutoff, version=version)
                    expected = raw
                    if pruned and epoch == 12:
                        expected = None
                    elif pruned:
                        offset = ETH_HEADER + 1
                        expected = raw[:offset] + b"\x01" + raw[offset + 1:]
                    probe(send, recv, raw, expected)
                unrelated = (ETH + b"\x88\xb6").ljust(60, b"\0")
                probe(send, recv, unrelated, unrelated)
            print("BMv2 passed 11 egress checks (signed ranks, ties, epochs, mark, drop, bypass).")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def execute(*command):
    subprocess.run(command, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", required=True)
    parser.add_argument("--switch", default="simple_switch")
    parser.add_argument("--cli", default="simple_switch_CLI")
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        parser.error("BMv2 smoke test needs Linux and network namespace privileges")
    if args.inside:
        tests(args)
        return
    ns = f"topk3-p4-{os.getpid()}"
    with ExitStack() as stack:
        execute("ip", "netns", "add", ns)
        stack.callback(execute, "ip", "netns", "del", ns)
        enter = ("ip", "netns", "exec", ns)
        execute(*enter, "ip", "link", "set", "lo", "up")
        for one, other in (("inject", "swleft"), ("observe", "swright")):
            execute(*enter, "ip", "link", "add", one, "type", "veth", "peer", "name", other)
            for port in (one, other):
                execute(*enter, "ip", "link", "set", port, "up")
        execute(*enter, sys.executable, "-m", "scripts.p4_smoke", "--inside",
                "--json", args.json, "--switch", args.switch, "--cli", args.cli)


if __name__ == "__main__":
    main()

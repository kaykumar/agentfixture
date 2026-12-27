"""The program that runs inside agentfixture's two sidecar containers, started with ``python3 -c <this file>``.

It is self-contained on purpose: standard library only, Python 3.8 or later, no agentfixture imports, so any image
with a Python 3 works. It prints one JSON object per line on stdout (``{"event": "ready", ...}``) for the host to
read with ``docker logs -f``.

``gateway`` mode (the container on the internal network that can also reach the host)::

    sidecar.py gateway --map 8123=172.17.0.1:40001 --map 3128=172.17.0.1:40002

listens on its own internal-network address, port 8123, and forwards each connection to the host's relay at
172.17.0.1:40001. Nothing else: it can't be asked to connect anywhere else.

``local`` mode (the container whose network namespace the agent shares; it is on the internal network only)::

    sidecar.py local --map 8123=agentfixture-gateway:8123 --dns --block-ip 172.30.0.1

listens on 127.0.0.1:8123 (and [::1]:8123 when the kernel has IPv6), so the agent finds the run's services at the
same loopback addresses as on the host, and forwards to the gateway. ``--dns`` answers every DNS query on
127.0.0.1:53 with "no such name" and reports the name, so lookups that ignore the egress proxy show up as findings.
``--block-ip`` adds an ``unreachable`` route for an address (the internal bridge's own address on the host), and
``--no-ipv6`` removes the IPv6 addresses (link-local ones included) from every interface but ``lo``, so the host
can't be reached over ``fe80::`` either. Both need ``NET_ADMIN`` and the ``ip`` command; the results are reported as
``locked`` and ``ipv6`` events.
"""

import argparse
import json
import socket
import struct
import subprocess
import sys
import threading
import time

_print_lock = threading.Lock()


def emit(event, **fields):
    line = json.dumps(dict(event=event, **fields), sort_keys=True)
    with _print_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def pump(src, dst):
    """Copy ``src`` to ``dst`` until EOF, then half-close ``dst`` so the other side sees the end too."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def splice(a, b):
    """Pass bytes both ways between two connected sockets until both directions are done, then close both."""
    t = threading.Thread(target=pump, args=(b, a), daemon=True)
    t.start()
    pump(a, b)
    t.join()
    for s in (a, b):
        try:
            s.close()
        except OSError:
            pass


def parse_map(spec):
    """``"8123=host:40001"`` -> ``(8123, ("host", 40001))``."""
    port, sep, target = spec.partition("=")
    host, _, tport = target.rpartition(":")
    if not sep or not host or not port.isdigit() or not tport.isdigit():
        raise ValueError("--map takes PORT=HOST:PORT, got %r" % spec)
    return int(port), (host.strip("[]"), int(tport))


class Forwarder:
    """Accepts connections on one or more listening sockets and forwards each one to ``target``."""

    def __init__(self, target, connect_timeout=10.0):
        self.target = target
        self.connect_timeout = connect_timeout
        self.sockets = []

    def listen(self, host, port):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        s = socket.socket(family, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            s.listen(128)
        except OSError:
            s.close()
            raise
        self.sockets.append(s)
        return s.getsockname()[1]

    def start(self):
        for s in self.sockets:
            threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    def _accept(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            upstream = socket.create_connection(self.target, timeout=self.connect_timeout)
        except OSError:
            conn.close()
            return
        upstream.settimeout(None)
        splice(conn, upstream)

    def close(self):
        for s in self.sockets:
            try:
                s.close()
            except OSError:
                pass


def read_name(packet, offset):
    """The query name starting at ``offset`` and the offset just past it. Questions don't use compression."""
    labels = []
    while True:
        if offset >= len(packet):
            raise ValueError("truncated name")
        length = packet[offset]
        offset += 1
        if length == 0:
            return ".".join(labels), offset
        if length & 0xC0:
            raise ValueError("compressed name in a question")
        label = packet[offset:offset + length]
        if len(label) != length:
            raise ValueError("truncated label")
        labels.append(label.decode("ascii", "replace"))
        offset += length


def dns_answer(query):
    """``(reply, name)`` for one DNS query: NXDOMAIN for a standard query, NOTIMP for anything else.
    ``(None, None)`` for packets that aren't queries."""
    if len(query) < 12:
        return None, None
    qid, flags, qdcount = struct.unpack(">HHH", query[:6])
    if flags & 0x8000 or qdcount < 1:
        return None, None
    opcode = (flags >> 11) & 0xF
    try:
        name, end = read_name(query, 12)
    except ValueError:
        return struct.pack(">HHHHHH", qid, 0x8000 | (opcode << 11) | 1, 0, 0, 0, 0), None  # FORMERR
    if end + 4 > len(query):
        return struct.pack(">HHHHHH", qid, 0x8000 | (opcode << 11) | 1, 0, 0, 0, 0), None
    rcode = 3 if opcode == 0 else 4
    reply_flags = 0x8000 | (opcode << 11) | (flags & 0x0100) | 0x0080 | rcode
    return struct.pack(">HHHHHH", qid, reply_flags, 1, 0, 0, 0) + query[12:end + 4], name


class DNSServer:
    """Answers every query with "no such name" and reports each name once per second at most."""

    def __init__(self, host="127.0.0.1", port=53):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.port = self.sock.getsockname()[1]
        self._seen = {}

    def start(self):
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                data, peer = self.sock.recvfrom(4096)
            except OSError:
                return
            reply, name = dns_answer(data)
            if reply is None:
                continue
            try:
                self.sock.sendto(reply, peer)
            except OSError:
                pass
            if name:
                now = time.monotonic()
                key = name.lower().rstrip(".")
                if now - self._seen.get(key, -10.0) >= 1.0:  # A and AAAA, and retries, arrive together
                    self._seen[key] = now
                    emit("dns", name=key)

    def close(self):
        self.sock.close()


def block_ip(ip, run=subprocess.run):
    """Make ``ip`` unreachable from this network namespace. Returns ``(ok, error)``."""
    try:
        r = run(["ip", "route", "add", "unreachable", ip + "/32"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        return ("File exists" in err), err  # already there is fine
    return True, ""


def flush_ipv6(run=subprocess.run, interfaces=None):
    """Remove IPv6 addresses from every interface except ``lo``. Returns ``(ok, error)``; no IPv6 at all is ok."""
    names = interfaces if interfaces is not None else [n for _, n in socket.if_nameindex()]
    errors = []
    for name in names:
        if name == "lo":
            continue
        try:
            r = run(["ip", "-6", "addr", "flush", "dev", name], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            errors.append("%s: %s" % (name, e))
            continue
        if r.returncode != 0:
            errors.append("%s: %s" % (name, (r.stderr or r.stdout or "").strip()))
    return not errors, "; ".join(errors)


def own_address():
    """This container's address on the network it was started on (the internal one, for the gateway)."""
    return socket.gethostbyname(socket.gethostname())


def build(args):
    """Bind everything ``args`` asks for. Returns ``(forwarders, dns_server, ready_fields)``."""
    forwarders = []
    ports = []
    if args.mode == "gateway":
        hosts = args.listen or [own_address()]
    else:
        hosts = args.listen or ["127.0.0.1", "::1"]
    for spec in args.map:
        port, target = parse_map(spec)
        fw = Forwarder(target)
        bound = None
        for i, host in enumerate(hosts):
            try:
                bound = fw.listen(host, port)
            except OSError:
                if i == 0 or ":" not in host:  # the first address must work; a missing ::1 is fine
                    for f in forwarders + [fw]:
                        f.close()
                    raise
        forwarders.append(fw)
        ports.append(bound)
    dns = None
    if args.dns:
        dns = DNSServer("127.0.0.1", args.dns_port)
    return forwarders, dns, {"mode": args.mode, "listen": hosts, "ports": ports,
                             "dns": dns.port if dns else None}


def parser():
    p = argparse.ArgumentParser(prog="agentfixture-sidecar")
    p.add_argument("mode", choices=["gateway", "local"])
    p.add_argument("--map", action="append", default=[], metavar="PORT=HOST:PORT")
    p.add_argument("--listen", action="append", default=[], metavar="ADDRESS")
    p.add_argument("--dns", action="store_true")
    p.add_argument("--dns-port", type=int, default=53)
    p.add_argument("--block-ip", action="append", default=[], metavar="IP")
    p.add_argument("--no-ipv6", action="store_true")
    return p


def main(argv=None, forever=True):
    args = parser().parse_args(argv)
    for ip in args.block_ip:
        ok, error = block_ip(ip)
        emit("locked", ip=ip, ok=ok, error=error)
    if args.no_ipv6:
        ok, error = flush_ipv6()
        emit("ipv6", ok=ok, error=error)
    try:
        forwarders, dns, ready = build(args)
    except (OSError, ValueError) as e:
        emit("error", message=str(e))
        return 1
    for fw in forwarders:
        fw.start()
    if dns is not None:
        dns.start()
    emit("ready", **ready)
    while forever:  # pragma: no cover - the container is removed with SIGKILL
        time.sleep(3600)
    return 0


if __name__ == "__main__":  # pragma: no cover - runs inside the container
    sys.exit(main(sys.argv[1:]))

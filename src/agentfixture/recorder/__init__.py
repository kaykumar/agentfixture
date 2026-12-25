"""The recording proxy: requests agent code sends straight to an emulator also land in the run's action log.

Adapters start real emulators and hand agent code their addresses through ``run.environ()``. With recording on
(the default), they hand out the address of a small proxy instead. The proxy forwards everything to the emulator
unchanged and logs each request as an action with ``kind="direct"``, ``actor="agent"`` and a readable name::

    aws.s3.PutObject        {"method": "PUT", "path": "/invoices/2026/01.pdf", "params": {...}}   status 200
    sql.postgres.DELETE     {"sql": "DELETE FROM orders WHERE id = 7", "database": ...}          DELETE 1
    email.smtp.send         {"sender": "agent@example.test", "to": [...], "subject": "Refund"}   250

The adapters' own traffic (starting up, seeding, snapshots, their tools, checks) goes to the emulator directly,
so it never shows up as something the agent did. ``run.direct`` gives the recorded requests as flat records for
checks. Credentials are never logged: auth headers, signatures, passwords in startup messages and SQL, AUTH
exchanges, and query or body fields that look secret are left out or replaced with ``***``.

Covered: HTTP/1.1 (keep-alive, chunked and streamed bodies, ``100-continue``, HEAD, upgrades), cleartext HTTP/2
and gRPC (each call's method and status, read from the frames as they pass), the Postgres wire protocol and SMTP.
Not covered: TLS to the proxy (emulators here speak plain text), gRPC message contents, SMTP after STARTTLS.

Standard library only.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Any, Callable

from . import summaries
from ._net import Address, Listener
from .httpproxy import Call, HTTPProxy
from .pg import PostgresProxy
from .smtp import SMTPProxy
from .summaries import Summarizer, redact


class Recorder:
    """The recording proxies of one component in one run. Each proxy logs into ``run``'s action log as
    ``<component>`` actions named ``<service>.<operation>``. ``stop()`` closes them all."""

    def __init__(self, run: Any, component: str, on_call: Callable[[Call], None] | None = None):
        self.run = run
        self.component = component
        self.on_call = on_call  # e.g. the AWS adapter notes that something changed
        self.proxies: list[Listener] = []
        self._lock = threading.Lock()
        self._queue: deque[Call] = deque()
        self._wake = threading.Event()
        self._writer: threading.Thread | None = None
        self._stopping = False

    def record(self, call: Call) -> None:
        """Append one recorded request to the run's action log, under the run's lock.

        Called from proxy threads. If the lock is busy (a tool call is in progress, perhaps one that runs the very
        agent code making these requests), the entry is queued and a writer thread appends it as soon as the lock
        is free, so a proxy never waits on the run. Entries keep their order either way."""
        if self.on_call is not None:
            try:
                self.on_call(call)
            except Exception:
                pass
        with self._lock:
            self._queue.append(call)
        if not self._drain(blocking=False):
            self._start_writer()
            self._wake.set()

    def _drain(self, blocking: bool) -> bool:
        """Append queued entries; False if the run's lock was busy (non-blocking) and some are left."""
        from ..integrations._common import run_lock

        lock = run_lock(self.run)
        if not lock.acquire(blocking=blocking):
            return False
        try:
            while True:
                with self._lock:
                    if not self._queue:
                        return True
                    call = self._queue.popleft()
                args = redact({"service": call.service, "operation": call.operation, **call.args})
                try:
                    self.run.record(self.component, f"{call.service}.{call.operation}", args, call.result,
                                    call.error, mutating=call.mutating, actor="agent", kind="direct")
                except Exception:  # a listener failing must not stop the recording
                    pass
        finally:
            lock.release()

    def _start_writer(self) -> None:
        with self._lock:
            if self._writer is not None or self._stopping:
                return
            self._writer = threading.Thread(target=self._write, name="agentfixture-recorder-writer", daemon=True)
            self._writer.start()

    def _write(self) -> None:
        while not self._stopping:
            self._wake.wait()
            self._wake.clear()
            self._drain(blocking=True)

    def flush(self) -> None:
        """Append everything still queued (waits for the run's lock)."""
        self._drain(blocking=True)

    def _add(self, proxy: Listener) -> Any:
        with self._lock:
            self.proxies.append(proxy)
        return proxy.start()

    def http(self, target: str | None, service: str, summarize: Summarizer | None = None) -> HTTPProxy:
        """A started HTTP proxy for ``target`` (``http://host:port``; may be set later through ``.target``)."""
        return self._add(HTTPProxy(target, self.record, summarize, service=service))

    def postgres(self, target: Address) -> PostgresProxy:
        return self._add(PostgresProxy(target, self.record))

    def smtp(self, target: Address) -> SMTPProxy:
        return self._add(SMTPProxy(target, self.record))

    def stop(self) -> None:
        with self._lock:
            proxies, self.proxies = self.proxies, []
        for p in proxies:
            p.stop()
        self.flush()
        self._stopping = True
        self._wake.set()


def agent_url(url: str, proxy: HTTPProxy | None) -> str:
    """``url`` (an emulator's base URL, maybe with a path) with its scheme, host and port replaced by the proxy's."""
    if proxy is None:
        return url
    rest = url.split("://", 1)[-1]
    path = rest[rest.index("/"):] if "/" in rest else ""
    return proxy.url + path


__all__ = ["Call", "HTTPProxy", "PostgresProxy", "Recorder", "SMTPProxy", "agent_url", "summaries"]

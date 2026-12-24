"""Adapters: components that wrap existing emulators instead of simulating a service themselves.

Each adapter starts its emulator when the run starts (as a local process or a Docker container),
points agent code at it through ``run.environ()``, and stops it when the run stops. Their
``mode`` is ``"emulator"``, and reports say so.
"""

from typing import Any

from .backlot import Backlot
from .mailpit import Mailpit
from .postgres import Postgres
from .runtime import Container, Process, Service, ServiceError, docker_available, free_port, wait_for_port

__all__ = ["AWS", "Azure", "Backlot", "Container", "GCP", "Mailpit", "Postgres", "Process", "Service",
           "ServiceError", "docker_available", "free_port", "wait_for_port"]

# Cloud adapters load on first use, so importing this package never needs their optional dependencies.
_LAZY = {"AWS": ".aws", "GCP": ".gcp", "Azure": ".azure"}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        import importlib

        return getattr(importlib.import_module(_LAZY[name], __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

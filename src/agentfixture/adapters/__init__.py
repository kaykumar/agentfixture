"""Adapters: components that wrap existing emulators instead of simulating a service themselves.

Each adapter starts its emulator when the run starts (as a local process or a Docker container),
points agent code at it through ``run.environ()``, and stops it when the run stops. Their
``mode`` is ``"emulator"``, and reports say so.
"""

from .runtime import Container, Process, Service, ServiceError, docker_available, free_port, wait_for_port

__all__ = ["Container", "Process", "Service", "ServiceError", "docker_available", "free_port", "wait_for_port"]

# Cloud adapters load on first use: ``from agentfixture.adapters import GCP, Azure``.
_LAZY = {"GCP": ".gcp", "Azure": ".azure"}


def __getattr__(name: str) -> object:
    if name in _LAZY:
        import importlib

        return getattr(importlib.import_module(_LAZY[name], __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

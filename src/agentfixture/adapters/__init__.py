"""Adapters: components that wrap existing emulators instead of simulating a service themselves.

Each adapter starts its emulator when the run starts (as a local process or a Docker container),
points agent code at it through ``run.environ()``, and stops it when the run stops. Their
``mode`` is ``"emulator"``, and reports say so.
"""

from .backlot import Backlot
from .mailpit import Mailpit
from .postgres import Postgres
from .runtime import Container, Process, Service, ServiceError, docker_available, free_port, wait_for_port

__all__ = ["Container", "Process", "Service", "ServiceError", "docker_available", "free_port", "wait_for_port",
           "Backlot", "Mailpit", "Postgres"]

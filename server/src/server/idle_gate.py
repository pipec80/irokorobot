"""One idle gate for every background piece, and the middleware that feeds it (Plan 0093 Task 3).

Iroko has one local model and one person talking to it. A background piece (the diary, the recall
vectors, the document queue) must never make a turn wait behind it: on hardware the first turn
after a start waited 143 s behind the diary's Ollama call (D-29). ADR 0043 decision 8 says it in
three conditions: background reads happen only when idle, meaning *no open conversation, no
request in flight, a quiet period*.

The gate owns the two conditions that live in this process:

* no request in flight (``InFlightMiddleware`` counts them), and
* ``DOCUMENT_QUEUE_QUIET_S`` since the later of start-up and the last turn that ended (a request
  marked by ``heard_nothing`` is no turn).

The third, no open conversation record, is a database read (``has_open_record``), so it stays
with the callers (``conversation_jobs.run_once`` and the document queue): this module imports
nothing from ``server.memory`` or ``server.cognition``.

The quiet period is counted only while the gate is *armed*. The lifespan arms it with
``started`` and disarms it with ``stopped``; a gate nobody armed (a test, a script) is busy only
while a request is in flight. Every time is passed in, so ``is_idle`` never reads the clock.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Callable

    from server.request_context import ASGIApp, Receive, Scope, Send

__all__ = ["PROBE_PATHS", "IdleGate", "InFlightMiddleware", "heard_nothing", "idle_gate"]

#: Liveness and readiness are polled by a supervisor, not asked by a person: they are not turns.
PROBE_PATHS: Final = frozenset({"/health", "/ready"})
#: The key of ``scope["state"]`` that ``heard_nothing`` sets and the middleware reads.
_HEARD_NOTHING: Final = "heard_nothing"
#: The ASGI scope types that are a person (or the robot) talking to the server.
_COUNTED_SCOPES: Final = frozenset({"http", "websocket"})


class IdleGate:
    """Say whether nobody is talking to the robot, so a background piece may use the model.

    Attributes:
        busy: Set while at least one request is in flight, cleared when the last one finishes.
    """

    def __init__(self, quiet_period: timedelta) -> None:
        """Build a disarmed gate with nothing in flight.

        Args:
            quiet_period: How long after start-up, and after the end of a turn, the gate stays
                busy.
        """
        self._quiet_period = quiet_period
        self._in_flight = 0
        self._quiet_since: datetime | None = None
        self.busy = asyncio.Event()

    def started(self, now: datetime) -> None:
        """Arm the gate: the quiet period counts from *now* (the server is starting up)."""
        self._quiet_since = now

    def stopped(self) -> None:
        """Disarm the gate (shutdown): no quiet period is pending and a late turn leaves none."""
        self._quiet_since = None

    def request_started(self) -> None:
        """Count one more request in flight."""
        self._in_flight += 1
        self.busy.set()

    def request_finished(self) -> None:
        """Count one request fewer in flight; the last one clears ``busy``."""
        self._in_flight = max(self._in_flight - 1, 0)
        if self._in_flight == 0:
            self.busy.clear()

    def turn_ended(self, now: datetime) -> None:
        """Start the quiet period again from *now* (ignored while the gate is disarmed)."""
        if self._quiet_since is not None:
            self._quiet_since = now

    def is_idle(self, now: datetime) -> bool:
        """Whether no request is in flight and the quiet period has passed.

        The open-conversation check is the caller's (see the module docstring).

        Args:
            now: The current time, passed in so a test drives it with a fake clock.

        Returns:
            ``True`` when a background piece may start (or go on to its next step).
        """
        if self.busy.is_set():
            return False
        return self._quiet_since is None or now - self._quiet_since >= self._quiet_period


#: The one gate of the process; the lifespan arms it and the middleware feeds it.
idle_gate: Final = IdleGate(timedelta(seconds=settings.document_queue_quiet_s))


def heard_nothing(scope: Scope) -> None:
    """Mark the request as one in which nobody was heard: it does not restart the quiet period.

    House noise reaches the voice routes as an empty or an unclear transcript (Plan 0095, F-16);
    each one restarted the two minutes, so the document queue never read with the robot on.

    Args:
        scope: The request's ASGI scope (``request.scope``).
    """
    scope.setdefault("state", {})[_HEARD_NOTHING] = True


class InFlightMiddleware:
    """Count every request in flight on a gate, until its response is fully sent.

    Pure ASGI, like ``RequestContextMiddleware``: ``BaseHTTPMiddleware`` would return before a
    streaming body ends, and the NDJSON stream of a voice turn would stop counting at its first
    sentence. HTTP and WebSocket connections count; the probes in ``PROBE_PATHS`` and the
    lifespan do not. The count ends in a ``finally``, so an error and a client that hangs up
    end it too.

    Attributes:
        app: The next ASGI application in the stack.
    """

    def __init__(self, app: ASGIApp, gate: IdleGate, clock: Callable[[], datetime]) -> None:
        """Wrap the downstream ASGI application.

        Args:
            app: Next application in the ASGI stack.
            gate: The gate to feed.
            clock: Where the end of a turn reads the time; passed in because this module may not
                import ``server.cognition`` (the wiring passes its ``utc_now``).
        """
        self.app = app
        self._gate = gate
        self._clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one connection, counted in flight unless it is a probe.

        Args:
            scope: ASGI connection scope.
            receive: ASGI receive channel.
            send: ASGI send channel.
        """
        if scope["type"] not in _COUNTED_SCOPES or scope.get("path") in PROBE_PATHS:
            await self.app(scope, receive, send)
            return
        # The one dict every layer below shares, even where Starlette copies the scope.
        state = scope.setdefault("state", {})
        self._gate.request_started()
        try:
            await self.app(scope, receive, send)
        finally:
            self._gate.request_finished()
            if not state.get(_HEARD_NOTHING):
                self._gate.turn_ended(self._clock())

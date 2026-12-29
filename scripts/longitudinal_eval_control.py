"""The scenario's server as a step of the benchmark uses it (Plan 0097, ruling R-50).

A step's ``ERROR`` says nothing was judged, so it needs evidence: a call to the model that the
server's own log says failed, or a failure of the harness while the server is alive. What the
product did wrong on the way (an unclean stop, a command that did not succeed, a background job
that never ended) is kept here or raised, and makes the step a ``FAIL``.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import TYPE_CHECKING, Final

from scripts.longitudinal_eval_inspection import read_export

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from pathlib import Path

    from scripts.harness_process import HarnessServer
    from scripts.longitudinal_eval_inspection import Export

logger = logging.getLogger(__name__)

#: A real model writes a session's summary on the CPU: longer than the harness's default.
_SETTLE_TIMEOUT_S: Final = 300.0
#: The event the server logs for every call to the model that failed (``llm_transport``).
_MODEL_FAILED_EVENT: Final = '"event": "ollama.failed"'
_RECALL_EVENT: Final = '"event": "recall.read"'
#: A recall that could not look, and answers «No me acuerdo de eso» all the same
#: (``server.memory.recall_access``).
_RECALL_BROKEN: Final = ("audit_failed", "search_failed", "history_failed")


class StepFailedError(Exception):
    """The product did not do what a step needs. The message is closed: it holds no text."""

    def __init__(self, reason: str, *, model_may_explain: bool = False) -> None:
        """Say why.

        Args:
            reason: The closed reason.
            model_may_explain: A call to the model that failed during the step makes this an
                ``ERROR`` instead: nothing was judged.
        """
        super().__init__(reason)
        self.model_may_explain = model_may_explain


def model_failures(folder: Path) -> int:
    """How many calls to the model the server's logs say have failed."""
    return sum(
        path.read_text(encoding="utf-8", errors="replace").count(_MODEL_FAILED_EVENT)
        for path in (folder / "logs").glob("*.log")
    )


def recall_failure(folder: Path, request_id: str) -> str | None:
    """How the recall of one request broke, by the server's own log, if it did.

    Args:
        folder: The harness folder.
        request_id: The turn's ``X-Request-ID``.

    Returns:
        ``audit_failed``, ``search_failed`` or ``history_failed``, or ``None``.
    """
    for path in (folder / "logs").glob("*.log"):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            # Both in the text first: another request's line may still be half written.
            if _RECALL_EVENT not in line or request_id not in line:
                continue
            record = json.loads(line)
            outcome = record.get("outcome")
            if record.get("request_id") == request_id and outcome in _RECALL_BROKEN:
                return str(outcome)
    return None


def _unfinished(command: str) -> StepFailedError:
    """A command that never ended: a stuck product, unless the model failed."""
    return StepFailedError(f"{command} did not finish", model_may_explain=True)


class ServerControl:
    """Start, stop and command one scenario's server, noting what did not go well."""

    def __init__(self, server: HarnessServer) -> None:
        """Take the server.

        Args:
            server: The harness over this scenario's folder.
        """
        self.server = server
        #: What the product did wrong in the step under way; the driver empties it.
        self.faults: list[str] = []

    async def start(self) -> None:
        """Start the server.

        Raises:
            StepFailedError: It did not get ready.
        """
        try:
            await self.server.start()
        except RuntimeError as exc:
            logger.warning("The server did not start", exc_info=True)
            raise StepFailedError("the server did not start", model_may_explain=True) from exc

    async def settle(self) -> None:
        """Wait until the background job owes nothing.

        Raises:
            StepFailedError: It never did.
        """
        try:
            await self.server.settle(_SETTLE_TIMEOUT_S)
        except TimeoutError as exc:
            logger.warning("The background work did not finish", exc_info=True)
            reason = "the background work did not finish"
            raise StepFailedError(reason, model_may_explain=True) from exc

    async def stop(self) -> None:
        """Ask the server to stop; a stop that was not clean is a fault."""
        try:
            code = await self.server.stop()
        except RuntimeError:  # it had to be killed
            logger.warning("The server did not stop by itself", exc_info=True)
            self.faults.append("the server did not stop by itself")
            return
        if code != 0:
            self.faults.append(f"the server ended with exit code {code}")

    @contextlib.asynccontextmanager
    async def stopped(self) -> AsyncIterator[None]:
        """The server stopped for ``iroko-admin``, and started again afterwards."""
        await self.stop()
        try:
            yield
        finally:
            await self.start()
            await self.settle()

    async def command(self, *argv: str, answers: Sequence[str]) -> tuple[int | None, list[str]]:
        """Run ``iroko-admin``; anything but exit 0 is a fault.

        Args:
            argv: As typed after ``iroko-admin``; the first names the command.
            answers: What a person would type, in order.

        Returns:
            The exit code, ``None`` when the command did not ask what a person would answer,
            and the lines it printed.

        Raises:
            StepFailedError: It did not finish.
        """
        try:
            code, lines = await self.server.admin(*argv, answers=answers)
        except TimeoutError as exc:
            raise _unfinished(f"iroko-admin {argv[0]}") from exc
        except RuntimeError:
            logger.warning("iroko-admin and its script disagree", exc_info=True)
            self.faults.append(f"iroko-admin {argv[0]} did not ask what a person would answer")
            return None, []
        if code != 0:
            self.faults.append(f"iroko-admin {argv[0]} ended with exit {code}")
        return code, lines

    async def export(self, pin: str) -> Export:
        """The owner's own export, over a copy of the database.

        Args:
            pin: The owner's PIN.

        Returns:
            The rows of each section.

        Raises:
            StepFailedError: ``iroko-admin export`` did not write it.
        """
        try:
            return read_export(await self.server.export_copy(pin=pin))
        except TimeoutError as exc:
            raise _unfinished("iroko-admin export") from exc
        except RuntimeError as exc:
            logger.warning("The export failed", exc_info=True)
            raise StepFailedError("iroko-admin export did not succeed") from exc

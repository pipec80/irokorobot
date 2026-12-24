"""Reachability probe: say whether Ollama answers (Plan 0064, D-6; Plan 0097).

The server starts before Ollama more often than not on a development machine, and the first
turn then answers with the fallback phrase without any hint of why. One ``GET /api/tags`` at
start-up turns that silence into a warning in the log, and ``GET /health`` asks again, quietly,
each time. The probe never raises and never waits longer than its deadline. The HTTP call
itself lives in ``llm_transport`` (the one seam to Ollama, ``tests/unit/test_ollama_seam.py``);
this module owns the policy.

It does **not** detect the cold-start failure seen in the Plan 0063 acceptance: a model that is
still loading answers ``/api/tags`` while its first generation fails. The operator manual says to
warm the model with one ordinary sentence after the start.
"""

import asyncio
import logging

import httpx

from server import llm_transport

logger = logging.getLogger(__name__)

# A total deadline, not httpx's per-phase timeout: a host that accepts the connection and then
# stalls must not delay the start by connect + read.
_PROBE_TIMEOUT_SECONDS = 3.0


async def probe_ollama(
    client: httpx.AsyncClient,
    *,
    deadline_s: float = _PROBE_TIMEOUT_SECONDS,
    quiet: bool = False,
) -> bool:
    """Check once that Ollama answers.

    Args:
        client: The lifecycle-owned HTTP client, open.
        deadline_s: Longest total wait, in seconds.
        quiet: Log nothing when it does not answer: for a caller that is polled and reports
            the result itself.

    Returns:
        ``True`` when ``GET /api/tags`` answers with a success status within the deadline;
        ``False`` otherwise, after one warning that names only the exception class unless
        *quiet*. A malformed ``OLLAMA_URL`` or a stalled host does not propagate.
    """
    try:
        async with asyncio.timeout(deadline_s):
            await llm_transport.check_reachable(client)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError) as exc:
        if not quiet:
            logger.warning(
                "Ollama is not reachable at start-up (%s): replies use the fallback phrase "
                "until it answers",
                type(exc).__name__,
            )
        return False
    return True

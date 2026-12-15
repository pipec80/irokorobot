"""Measure whether Ollama stops generating when its client hangs up (Plan 0093 Task 3, D-29).

The idle gate keeps a background piece from *starting* while a turn is in flight, but a piece
already inside an Ollama call cannot be told to stop: the turn waits behind it. The gate could
cancel that call when a request starts, but only if hanging up frees Ollama at once. This probe
decides it, with numbers only (no prompt, no text, no answer is ever recorded):

1. One throwaway short generation (not timed) loads the model, so the baseline is not a cold load.
2. ``baseline_ms``: one short generation on an otherwise idle Ollama.
3. A long generation starts in the background (what the diary's call looks like to Ollama). A
   short generation is sent while it is still connected, ``WHILE_CONNECTED_AT_S`` after it started
   and concurrently with the hang-up timer, which never waits for it: ``while_connected_ms``
   (``null`` when it did not answer before the hang-up).
4. Exactly ``HANG_UP_AFTER_S`` after the long call started it is cancelled, which closes its
   connection. ``hang_up_at_s`` is the time that really passed, and ``long_still_generating`` says
   whether the call was still running at that moment (not finished, not failed). A short
   generation is sent at once: ``after_hang_up_ms`` (``null`` when it did not answer within
   ``PATIENCE_S``).

``measurement_valid`` is true only when the long call was still generating at the hang-up; if it
had ended by itself or failed, the next request is trivially served and the line says nothing about
Ollama, so ``served_at_once`` is then false. Otherwise ``served_at_once`` is true when step 4
answered within ``SLACK_MS`` of the baseline. ``parallel_serving`` is true when the request of step
3 answered before the hang-up; it only rules out serialization when ``parallel_check_conclusive``
is true (the baseline fits in the window). The cancel is worth building only when
``measurement_valid``, ``served_at_once`` and ``parallel_check_conclusive`` are true and
``parallel_serving`` is false. A line that is not valid, or whose parallel check is not
conclusive, decides nothing: run the probe again. One JSON line goes to ``--out`` (or the
standard output).

Ollama must be up and the model pulled; run it only when nobody is using Ollama (the long
generation occupies it for the seconds of the probe). The model is the diary's
(``CONSOLIDATION_MODEL``, else ``OLLAMA_MODEL``) and the host is ``OLLAMA_URL``.

Usage:
    uv run python scripts/ollama_cancel_probe.py
    uv run python scripts/ollama_cancel_probe.py --out .superpowers/sdd/0093/cancel-probe.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
import logging
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Final

import httpx
from server.settings import settings

from server import llm_transport

if TYPE_CHECKING:
    from collections.abc import Sequence

#: How long after it started the long generation is cancelled, in seconds (Plan 0093 D-29).
HANG_UP_AFTER_S: Final = 2.0
#: When, after the long call started, the "while connected" short generation is sent.
WHILE_CONNECTED_AT_S: Final = 0.2
#: Tokens the long generation may produce: far more than it can finish within the probe.
LONG_TOKENS: Final = 4000
#: Tokens of a short generation, enough to time a served request.
SHORT_TOKENS: Final = 8
#: The longest the long generation may stay connected, in seconds; the probe hangs up long before.
LONG_TIMEOUT_S: Final = 600.0
#: The longest the probe waits for a short generation, in seconds, before it records ``null``.
PATIENCE_S: Final = 20.0
#: The longest the untimed warm-up may take, in seconds: a cold model load on the CPU laptop.
WARM_UP_PATIENCE_S: Final = 180.0
#: How much slower than the baseline a request may be and still count as served at once.
SLACK_MS: Final = 2000
#: A question the model answers at length (for the long call) and in a word (for the short one).
_LONG_PROMPT: Final = "Enumera y explica con detalle cien curiosidades distintas sobre el mar."
_SHORT_PROMPT: Final = "Responde solo: ok"
_MS: Final = 1000


@dataclass(frozen=True)
class ProbeLine:
    """The measurement: times and booleans, never a text.

    Attributes:
        model: The Ollama model of the probe.
        baseline_ms: A short generation on an idle, warm Ollama.
        while_connected_ms: A short generation sent while the long call was connected, or
            ``None`` if it did not answer before the hang-up.
        after_hang_up_ms: A short generation right after the long call was cancelled, or
            ``None`` if it did not answer within ``PATIENCE_S``.
        hang_up_at_s: Seconds that really passed between the start of the long call and its
            cancellation.
        long_still_generating: Whether the long call was still running at the hang-up.
        long_tokens: The token cap of the long generation.
        parallel_serving: Whether Ollama answered before the hang-up, with the long call connected.
        parallel_check_conclusive: Whether the baseline fits in the window of that check, so a
            ``False`` ``parallel_serving`` means serialization and not a slow short request.
        measurement_valid: Whether the long call was still generating at the hang-up.
        served_at_once: Whether the measurement is valid and the request after the hang-up
            answered within ``SLACK_MS`` of the baseline.
    """

    model: str
    baseline_ms: int
    while_connected_ms: int | None
    after_hang_up_ms: int | None
    hang_up_at_s: float
    long_still_generating: bool
    long_tokens: int
    parallel_serving: bool
    parallel_check_conclusive: bool
    measurement_valid: bool
    served_at_once: bool


def _model() -> str:
    """The model the diary summary calls (the one a background piece would be inside of)."""
    return settings.consolidation_model or settings.ollama_model


async def _generate(client: httpx.AsyncClient, prompt: str, tokens: int, timeout_s: float) -> None:
    """Ask Ollama for one non-streaming answer of at most *tokens* tokens and drop it."""
    await llm_transport.ollama_chat(
        client,
        [{"role": "user", "content": prompt}],
        model=_model(),
        options={"num_predict": tokens, "temperature": 0.0},
        timeout=timeout_s,
    )


async def _timed_short(client: httpx.AsyncClient, patience_s: float = PATIENCE_S) -> int | None:
    """Milliseconds a short generation took, or ``None`` if it did not answer in *patience_s*."""
    started = time.perf_counter()
    try:
        async with asyncio.timeout(patience_s):
            await _generate(client, _SHORT_PROMPT, SHORT_TOKENS, patience_s)
    except (TimeoutError, httpx.TimeoutException):
        return None
    return int((time.perf_counter() - started) * _MS)


async def _while_connected(client: httpx.AsyncClient) -> int | None:
    """The short generation sent ``WHILE_CONNECTED_AT_S`` after the long call started."""
    await asyncio.sleep(WHILE_CONNECTED_AT_S)
    return await _timed_short(client)


def _answered(call: asyncio.Task[int | None]) -> int | None:
    """What a finished short call measured; ``None`` if it was cancelled or failed."""
    if call.cancelled() or call.exception() is not None:
        return None
    return call.result()


async def measure(client: httpx.AsyncClient) -> ProbeLine:
    """Run the steps of the module docstring against the running Ollama.

    Args:
        client: An HTTP client the probe owns.

    Returns:
        The measurement.

    Raises:
        RuntimeError: If the warm-up or the baseline does not answer (Ollama is down or the
            model is missing), so nothing else would mean anything.
    """
    if await _timed_short(client, WARM_UP_PATIENCE_S) is None:
        raise RuntimeError("the warm-up generation did not answer: is Ollama up?")
    baseline = await _timed_short(client)
    if baseline is None:
        raise RuntimeError("the baseline generation did not answer: is Ollama up?")
    long_call = asyncio.create_task(_generate(client, _LONG_PROMPT, LONG_TOKENS, LONG_TIMEOUT_S))
    long_started = time.perf_counter()
    connected_call = asyncio.create_task(_while_connected(client))
    await asyncio.sleep(HANG_UP_AFTER_S)
    hang_up_at = time.perf_counter() - long_started
    still_generating = not long_call.done()
    long_call.cancel()
    connected_call.cancel()
    await asyncio.gather(long_call, connected_call, return_exceptions=True)
    after_hang_up = await _timed_short(client)
    while_connected = _answered(connected_call)
    return ProbeLine(
        model=_model(),
        baseline_ms=baseline,
        while_connected_ms=while_connected,
        after_hang_up_ms=after_hang_up,
        hang_up_at_s=round(hang_up_at, 2),
        long_still_generating=still_generating,
        long_tokens=LONG_TOKENS,
        parallel_serving=while_connected is not None,
        parallel_check_conclusive=baseline < (HANG_UP_AFTER_S - WHILE_CONNECTED_AT_S) * _MS,
        measurement_valid=still_generating,
        served_at_once=still_generating
        and after_hang_up is not None
        and after_hang_up <= baseline + SLACK_MS,
    )


async def _run() -> ProbeLine:
    async with httpx.AsyncClient() as client:
        return await measure(client)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the probe and write its one JSON line."""
    parser = argparse.ArgumentParser(description="Does Ollama stop when its client hangs up?")
    parser.add_argument("--out", type=Path, help="append the JSON line here (default: stdout)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    line = json.dumps(asdict(asyncio.run(_run())), sort_keys=True)
    if args.out is None:
        sys.stdout.write(line + "\n")
    else:
        with args.out.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

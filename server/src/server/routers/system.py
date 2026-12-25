"""System endpoints — liveness and health checks."""

from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Request
import httpx

from server import db, stt, tts
from server.ollama_probe import probe_ollama
from server.resources import get_resources
from server.schemas import HealthResponse, ReadyResponse
from server.settings import settings

router = APIRouter(tags=["System"])

# `/health` answers in under 2 s whatever Ollama does (Plan 0097).
_HEALTH_OLLAMA_DEADLINE_S: Final = 1.0


def _open_http_client(request: Request) -> httpx.AsyncClient | None:
    """The lifespan's HTTP client, or ``None`` when there is no open one.

    Liveness also answers before the lifespan has made the client, and after a start that
    failed half way has closed it, so `/health` cannot take `ResourcesDep` as it is.
    """
    try:
        client = get_resources(request).http_client
    except AttributeError:
        return None
    return None if client.is_closed else client


@router.get("/health")
async def health(
    client: Annotated[httpx.AsyncClient | None, Depends(_open_http_client)],
) -> HealthResponse:
    """Liveness check — `200` whenever the HTTP process is accepting requests.

    `ollama` says whether the language model server answered just now; it
    never changes the status code, and `down` is also the answer before
    the server has finished starting. It checks nothing else: not the
    STT/TTS models, not the database, not the lifespan. Use `GET /ready`
    for that. The `vision_enabled` flag is static config reported for
    operators, not a health signal; the robot no longer reads it at start
    (Plan 0089).
    """
    answers = client is not None and await probe_ollama(
        client, deadline_s=_HEALTH_OLLAMA_DEADLINE_S, quiet=True
    )
    return HealthResponse(
        ollama="up" if answers else "down", vision_enabled=settings.vision_enabled
    )


@router.get("/ready")
async def ready(request: Request) -> ReadyResponse:
    """Readiness check — 200 only once the lifespan and every mandatory local
    resource are confirmed, cheaply, with no network or model call (Plan 0040).

    Distinct from `/health`: liveness proves the process answers requests;
    readiness proves it can actually serve one. `MEMORY_ENABLED=false` never
    opens a database connection, so the DB probe only runs when memory is on.
    Vision is always optional and is never part of this check.

    Args:
        request: Raw ASGI request, used only to read `app.state.ready`.

    Returns:
        `ReadyResponse` on success.

    Raises:
        HTTPException: 503 if the lifespan has not completed successfully,
            or a mandatory resource is not currently loaded/open.
    """
    if not getattr(request.app.state, "ready", False):
        raise HTTPException(status_code=503, detail="Lifespan has not completed")
    if not stt.is_loaded():
        raise HTTPException(status_code=503, detail="STT model not loaded")
    if not tts.is_loaded():
        raise HTTPException(status_code=503, detail="TTS voice not loaded")
    if settings.memory_enabled and not db.is_open():
        raise HTTPException(status_code=503, detail="Database not open")
    return ReadyResponse()

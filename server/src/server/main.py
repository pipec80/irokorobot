"""FastAPI application entrypoint — assembles routers and starts the server."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
import importlib.metadata
import logging
import signal
import sys

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
import httpx
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
import uvicorn

from server import stt, tts
from server.backup import job as backup_job
from server.backup.restore import start_refusal
from server.backup.run import remove_leftover_staging
from server.chat_ui import mount_chat_ui
from server.cognition.clock import utc_now
from server.cognition.owner_authentication import owner_unlock_service
from server.db import close_db, open_db, run_migrations
from server.exceptions import VisionError
from server.idle_gate import InFlightMiddleware, idle_gate
from server.llm_transport import ollama_address
from server.logging_setup import configure_logging
from server.memory import (
    candidates,
    conversation_jobs,
    deletion_register,
    document_queue,
    recall_index,
    retention,
)
from server.ollama_probe import probe_ollama
from server.request_context import RequestContextMiddleware
from server.resources import AppResources
from server.routers import auth, chat, system, transcribe, vision
from server.settings import Settings, settings
from server.vision import faces
from server.voice import speaker_embedding

logger = logging.getLogger(__name__)

# General-purpose bound for the lifecycle-owned client — Ollama calls that
# need longer than this override the read timeout per request (see
# llm_transport.py); nothing else this client is used for should ever take
# this long.
_HTTP_CLIENT_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
_HTTP_CLIENT_LIMITS = httpx.Limits(max_connections=10, max_keepalive_connections=5)

# Tag descriptions for the generated OpenAPI docs (Plan 0040) — without
# this, Swagger UI groups routes under a bare, undocumented heading.
_OPENAPI_TAGS = [
    {"name": "System", "description": "Liveness (`/health`) and readiness (`/ready`) checks."},
    {
        "name": "Auth",
        "description": (
            "Loopback-only local owner PIN unlock and face enrollment/revocation. "
            "Never trusts a proxy-forwarded header."
        ),
    },
    {"name": "Chat", "description": "Local text-only conversation turns."},
    {
        "name": "Audio",
        "description": (
            "Voice turns: transcribe speech, generate a response, synthesize it — "
            "classic and sentence-streaming variants."
        ),
    },
    {
        "name": "Vision",
        "description": "Scene description, face enrollment, and visual dialogue.",
    },
]


async def _warm_up(name: str, load: Callable[[], Awaitable[None]]) -> None:
    """Attempt optional startup loading, preserving lazy retry and its cool-down.

    Args:
        name: Human label of the model, for the warning.
        load: Coroutine function that loads one model.
    """
    try:
        await load()
    except (VisionError, speaker_embedding.SpeakerBackendError) as exc:
        logger.warning(
            "%s warm-up failed; lazy retry remains available (%s)", name, type(exc).__name__
        )


async def _open_database(stack: AsyncExitStack, cfg: Settings) -> None:
    """Open and migrate the database, and settle what the previous process left.

    Args:
        stack: The lifespan's exit stack; it closes the database.
        cfg: The runtime settings.

    Raises:
        RuntimeError: When a backup is due before a migration and cannot be made.
    """
    await open_db()
    stack.push_async_callback(close_db)
    if cfg.backup_enabled:
        # Saves the database as it is before a migration touches it; a failure stops the start
        # (Plan 0097).
        await backup_job.backup_before_migration(now=utc_now())
    await run_migrations()
    # Before any request: every deletion for good a restored database still holds is applied
    # again (Plan 0086 D-12); an unreadable register stops the start.
    await deletion_register.replay_register()
    # Before any request: offers of the previous process return to `proposed`, with the switch
    # off every live candidate value is voided, and the write-ahead log is truncated either way
    # (a checkpoint the previous process owed is forgotten).
    await candidates.reset_for_startup(utc_now(), enabled=cfg.memory_candidates_enabled)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Own every long-lived resource for exactly one request-serving period.

    Resources are entered in acquisition order through one `AsyncExitStack`,
    so a failure partway through startup (e.g. TTS preload after the HTTP
    client already opened) still unwinds everything already acquired, in
    reverse order — nothing leaks on a partial failure. `_app.state.ready`
    is `True` only between a fully successful startup and the start of
    shutdown; `_app.state.resources` exists as soon as the HTTP client does,
    even if a later startup step then fails.

    Reads its runtime configuration from `_app.state.settings` (set by
    `create_app`), so `create_app(Settings(memory_enabled=False))` and
    friends drive lifespan behaviour without mutating the module global.
    """
    cfg = _app.state.settings
    if cfg.uvicorn_workers != 1:
        raise RuntimeError(
            "Owner unlock grants are process-local: UVICORN_WORKERS must be 1, "
            f"got {cfg.uvicorn_workers}."
        )
    logger.info("OMNiBot 2000 starting — loading models...")

    async with AsyncExitStack() as stack:
        http_client = await stack.enter_async_context(
            httpx.AsyncClient(timeout=_HTTP_CLIENT_TIMEOUT, limits=_HTTP_CLIENT_LIMITS)
        )
        _app.state.resources = AppResources(
            http_client=http_client,
            owner_unlock_service=owner_unlock_service,
        )

        stt.preload()
        tts.preload()
        if cfg.face_authentication_enabled:
            await _warm_up("Face model", faces.warm_up)
        if cfg.speaker_authentication_enabled:
            await _warm_up("Speaker model", speaker_embedding.warm_up)
        # Only warns: a server that starts before Ollama still starts (Plan 0064).
        ollama_answers = await probe_ollama(http_client)
        # Arm the idle gate before any background job starts: the first tick runs as soon as its
        # job does, and an unarmed gate would let it call the model (D-29, pinned by a test).
        # The quiet period counts from this instant, not from the server being ready.
        idle_gate.started(utc_now())
        stack.callback(idle_gate.stopped)
        # A restore may be replacing the data folder, or have left it half way (Plan 0097):
        # nothing of it is touched then. Looked at here, right before the folder is used.
        if refusal := start_refusal():
            raise RuntimeError(refusal)
        # A backup killed half way leaves a copy that may hold faces and voices (Plan 0097): it
        # goes at every start, whatever the switches, before anything can stage a new one.
        await remove_leftover_staging()

        if cfg.memory_enabled:
            await _open_database(stack, cfg)
            if cfg.backup_enabled:
                # Pushed first of the jobs, so it stops last: a stop that waits for restic waits
                # with the other jobs already stopped, and the database still open (Plan 0097).
                backup_job.start_background_job()
                stack.push_async_callback(backup_job.stop_background_job)
            retention.start_background_job()
            stack.push_async_callback(retention.stop_background_job)
            if cfg.conversation_record_enabled:
                # Closes a segment a stopped server left open, then writes the diary while
                # nobody is talking (Plan 0076).
                conversation_jobs.start_background_job(http_client)
                stack.push_async_callback(conversation_jobs.stop_background_job)
            if cfg.document_queue_enabled and cfg.documents_enabled:
                # Takes the files of the inbox and reads the queued documents in batches while
                # nobody is talking; a turn cuts a batch short (Plan 0093). Off: byte-identical.
                # With documents off no file is taken either.
                # The queue never imports the speech module: the server's own Whisper is injected
                # (ADR 0031 decision 11), so a recording's windows are heard by it, and only idle; so is the
                # shared HTTP client the store fits sections through.
                document_queue.start_queue(
                    transcribe=stt.transcribe_recording_window, http_client=http_client
                )
                stack.push_async_callback(document_queue.stop_queue)
            if cfg.recall_enabled:
                # The first recall after a restart must not pay the cold load (ADR 0028 d. 10).
                await _warm_up("Embedding model", partial(recall_index.warm_up, http_client))
            logger.info("Brain memory enabled: %s", cfg.brain_db_path)
        else:
            logger.info("Memory disabled via MEMORY_ENABLED")
            if cfg.backup_enabled:
                logger.warning(
                    "BACKUP_ENABLED está activo pero MEMORY_ENABLED no: no se hacen respaldos "
                    "automáticos.",
                    extra={"event": "backup.memory_off"},
                )

        _app.state.ready = True
        # The last line an operator reads: it repeats that Ollama did not answer the probe.
        level, ollama_note = logging.INFO, ""
        if not ollama_answers:
            level = logging.WARNING
            ollama_note = (
                f" | Ollama no responde en {ollama_address()}: "
                "levanta los servicios con «just services»"
            )
        logger.log(
            level,
            "OMNiBot server ONLINE ✅ — listening on http://%s:%d "
            "| health: GET /health | memory: %s | LLM: %s%s",
            cfg.server_host,
            cfg.server_port,
            "on" if cfg.memory_enabled else "off",
            cfg.llm_provider,
            ollama_note,
        )
        yield
        _app.state.ready = False
        logger.info("OMNiBot 2000 shutting down.")


async def _validation_error_without_input(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Return a 422 that names the broken rule but never echoes the value.

    FastAPI's default validation body includes an ``input`` field carrying the
    rejected value verbatim. For `POST /auth/owner/unlock` that value is a
    candidate PIN, so the default response would hand a credential back to the
    caller and into any proxy log. The rule and its location are enough for a
    client to fix its request (Plan 0033).

    Args:
        _request: Unused; the handler never inspects the request.
        exc: The validation error raised while parsing the request body.

    Returns:
        A 422 whose errors keep ``type``, ``loc`` and ``msg`` only.
    """
    redacted = [
        {key: value for key, value in error.items() if key in {"type", "loc", "msg"}}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": redacted})


def create_app(app_settings: Settings | None = None) -> FastAPI:
    """Compose the FastAPI application: logging, middleware, routers, lifespan.

    Configuring logging is the first thing this does. This module also builds
    its default `app` at import time for `server.main:app`, so importing
    `server.main` runs this once — including creating the log directory when
    `LOG_TO_FILE` is on. Build any other instance with `create_app(Settings(...))`
    for isolation.

    Args:
        app_settings: Configuration for this app instance. Defaults to the
            module-global `settings` singleton (the production path). Pass a
            distinct `Settings` for test isolation — the value is stored on
            `app.state.settings` and read by `lifespan`, so a
            `create_app(Settings(memory_enabled=False))` genuinely skips the
            database with no global mutation (Plan 0048). Modules other than
            `main`/`lifespan` still read the global `settings`; a full
            settings-injection refactor is deliberately out of scope.

    Returns:
        A fully assembled, not-yet-started `FastAPI` instance. Resource
        construction (the HTTP client, DB, background jobs) is the
        lifespan's job, not this factory's — building the app object never
        opens a resource.
    """
    cfg = app_settings or settings
    configure_logging(cfg)

    new_app = FastAPI(
        title="OMNiBot 2000 Core API",
        description=(
            "Core API of the robotic brain. Handles perception (Audio/Vision), "
            "semantic memory, and LLM inference."
        ),
        # The real installed package version, not a hand-maintained literal
        # that drifts from pyproject.toml (Plan 0040).
        version=importlib.metadata.version("server"),
        openapi_tags=_OPENAPI_TAGS,
        lifespan=lifespan,
    )
    # Read by `lifespan` — the only settings seam this factory owns.
    new_app.state.settings = cfg
    # "Not started" is a state, not a missing attribute: `lifespan`'s failure path and
    # `/ready` both read it.
    new_app.state.ready = False
    new_app.add_middleware(GZipMiddleware, minimum_size=1000)
    # `FastAPI(...)` does not accept `max_body_size` — only `Starlette.__init__`
    # does (Plan 0034) — so the raw ceiling is a middleware, not a constructor
    # argument. It rejects a body over budget before any router or multipart
    # parsing runs, which matters because a field the app never reads (an
    # optional frame with face auth disabled) would otherwise never be sized at
    # all: `read_contract_image` simply never executes for it.
    new_app.add_middleware(
        RequestBodyLimitMiddleware, max_body_size=settings.max_request_body_bytes
    )
    # Added last so it wraps everything above, including the body-limit
    # middleware: the correlation id must be stamped even on a 413, and the
    # context must cover the whole request.
    new_app.add_middleware(RequestContextMiddleware)
    # Outermost of all, so the count of requests in flight spans everything below it — a 413 from
    # the body limit included — and ends only when the response is fully sent (Plan 0093).
    new_app.add_middleware(InFlightMiddleware, gate=idle_gate, clock=utc_now)
    new_app.add_exception_handler(RequestValidationError, _validation_error_without_input)  # type: ignore[arg-type]  # FastAPI narrows the handler's exception type

    new_app.include_router(system.router)
    new_app.include_router(auth.router)
    new_app.include_router(chat.router)
    new_app.include_router(transcribe.router)
    new_app.include_router(vision.router)
    mount_chat_ui(new_app)
    return new_app


app = create_app()


def build_uvicorn_kwargs(runtime_settings: Settings) -> dict[str, object]:
    """Build the exact Uvicorn runtime flags from typed settings (Plan 0038).

    A pure function, not inline kwargs on `uvicorn.run()`, so the runtime's
    actual flags are a value that tests can construct and inspect directly —
    reload, proxy trust, and the request-recycling ceiling are safety
    invariants, not incidental config.

    Args:
        runtime_settings: The settings instance to read runtime flags from.

    Returns:
        Keyword arguments for `uvicorn.run()` — everything except the ASGI
        app import string, which is the caller's own concern.
    """
    return {
        "host": runtime_settings.server_host,
        "port": runtime_settings.server_port,
        "log_config": None,  # logging already configured via dictConfig above
        "workers": runtime_settings.uvicorn_workers,
        "reload": False,
        "proxy_headers": runtime_settings.uvicorn_proxy_headers,
        "server_header": False,
        # RequestContextMiddleware (Plan 0032) already logs every request
        # with timing and a correlation id — Uvicorn's own access log would
        # just duplicate it.
        "access_log": False,
        "limit_concurrency": runtime_settings.uvicorn_limit_concurrency,
        "limit_max_requests": runtime_settings.uvicorn_max_requests,
        "timeout_keep_alive": runtime_settings.uvicorn_timeout_keep_alive,
        "timeout_graceful_shutdown": runtime_settings.uvicorn_timeout_graceful_shutdown,
    }


def main() -> None:
    """Entry point for the serve script."""
    if sys.platform == "win32":
        # Uvicorn stops in order and then raises the signal again. Ctrl+C's handler turns that
        # into a KeyboardInterrupt, which `uvicorn.run` swallows; Ctrl+Break's default kills
        # the process instead: exit code 3 after a clean stop.
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    uvicorn.run(
        "server.main:app",
        **build_uvicorn_kwargs(settings),  # type: ignore[arg-type]  # dict[str, object] can't statically match uvicorn.run's heterogeneous **kwargs; build_uvicorn_kwargs itself is unit-tested directly
    )

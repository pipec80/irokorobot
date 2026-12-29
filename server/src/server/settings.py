"""Application settings loaded from environment variables."""

from pathlib import Path
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, PositiveInt, field_validator, model_validator
from pydantic_settings import BaseSettings


def _coerce_to_int(value: object) -> object:
    """Parse a raw env-var string before the `Literal[1]` check runs.

    `pydantic-settings` coerces a plain `int` field from its env string
    automatically, but not a `Literal[int]` field — env parsing decides by
    outer type, and `Literal` isn't `int`. Left uncoerced, `UVICORN_WORKERS=1`
    in `.env` fails validation against the literal `1` because `"1" != 1`.
    """
    return int(value) if isinstance(value, str) else value


def _known_time_zone(value: str) -> str:
    """Refuse a time zone the zone database does not know, at start-up rather than on a turn."""
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("HOUSEHOLD_TIMEZONE is not a known time zone") from exc
    return value


def _empty_is_unset(value: object) -> object:
    """Read ``NAME=`` in `.env` as unset: as a path it would be the working folder."""
    return None if value == "" else value


def _resolved(path: Path) -> Path:
    """The path with links and ``..`` resolved, or merely absolute on a drive that cannot be read."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def _is_inside(path: Path, folder: Path) -> bool:
    """Whether ``path`` is ``folder`` or lies below it, whatever way either of them is written."""
    return _resolved(path).is_relative_to(_resolved(folder))


def checked_backup_paths(
    repository: Path | None, password_file: Path | None, database: Path, documents: Path
) -> tuple[Path, Path]:
    """Check where the backups and their password live (Plan 0097).

    A drive that is not plugged in is not a mistake: nothing here needs the folders to exist.

    Args:
        repository: ``BACKUP_REPOSITORY``.
        password_file: ``BACKUP_PASSWORD_FILE``.
        database: ``BRAIN_DB_PATH``; its folder is the data folder that is backed up.
        documents: ``DOCUMENTS_DIR``; its originals and queue are backed up too.

    Returns:
        The repository and the password file, absolute.

    Raises:
        ValueError: A path is unset or badly placed; the message names the setting, never a path.
    """
    if repository is None:
        raise ValueError("BACKUP_REPOSITORY is not set")
    if password_file is None:
        raise ValueError("BACKUP_PASSWORD_FILE is not set")
    # A relative path would mean another place when the server starts from another folder.
    for name, path in (("BACKUP_REPOSITORY", repository), ("BACKUP_PASSWORD_FILE", password_file)):
        if not path.is_absolute():
            raise ValueError(f"{name} must be an absolute path")
    if _is_inside(repository, database.parent):
        raise ValueError("BACKUP_REPOSITORY must not be inside the data folder")
    if _is_inside(database.parent, repository):
        raise ValueError("BACKUP_REPOSITORY must not contain the data folder")
    if _is_inside(repository, documents):
        raise ValueError("BACKUP_REPOSITORY must not be inside DOCUMENTS_DIR")
    if _is_inside(password_file, repository):
        raise ValueError("BACKUP_PASSWORD_FILE must not be inside BACKUP_REPOSITORY")
    if _is_inside(password_file, database.parent):
        raise ValueError("BACKUP_PASSWORD_FILE must not be inside the data folder")
    return repository, password_file


type ProfileCardPosition = Literal["with_memory", "before_language"]


class Settings(BaseSettings):
    """Application settings from environment variables."""

    llm_provider: Literal["ollama"] = "ollama"
    # Spoken when the LLM backend is unreachable — TTS is local, so the
    # robot can always apologize out loud instead of going silent.
    llm_fallback_phrase: str = (
        "Uy, mi cerebro todavía se está despertando. Dame unos segundos y vuelve a hablarme."
    )
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    # CPU-only chat calls reach 20+ s with a grown prompt (observed live
    # 2026-07-13); must comfortably exceed the slowest real turn.
    ollama_timeout_s: float = 120.0
    whisper_model: str = "small"
    whisper_language: str = "es"
    whisper_compute_type: str = "int8"
    whisper_device: str = "cpu"
    whisper_beam_size: int = 5
    whisper_initial_prompt: str = "Conversación con un robot doméstico llamado Iroko."
    whisper_hotwords: str | None = None
    whisper_vad_min_silence_ms: int = 500
    # Plan 0069: fixed at 0 so Whisper never re-decodes a doubtful clip with random sampling (a
    # 3 s clip took 48 s on the owner's session and the text was not repeatable). The old retry
    # list is WHISPER_TEMPERATURES=[0.0,0.2,0.4,0.6,0.8,1.0].
    whisper_temperatures: tuple[float, ...] = (0.0,)
    # Plan 0069 D-11: a non-empty transcript whose clip mean log-probability per token is below
    # this is answered «No te entendí bien. ¿Me lo repites?» instead of reaching the controller.
    # Off (None) until a measurement on the owner's voice proves a threshold.
    whisper_unclear_logprob: float | None = None
    piper_voice: str = "es_MX-ald-medium"
    piper_speed: float = 1.4
    piper_noise_scale: float = 0.8
    piper_noise_w_scale: float = 0.8
    piper_use_cuda: bool = False
    models_dir: Path = Path("models")
    # Desktop development stays local by default. LAN deployments opt in via
    # SERVER_HOST=0.0.0.0 after their network policy is configured.
    server_host: str = "127.0.0.1"
    server_port: Annotated[int, Field(gt=0, le=65535)] = 8000
    log_level: str = "INFO"
    log_to_file: bool = True
    log_dir: Path = Path("logs")
    log_retention_days: int = 14
    # Debug aid, off by default (Plan 0052): prints what was heard and spoken on
    # the console only, never to the log file. Household content is otherwise
    # never logged (Plans 0031/0032).
    log_conversation_text: bool = False

    # ---------------- Uploads (Plan 0034) ----------------
    # Per-file semantic budgets, checked after the raw ASGI body limit.
    # Separate settings because /transcribe can carry both audio and an
    # optional face frame in the same multipart body — one shared ceiling
    # would either reject a valid combined request or let either file alone
    # grow past what its own contract needs.
    max_audio_upload_bytes: int = 10 * 1024 * 1024  # 10 MB — well above any realistic utterance
    max_image_upload_bytes: int = 5 * 1024 * 1024  # 5 MB — well above a 1280x720 frame
    max_audio_duration_s: float = 30.0  # well above any realistic utterance
    # Raw ASGI body ceiling for the combined audio+frame route: the two
    # per-file budgets above, plus multipart framing overhead.
    max_request_body_bytes: int = max_audio_upload_bytes + max_image_upload_bytes + 64 * 1024

    # Owner-unlock grants, SQLite state, and background jobs are process-local
    # (ADR-0010): a second worker would silently split them across processes.
    # Literal[1] fails at construction, before the app ever imports — a
    # stronger guarantee than a runtime check inside lifespan (which stays,
    # as defense-in-depth, for the unlikely case Settings is constructed via
    # model_construct() and skips validation).
    uvicorn_workers: Literal[1] = 1
    uvicorn_proxy_headers: bool = False
    # Measured on the laptop (Plan 0097 Task 14): two turns at a time all got an
    # answer, four did not; the rule is twice that, never under 8. Measure again on
    # another server before changing it — docs/evals/0097-scale-and-budget.md.
    uvicorn_limit_concurrency: int = 8
    # Unset by default: recycling the process on a fixed request count only
    # helps with a supervisor that restarts it — none exists yet, so the old
    # default of 1000 made the server self-terminate with nothing to bring it
    # back (Plan 0038).
    uvicorn_max_requests: PositiveInt | None = None
    uvicorn_timeout_keep_alive: PositiveInt = 5
    uvicorn_timeout_graceful_shutdown: PositiveInt = 30

    # One-use owner PIN unlock grant (Plan 0026): how long an issued token
    # stays valid before its first (and only) protected use. Was a fixed
    # 60s; raised to a configurable default so a real conversational pause
    # between unlocking and asking the protected question doesn't silently
    # expire the grant. Still exactly one-use — this only widens the window
    # to spend it, never how many times it can be spent.
    owner_unlock_ttl_seconds: int = 300

    # ---------------- Brain & Memory ----------------
    brain_db_path: Path = Path("data/omnibot.db")

    # The recall index embeds with this model (ADR 0028 decision 1, measured in Plan 0075);
    # its vectors are 768-d, the size of the recall index.
    embedding_model: str = "granite-embedding:278m"
    # The household's time zone (ADR 0028 decision 7): timestamps stay UTC and a spoken day
    # («ayer», «el martes») is cut at this zone's local midnight.
    household_timezone: str = "America/Santiago"

    consolidation_model: str = "qwen2.5:3b"

    # Short-term continuity of the identified person (ADR 0020): at most this many messages,
    # this many characters of turn content, and this long without a written turn.
    working_memory_size: int = 20
    working_memory_max_chars: PositiveInt = 3000
    working_memory_idle_seconds: PositiveInt = 180

    memory_enabled: bool = True
    # The switches of the memory are on in a new installation (Plan 0097): what guards a
    # household's data is consent and identity, not the switch. Each stays a kill-switch of its
    # own. Identity does not gate everything: under the owner's conversation consent the record
    # keeps what anybody nearby says, verified or not, for a limited time (ADR 0027 decisions 2
    # and 7; the notice says it). Only the verified owner's words become an episode, a recall
    # unit, a pending topic or a candidate.
    #
    # Memory candidates (ADR 0021, CM-3a): what the identified owner says about their own
    # tastes is kept as a short-lived candidate and promoted only by the one writer. It needs
    # the owner's face and voice, and it is a kill-switch for every path (proposal, offer,
    # answer, promotion).
    memory_candidates_enabled: bool = True
    memory_candidate_ttl_seconds: PositiveInt = 86_400
    memory_candidate_max_live: PositiveInt = 5
    memory_candidate_value_max_chars: PositiveInt = 80
    memory_candidate_max_offers: PositiveInt = 2
    memory_candidate_answer_seconds: PositiveInt = 60
    # Extraction is one local-model call (about 41 s on the shared laptop): at most one is in
    # flight and at most this many start in any rolling hour.
    memory_candidate_extractions_per_hour: PositiveInt = 12
    # Where the profile card sits in the system prompt (Plan 0074, ADR 0026): next to the
    # memory block, or just before the language rule (the last block of every prompt).
    profile_card_position: ProfileCardPosition = "with_memory"
    # Kill-switch of the profile card and of «¿qué sabes de mí?» (Plan 0074, ADR 0026). Needs
    # MEMORY_ENABLED.
    profile_card_enabled: bool = True
    # The conversation record and the diary (ADR 0027, Plan 0076). Kill-switches; the record also
    # needs MEMORY_ENABLED and the owner's consent, and the diary needs the record. A conversation
    # ends after WORKING_MEMORY_IDLE_SECONDS of silence; a segment holds at most this many
    # exchanges and bytes.
    conversation_record_enabled: bool = True
    conversation_episodes_enabled: bool = True
    conversation_segment_max_turns: PositiveInt = 60
    conversation_segment_max_bytes: PositiveInt = 65_536
    # How long a closed record is kept: with at least one turn of the owner's verified voice,
    # and without one; the whole record is capped at this many megabytes.
    conversation_record_eligible_days: PositiveInt = 365
    conversation_record_ineligible_days: PositiveInt = 30
    conversation_record_max_total_mb: PositiveInt = 200
    # The diary job: how often it runs, and how long one summary may be.
    conversation_job_interval_s: PositiveInt = 120
    conversation_episode_max_chars: PositiveInt = 600
    # Recall (ADR 0028, Plan 0078): the owner's verified words and the diary are indexed and a
    # recall question is answered from them. Kill-switch; it also needs MEMORY_ENABLED and the
    # conversation record. Off: every turn as before.
    recall_enabled: bool = True
    # When a told event happened (ADR 0037 decisions 3 and 4, Plan 0083): a verified turn that
    # tells a past event with a spoken time («el sábado fui a la playa») keeps its occurred days,
    # «¿cuándo fui…?» says them and a recall window matches by them. Kill-switch; it also needs
    # MEMORY_ENABLED and RECALL_ENABLED. Off: every recall as before.
    occurred_time_enabled: bool = True
    # The owner's documents (ADR 0034, Plan 0088): a document cue («¿qué dice el manual de la
    # lavadora sobre el filtro?») is answered from the owner's loaded documents, naming them, and
    # the conversation job embeds their sections. Kill-switch; it also needs MEMORY_ENABLED.
    # Off: every turn as before.
    documents_enabled: bool = True
    # Pending topics (ADR 0037 decisions 2 and 6, Plan 0084): what the verified owner says they
    # will do on one day («mañana voy al banco») is kept, named by the local model, and the first
    # greeting of a later day asks about it once. Kill-switch; it also needs MEMORY_ENABLED and
    # CONVERSATION_RECORD_ENABLED. Off: every turn as before.
    pending_topics_enabled: bool = True
    # Reading the owner's sensitive data by voice (ADR 0029, Plan 0079): medications, conditions,
    # allergies, address, birthdays and the security references. Kill-switch; it also needs
    # MEMORY_ENABLED. Off: every read question as before.
    sensitive_read_enabled: bool = True
    # The rest of the alta by voice (ADR 0037 decisions 1 and 5, Plan 0082): the contacts' phones,
    # the key holders, devices, mobility, hearing, vision, coverage, dwelling and «vive solo».
    # Kill-switch; it extends the sensitive read, so it also needs MEMORY_ENABLED and
    # SENSITIVE_READ_ENABLED. Off: every alta question as before.
    alta_read_enabled: bool = True
    # The absolute gate of a recall search (ADR 0028 decision 6): a unit found only by its vector
    # qualifies when its cosine distance is under this. Calibrated on Pipec's hardware run of
    # 2026-11-03 (Plan 0078): his memories at 0.395 and 0.414, questions with no memory at 0.469
    # to 0.517. A question is farther from a statement than a paraphrase, so it is above 0.30.
    recall_max_distance: float = Field(default=0.43, gt=0.0, lt=2.0)
    # ADR 0040: a memory the word index found qualifies only under this distance (or, with no
    # distance, when it holds the question's named words). Chosen by Plan 0088's bench
    # (2026-11-23): the midpoint of two observed word-hit distances, 0.456 and 0.472.
    recall_word_max_distance: float = Field(default=0.464, gt=0.0, lt=2.0)
    # ADR 0040's rule for the owner's documents (Plan 0088 D-13), with its own thresholds: a
    # section found by its meaning qualifies under the first, one found by its words under the
    # second. Chosen on the document bench with "direct by meaning" measured, not required, and
    # confirmed by Pipec on 2026-11-23 (docs/evals/0088-document-bench.md): the words decide.
    document_max_distance: float = Field(default=0.22, gt=0.0, lt=2.0)
    document_word_max_distance: float = Field(default=0.61, gt=0.0, lt=2.0)
    # ADR 0044 decision 1 (Plan 0096): the identified owner's question that no closed branch took
    # may be answered from a ``normal`` document, with no cue. Kill-switch, off in the code; it
    # also needs MEMORY_ENABLED and DOCUMENTS_ENABLED. Off: every turn as before. The distance is
    # stricter than the document gate, which such a question also passes: the nearest section must
    # be within it. Chosen on one set of questions and accepted on another (24 of 30 found, 0
    # intruders in 60, docs/evals/0096-uncued-bench.md, 2026-12-24, granite-embedding:278m).
    document_uncued_enabled: bool = False
    document_uncued_max_distance: float = Field(default=0.281, gt=0.0, lt=2.0)
    # ADR 0043 decision 4 (D-20): the seconds a PDF or a recording being read may go without
    # finishing its next page or minute; silence past it kills the child (the page and minute
    # caps bound the whole). Pipec, 2026-11-30: one deadline per page, not a total time.
    document_unit_stall_s: float = Field(default=30.0, gt=0.0)
    # Plan 0093 Task 14d: the extra seconds a per-unit child gets, on top of the window above, until
    # it reports its first unit actually read: its interpreter start, imports, the PDF open and the
    # OCR models' load (about 8 s idle, far more under memory pressure) fall before that unit.
    document_child_start_s: float = Field(default=60.0, gt=0.0)
    # ADR 0043 decision 4 (Plan 0092 Task 15): the memory, in MB, the child that reads a PDF or a
    # photograph may commit; past it the child dies and the file is refused as too heavy, never
    # the server. Measured on Pipec's Windows laptop (2026-12-07): one A4 scan at 200 DPI peaks at
    # 709 MB (the OCR models are most of it) and the largest page or photograph allowed (40
    # megapixels) at 966 MB; the default is that worst case plus half again. WINDOWS ONLY (a Job
    # Object limits its committed memory): no cap is set on Linux until a Linux host is measured
    # (Pipec, fix round 1); the per-unit deadline and the pixel caps remain there.
    document_child_memory_mb: int = Field(default=1500, gt=0, le=65_536)
    # ADR 0043 decision 8 (Plan 0093 Task 3, D-29): the seconds after start-up, and after the end
    # of every turn, during which no background piece (the diary, the recall vectors, the
    # document queue) calls the model. A starting value; Task 14 measures it on Pipec's laptop.
    document_queue_quiet_s: PositiveInt = 120
    # Plan 0094 (F-7, F-9): the seconds one tick of the conversation job may keep embedding document
    # sections, one batch after another, while nobody is talking to the robot. The idle gate is asked
    # before every batch, so a turn waits at most for the batch in flight.
    document_backfill_budget_s: float = Field(default=300.0, gt=0.0, le=3600.0)
    # ADR 0043 decision 8 (Plan 0093 Task 2): the folder the owner drops files into. It holds
    # `inbox/normal/` and `inbox/sensitive/` (the level the folder suggests) and `queue/<job>/`
    # (a taken file, under a fixed name). One volume, so taking a file is one atomic rename.
    documents_dir: Path = Path("data/documents")
    # ADR 0043 decision 8 (Plan 0093 Task 5): the worker that takes the inbox's files and reads the
    # queued jobs in batches inside the running server. Kill-switch: with it off the worker is never
    # started and the intake never runs. It also needs MEMORY_ENABLED and DOCUMENTS_ENABLED (with
    # either off, the same). Every number below is a starting value, measured in Task 14 on
    # Pipec's laptop.
    document_queue_enabled: bool = True
    # Seconds between two ticks of the worker when it had no batch to run; the inbox's stability
    # rule (the same size and time on two ticks) means a dropped file is taken two ticks later.
    document_queue_poll_s: float = Field(default=10.0, gt=0.0)
    # The heavy lane (a scan to OCR, a recording) reads only inside this window, in the household's
    # local time, or for a job marked «now». `HH:MM-HH:MM`; a window may cross midnight; a window
    # that ends where it starts is never open.
    document_queue_window: str = Field(
        default="01:00-06:00",
        pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]$",
    )
    # Pages one batch reads before the worker lets go of the child and the gate is looked at again.
    document_queue_batch_pages: PositiveInt = 10
    # Minutes of a recording one batch reads (decoded, then heard one window at a time by the
    # server's own Whisper) before the gate is looked at again. A starting value, measured in Task
    # 14. At most 20: a batch's windows (2.56 MB each in base64) travel on the child's stdout,
    # which the reader bounds at 64 MB.
    document_queue_batch_minutes: int = Field(default=5, gt=0, le=20)
    # Seconds the worker waits after a batch before it looks for the next one.
    document_queue_pause_s: float = Field(default=5.0, gt=0.0)
    # A batch starts only above this much free memory, in MB: the child's own cap
    # (DOCUMENT_CHILD_MEMORY_MB, 1500) plus about 1 GB, so the model of a turn that arrives
    # mid-batch still finds room while the child is being killed. Unknown free memory starts none.
    document_queue_min_free_mb: PositiveInt = 2500
    # ADR 0043 decision 8 (Plan 0093 Task 7, D-8): days a job may wait read, unreviewed, before the
    # worker cancels it (counted from when it reached `read`). A starting value.
    document_queue_review_days: PositiveInt = 14
    # Days `iroko-admin docs queue` keeps listing the closed reason of a refused or cancelled job.
    # Its own setting: it only decides what the owner sees, never what the worker does.
    document_queue_ended_days: PositiveInt = 14
    # ---------------- Backups (Plan 0097) ----------------
    # A restic repository on a disk apart, sealed by the password in a file of its own. The switch
    # governs only the automatic work (daily and before a migration); a backup or a restore asked
    # for by hand needs the two paths, not the switch. restic 0.17.1 or newer.
    backup_enabled: bool = False
    backup_repository: Path | None = None
    backup_password_file: Path | None = None
    restic_executable: str = "restic"

    robot_character: str = "iroko"
    # Re-read character markdown profiles from disk on every request when
    # they change (prompt-engineering aid). OFF by default: production loads
    # each profile once and caches it, so behavior stays reproducible from a
    # commit. Turn ON only in a dev shell.
    character_hot_reload: bool = False

    # ---------------- Vision (V0) ----------------
    # Kill-switch, same pattern as memory_enabled — off by default.
    vision_enabled: bool = False
    # Instruct variant on purpose: thinking tags exceed every CPU timeout
    # (lesson from R8). Homelab production can raise to qwen3-vl:8b.
    vlm_model: str = "qwen3-vl:2b-instruct"
    # The vision model's allowed settings (Plan 0089 D-12). Unset, each one sends exactly what
    # was sent before (no resize, Ollama's own values); the bench of Plan 0089 chooses them.
    # Longest side, in pixels, of the frame given to the vision model (never upscaled; the face
    # and voice models still see the full frame).
    vlm_image_max_side: Annotated[int, Field(gt=0, le=1280)] | None = None
    # Ollama's context window for a vision call (`num_ctx`).
    vlm_num_ctx: Annotated[int, Field(gt=0, le=65536)] | None = None
    # Most tokens a scene description and a reading may write (`num_predict`).
    vlm_num_predict_scene: Annotated[int, Field(gt=0, le=8192)] | None = None
    vlm_num_predict_reading: Annotated[int, Field(gt=0, le=8192)] | None = None
    # How long Ollama keeps the vision model loaded after a call (`keep_alive`, e.g. "10m").
    # A duration Ollama accepts: seconds, or a number with ms, s, m or h (never negative).
    vlm_keep_alive: Annotated[str, Field(pattern=r"^[0-9]+(ms|s|m|h)?$")] | None = None
    # Who reads the text in front of the camera («lee esto», ADR 0041): the dedicated OCR
    # (RapidOCR on the CPU, about 1 s) or the vision model (70 to 120 s on the laptop). One reader,
    # never a fallback from one to the other.
    reading_engine: Literal["rapidocr", "vlm"] = "rapidocr"
    # Spoken immediately when a visual question is detected — buys the VLM
    # its inference time without a silent robot (V0.5).
    vision_look_phrase: str = "A ver, déjame mirar..."
    # ---------------- Vision V1: faces ----------------
    face_model: str = "buffalo_l"
    # Cosine-DISTANCE upper bound for a face match (0 = identical face).
    # Default from doc 05 §3 — calibrate with the real family and record
    # the final value in the bitácora.
    face_match_threshold: float = 0.4
    # Separate, STRICTER threshold for owner authentication (Plan 0029): a
    # face allowed to unlock protected data must clear a tighter bound than
    # the generic conversational recognition above — never repurpose
    # face_match_threshold for authentication decisions.
    # Value measured by Plan 0030's real-camera calibration (2026-08-27,
    # provisional session): 36 genuine samples (3 lighting x 2 distance x
    # 2 glasses) vs 18 impostor samples across 3 unrelated identities, using
    # the 3-enrolled-profile matching policy. Zero false accepts and zero
    # false rejects held at every round as the impostor set grew from 6 to
    # 18 samples. Midpoint of [0.277, 0.886] — margin 0.610. Provisional:
    # narrower than a mature study would want; see
    # project-history/acceptance/2026-08-27-real-camera-face-acceptance-provisional.md
    # (untracked) for the full sweep and the plan for widening the impostor
    # set further.
    face_authentication_match_threshold: float = 0.5815
    # Master on/off for in-request face authentication (Plan 0029, Task 5):
    # gates whether /transcribe and /transcribe/stream will ever attempt to
    # build a face resolver from an attached frame. Off by default — a
    # frame field stays present but completely inert until enabled.
    face_authentication_enabled: bool = False
    # Enrollment quality gates: a blurry or tiny face makes a bad profile
    # that mismatches forever — reject it upfront with a clear reason.
    face_enroll_min_score: float = 0.5
    face_enroll_min_width: int = 80
    # Drop-folder for enrollment photos: `--image foto.jpg` resolves here.
    # Contents are gitignored — family photos never reach the repo.
    images_dir: Path = Path("server/src/server/images")

    # ---------------- Speaker evidence (Plan 0053, PC-3B) ----------------
    # Frozen by Plan 0047's readiness contract and calibrated against this
    # exact revision. Changing either value invalidates every stored
    # voiceprint: vectors record the model that produced them and are never
    # compared across models.
    speaker_model: str = "speechbrain/spkrec-ecapa-voxceleb"
    speaker_model_revision: str = (
        "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"  # pragma: allowlist secret
    )
    # Cosine-DISTANCE upper bound for a speaker match against the reference
    # centroid (0 = identical voice). Measured by Plan 0047's calibration
    # study: 0/24 live-impostor false accepts and 0/24 genuine false rejects
    # at 0.4834 — but IN-SAMPLE (the FRR is zero by construction), on one
    # owner and four impostors, with no held-out data, and 6 of 8 replay
    # probes were ACCEPTED. Provisional: voice is never standalone
    # high-assurance evidence, and this value grants nothing by itself.
    speaker_authentication_match_threshold: float = 0.4834
    # Fewer references than this and verification is not attempted at all —
    # a centroid of one or two samples is not what the study measured.
    speaker_min_reference_count: int = 3
    # Shortest VERIFICATION-time clip the resolver will embed at all — deliberately
    # distinct from `speaker_min_enrollment_s` (Task 3): a code reviewer's
    # finding (A6) is that a very short but loud clip already passes
    # `has_voiced_energy`, and nothing else bounded how little audio Plan
    # 0047's frozen protocol was ever measured against. Its 3-5 s real clips
    # are the only evidence this study has; a shorter turn utterance is
    # untested territory the resolver refuses rather than guesses about.
    # PROVISIONAL (round 2 of A6): 1.5 s is a conservative choice, not a
    # measured one — Plan 0047 never tested anything between 1.5 and 3 s
    # either. Revisit with Task 8's real acceptance evidence.
    speaker_min_verification_s: float = 1.5
    # Frozen model cache location. `speaker_model_cache_dir_override` is the
    # explicit env escape hatch (SPEAKER_MODEL_CACHE_DIR via the alias);
    # when unset, the `speaker_model_cache_dir` property below derives it
    # from `models_dir` AT ACCESS TIME, not at class-definition time — a
    # plain field default referencing `models_dir` would not follow a later
    # env override of `models_dir` (A8, round 2: the round-1 fix for this
    # looked right but was not — a Pydantic field default is fixed once, at
    # class-definition time).
    speaker_model_cache_dir_override: Path | None = Field(
        default=None, alias="SPEAKER_MODEL_CACHE_DIR"
    )
    # Shortest utterance accepted for ENROLMENT. Verification uses whatever the
    # turn already carried; enrolment refuses a reference this short.
    speaker_min_enrollment_s: float = 2.0
    # Master on/off for in-request speaker evidence (Plan 0053). Off by
    # default: with it off no speaker model is loaded, torch is never
    # imported, and the turn behaves exactly as it does today. With it on, a
    # verified voice of the same person raises the owner's face from `basic` to
    # `strong` (Plan 0054, ADR 0016); a voice alone identifies nobody. Declared here (Task 5)
    # rather than Task 6, which the plan's own file table assigns it to,
    # because Task 5's own enrolment route already gates on it — see this
    # plan's Task 5 ruling in the SDD ledger.
    speaker_authentication_enabled: bool = False
    # After a failed speaker-model load, wait this long before trying again. A
    # missing or corrupt model would otherwise be re-read from disk on every
    # protected turn. Added after Plan 0053's independent review (M-3).
    speaker_model_retry_cooldown_s: float = Field(default=60.0, ge=0.0)
    # Longest a protected turn waits for the speaker embedding. Normal inference
    # is about 0.5 s, but the FIRST call also loads the model (about 15 s on the
    # dev laptop), so this must stay above that. On expiry the turn degrades to
    # `unavailable`; the worker thread cannot be cancelled and is marked busy
    # until it finishes. Added after Plan 0053's independent review (M-3).
    speaker_embed_timeout_s: float = Field(default=30.0, gt=0.0)

    # `hide_input_in_errors`: a refused start prints no value of `.env` (paths, phrases).
    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "hide_input_in_errors": True,
    }

    _coerce_uvicorn_workers = field_validator("uvicorn_workers", mode="before")(_coerce_to_int)
    _validate_household_timezone = field_validator("household_timezone")(_known_time_zone)
    _unset_backup_paths = field_validator(
        "backup_repository", "backup_password_file", mode="before"
    )(_empty_is_unset)

    @model_validator(mode="after")
    def _backups_can_work_when_enabled(self) -> Self:
        """Refuse to start with automatic backups that could never work."""
        if self.backup_enabled:
            checked_backup_paths(
                self.backup_repository,
                self.backup_password_file,
                self.brain_db_path,
                self.documents_dir,
            )
        return self

    @property
    def speaker_model_cache_dir(self) -> Path:
        """Resolve the speaker model's `savedir`: explicit override, else
        `models_dir / "speechbrain"`, computed fresh on every access."""
        return self.speaker_model_cache_dir_override or self.models_dir / "speechbrain"


settings = Settings()  # pyright: ignore[reportCallIssue] — required fields are read from env vars by pydantic-settings

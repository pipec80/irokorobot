# =============================================================================
# OMNiBot 2000 - Justfile (Task Runner)
# =============================================================================

# Portabilidad: Detecta el shell según el OS
set windows-shell := ["powershell.exe", "-Command"]
set shell := ["sh", "-c"]

# Variables de entorno por defecto
export PRE_COMMIT_USE_UV := "1"

# -----------------------------------------------------------------------------
# 🛠️ INSTALACIÓN Y SETUP
# -----------------------------------------------------------------------------

# Instala todas las dependencias y prepara los hooks de git
setup:
    uv sync --all-packages --all-groups
    uv run pre-commit install
    uv run detect-secrets scan > .secrets.baseline
    just fetch-vad-model
    @echo "Setup complete. Still needed before just run-server: cp .env.example .env, just fetch-piper-voice, just services (then just pull-models)."

# Actualiza uv, los hooks y las dependencias a la última versión permitida
update:
    uv self update
    uv run pre-commit autoupdate
    uv lock --upgrade
    uv sync --all-packages --all-groups
    @echo "Update complete."

# -----------------------------------------------------------------------------
# 🛡️ CALIDAD Y SEGURIDAD
# -----------------------------------------------------------------------------

# Ejecuta todos los guardianes de pre-commit sobre todos los archivos
check:
    uv run pre-commit run --all-files

# Ejecuta el linter (Ruff) con auto-fix y formatea el código
lint:
    uv run ruff check --fix .
    uv run ruff format .

# Ejecuta el tipado estático (mypy + motor Pyright/Pylance) en todo el workspace
typecheck:
    uv run mypy --config-file=pyproject.toml server/src robot/src
    uv run pyright

# Auditoría profunda de seguridad (Ruff S + pip-audit)
# CVE-2026-137940 (Pillow, ImageMath): sin version corregida y el proyecto no usa ImageMath.
# Quitar --ignore-vuln, aqui y en ci.yml, cuando salga la correccion (Plan 0094).
audit:
    uv run ruff check --select S server/src robot/src
    uv run pip-audit --local --ignore-vuln CVE-2026-137940
    @echo "Security audit complete."

# Gate de calidad completo antes de mergear a main (equivalente local de CI)
gate: lint typecheck test audit
    @echo "Gate passed - safe to merge."

# -----------------------------------------------------------------------------
# 🧪 TESTING
# -----------------------------------------------------------------------------

# Ejecuta todos los tests: en paralelo, y aparte y en serie los que abren un proceso con limite de tiempo
test:
    uv run pytest -n auto -m "not process"
    uv run pytest -n0 -m process

# Ejecuta tests en modo debug (sin xdist, con output verbose)
test-debug:
    uv run pytest -n0 --tb=long -s

# Ejecuta tests en paralelo con cobertura HTML y gate mínimo
test-cov:
    uv run pytest -n auto -m "not process" --cov=server/src --cov=robot/src --cov-report=
    uv run pytest -n0 -m process --cov=server/src --cov=robot/src --cov-append --cov-report=html --cov-fail-under=80
    @echo "Coverage report: docs/coverage_report/index.html"

# -----------------------------------------------------------------------------
# 🚀 EJECUCIÓN (Workspaces)
# -----------------------------------------------------------------------------

# Verifica y arranca los servicios del proyecto (Ollama + modelos)
services:
    powershell.exe -ExecutionPolicy Bypass -File scripts\services.ps1

# Detiene los servicios del proyecto
services-down:
    powershell.exe -ExecutionPolicy Bypass -File scripts\services.ps1 -Down

# Inicia el Servidor (Cerebro) cargando el archivo .env
run-server:
    uv run --env-file .env --package server serve

# Inicia el Robot (Sentidos) cargando el archivo .env
run-robot:
    uv run --env-file .env --package robot robot

# Ultimas lineas del log propio de Ollama (por que no cargo o desalojo un modelo), Plan 0089
ollama-log LINES="50":
    uv run python scripts/ollama_log_tail.py --lines {{LINES}}

# Humo STT → LLM → TTS (el micrófono es opcional con --text). No recorre el controlador, la identidad ni la API: para eso, chat-test o el robot
test-pipeline *ARGS:
    uv run --env-file .env python scripts/pipeline_test.py {{ARGS}}

# Auditor de captura (Plan 0069): devices | record (niveles, MME o WASAPI, --transcribe con el servidor detenido)
mic-test *ARGS:
    uv run --env-file .env python scripts/mic_test.py {{ARGS}}

# Corpus privado del STT (Plan 0069): capture | free | annotate | validate | expect | cleanup (lo corre Pipec)
stt-corpus *ARGS:
    uv run --env-file .env python scripts/stt_corpus.py {{ARGS}}

# Corpus privado de CM-4 (Plan 0075): capture-conversation | capture-reference | segment | annotate | validate | cleanup (lo corre Pipec)
cm4-corpus *ARGS:
    uv run --env-file .env python scripts/cm4_corpus.py {{ARGS}}

# Tasa de voz verificada de CM-4 (Plan 0075): report (servidor detenido, BRAIN_DB_PATH apuntando a una copia RO)
cm4-voice-rate *ARGS:
    uv run --env-file .env python scripts/cm4_voice_rate.py {{ARGS}}

# Separacion de embeddings en espanol de CM-4 (Plan 0075): report --model M (con Ollama arriba)
cm4-embed *ARGS:
    uv run --env-file .env python scripts/cm4_embed_separation.py {{ARGS}}

# Banco de recuperacion del recall (Plan 0088, 0092): elige sobre tune y juzga check una vez; --gates G0,G1,G2,G3 o production --out FILE (con Ollama arriba; nunca mientras Pipec ensaya)
recall-bench *ARGS:
    uv run --env-file .env python scripts/recall_bench.py {{ARGS}}

# Banco de documentos (Plan 0088 D-13, 0092): elige los umbrales sobre tune y juzga check una vez; --corpus v1|v2 --out FILE (con Ollama arriba; nunca mientras Pipec ensaya)
document-bench *ARGS:
    uv run --env-file .env python scripts/document_bench.py {{ARGS}}

# Anos de memoria (Plan 0097): recall, archivo y respaldo con 15000, 45000 y 75000 unidades inventadas en una base temporal; --sizes --sentences --out (con Ollama arriba; nunca mientras Pipec ensaya)
scale-bench *ARGS:
    uv run --env-file .env python scripts/scale_bench.py {{ARGS}}

# Lo que le queda al laptop (Plan 0097): --pid del servidor ya levantado y --scratch-db con su BRAIN_DB_PATH de prueba, fuera del repositorio; no lo arranca ni lo detiene
server-budget *ARGS:
    uv run --env-file .env python scripts/server_budget.py {{ARGS}}

# Banco determinista del STT (Plan 0069): run | segment | report | calibrate | probe | external-template; con el servidor detenido
stt-bench *ARGS:
    uv run --env-file .env python scripts/stt_bench.py {{ARGS}}

# Brazo de texto del STT (Plan 0069): atribuye cada error al STT o al resto, conteos por capa
stt-text-arm *ARGS:
    uv run --env-file .env python scripts/stt_text_arm.py {{ARGS}}

# Sondas de STT del Plan 0056 (cargan Whisper real; con el servidor detenido): noise | first-turn
probe-stt *ARGS:
    uv run --env-file .env python scripts/stt_probes.py {{ARGS}}

# Configura owner/hijos/PIN local. Requiere run-server y run-robot detenidos
setup-personal *ARGS:
    uv run --env-file .env --package server personal-setup {{ARGS}}

# Carga el expediente del hogar (Plan 0071): prueba en seco por defecto, --apply tras la
# revision de la persona titular. Requiere run-server detenido y una base ya creada.
seed-import *ARGS:
    @echo "seed-import: dry run unless --apply; the server must be stopped"
    uv run --env-file .env --package server seed-import {{ARGS}}

# Administracion local tras el cierre del alta (Plan 0073): ver y enmendar el pozo. Servidor detenido.
# El "-" evita que just anada "recipe failed" tras una prueba en seco o un rechazo: el comando ya
# dice que paso. Su codigo de salida sigue intacto al correrlo directo (uv run iroko-admin).
admin *ARGS:
    @echo "iroko-admin: local amendment path; the server must be stopped"
    -uv run --env-file .env --package server iroko-admin {{ARGS}}

# Salud de la base de datos (Plan 0085): solo conteos, sin PIN. Servidor detenido.
db-health:
    @echo "iroko-admin health: counts only; the server must be stopped"
    uv run --env-file .env --package server iroko-admin health

# Respaldo ahora (Plan 0097): crea el repositorio si falta, sin PIN. Servidor detenido.
backup:
    @echo "iroko-admin backup: the server must be stopped"
    uv run --env-file .env --package server iroko-admin backup

# Restaura un respaldo (Plan 0097): pide escribir SI antes de cambiar nada. Servidor detenido.
# `just restore --list` muestra los respaldos; para restaurar, `just restore --actor tu-nombre`.
restore *ARGS:
    @echo "iroko-admin restore: the server must be stopped"
    uv run --env-file .env --package server iroko-admin restore {{ARGS}}

# Onboarding unificado: identidad+hijos+PIN, despues la cara (Plan 0029). Re-ejecutable.
onboard *ARGS:
    uv run --env-file .env python scripts/onboard.py {{ARGS}}

# Alta guiada del robot (Plan 0072): maquina de estados que enrola cara y voz y cierra el acta
commission *ARGS:
    uv run --env-file .env python scripts/commission.py {{ARGS}}

# Prueba el cliente HTTP contra el servidor en ejecucion
test-client *ARGS:
    uv run --env-file .env python scripts/client_test.py {{ARGS}}

# Diagnostica el canal público de voz; no prueba recuperación privada persistente.
memory-test *ARGS:
    uv run --env-file .env python scripts/memory_test.py {{ARGS}}

# Eval de extraccion de memoria contra Ollama real (R8) - requiere just services
eval-memory *ARGS:
    uv run --env-file .env python scripts/eval_consolidation.py {{ARGS}}

# Eval de fidelidad del LLM (modo clasico) o, con --mode stream, del contrato de texto plano del streaming y del idioma de la respuesta; requiere Ollama real, no usa STT/retrieval/TTS
eval-chat *ARGS:
    uv run --env-file .env python scripts/eval_chat.py {{ARGS}}

# Diagnostico del respaldo del streaming (Plan 0057): variantes por factor, formas de fallo y tiempos; requiere Ollama real y el servidor detenido
diagnose-stream *ARGS:
    uv run --env-file .env python scripts/diagnose_stream_protocol.py {{ARGS}}

# Baseline reproducible de memoria longitudinal contra Ollama real + DB temporal (Plan 0046)
eval-longitudinal *ARGS:
    uv run --env-file .env python scripts/eval_longitudinal_memory.py {{ARGS}}

# Mini-QA de M3: contrato /chat, continuidad, aislamiento y modo interactivo
chat-test *ARGS:
    uv run --env-file .env python scripts/chat_test.py {{ARGS}}

# Demo V0: webcam -> /vision/describe (requiere server con VISION_ENABLED=true)
vision-demo *ARGS:
    uv run --env-file .env python scripts/vision_demo.py {{ARGS}}

# Demo visual scene-only: webcam/foto -> /vision/respond (requiere server)
faces-demo *ARGS:
    uv run --env-file .env python scripts/faces_demo.py {{ARGS}}

# Enrola/revoca la cara del owner para autenticacion (Plan 0029, requiere PIN local)
face-auth-demo *ARGS:
    uv run --env-file .env python scripts/face_auth_demo.py {{ARGS}}

# Enrola/revoca la voz del owner para evidencia de hablante (Plan 0053, requiere PIN local)
speaker-auth-demo *ARGS:
    uv run --env-file .env python scripts/speaker_auth_demo.py {{ARGS}}

# Calibracion con camara real (Plan 0030): captura, corpus y barrido de umbral FAR/FRR
face-calibration *ARGS:
    uv run --env-file .env python scripts/face_calibration.py {{ARGS}}

# Estudio de calibracion de voz (Plan 0047): corpus privado, validacion y reporte agregado
speaker-calibration *ARGS:
    uv run --env-file .env python scripts/speaker_calibration.py {{ARGS}}

# Descarga una vez el modelo Silero VAD (R1) - dependencia efimera, no toca pyproject.toml
fetch-vad-model *ARGS:
    uv run --with silero-vad python scripts/fetch_silero_vad_model.py {{ARGS}}

# Descarga la voz Piper configurada en .env (o la pasada como argumento)
fetch-piper-voice *ARGS:
    uv run --env-file .env python scripts/fetch_piper_voice.py {{ARGS}}

# Baja los modelos Ollama que falten (chat/embeddings/consolidacion/vision) - opt-in, varios GB
pull-models:
    powershell.exe -ExecutionPolicy Bypass -File scripts\services.ps1 -Pull

# Resetea la DB del cerebro: exige server apagado, respalda y borra (seguro)
reset-db:
    powershell.exe -ExecutionPolicy Bypass -File scripts\reset_db.ps1

# -----------------------------------------------------------------------------
# 📦 RELEASE Y VERSIONADO
# -----------------------------------------------------------------------------

# Crea un nuevo commit semántico (Conventional Commits)
commit:
    uv run cz commit

# Lanza una nueva versión (bump version, changelog, tag)
release:
    uv run cz bump

# -----------------------------------------------------------------------------
# 📚 DOCUMENTACIÓN
# -----------------------------------------------------------------------------

# Sirve la documentación localmente con MkDocs
docs:
    uv run --group docs mkdocs serve

# Construye la documentación estática
docs-build:
    uv run --group docs mkdocs build

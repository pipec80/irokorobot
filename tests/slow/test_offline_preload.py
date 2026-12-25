"""Plan 0097 Task 1: the start-up's own model loads reach no host outside this machine.

A child process refuses every socket that leaves the loopback and records the host, so a
library that swallows the ``OSError`` is still caught. The child runs without the Hugging Face
offline and telemetry switches, which would stop a lookup before it reaches a socket, and with
an empty ``HF_HOME`` (the real model cache stays), so nothing done once a day is already done.
The guard sees Python's socket calls only: a native downloader that opens its own would pass
unseen.

Audio contract: nothing here reads or writes audio; Whisper, Piper and the speaker model are
only loaded.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from huggingface_hub import constants as hub_constants
import pytest
from server.settings import settings

from tests.slow.test_ocr_reading import _card
from tests.slow.test_speaker_embedding_real_model import _revision_is_cached_offline
from tests.slow.whisper_cache import whisper_is_cached

pytestmark = [pytest.mark.slow, pytest.mark.process]

_CHILD_TIMEOUT_S = 300.0
_HIDES_A_LOOKUP = ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY")

# Runs first in the child, before any library is imported. The list is printed at exit, so it
# is reported even when a load fails on the refusal.
_GUARD = """
import atexit
import json
import socket
import sys

refused = []
atexit.register(lambda: print(json.dumps(refused), flush=True))


def check(host):
    name = host.decode() if isinstance(host, bytes) else host
    if name not in (None, "localhost", "127.0.0.1", "::1"):
        refused.append(name)
        raise OSError("offline")


def guarded(real):
    def connect(self, address):
        if isinstance(address, tuple):
            check(address[0])
        return real(self, address)

    return connect


real_getaddrinfo = socket.getaddrinfo


def getaddrinfo(host, *args, **kwargs):
    check(host)
    return real_getaddrinfo(host, *args, **kwargs)


socket.getaddrinfo = getaddrinfo
socket.socket.connect = guarded(socket.socket.connect)
socket.socket.connect_ex = guarded(socket.socket.connect_ex)
"""

_START_UP_LOADS = """
import asyncio
from pathlib import Path

from server.vision import faces, ocr_reader
from server.voice import speaker_embedding

from server import stt, tts


async def load():
    stt.preload()
    tts.preload()
    await faces.warm_up()
    await speaker_embedding.warm_up()
    await ocr_reader.ocr_read_text(Path(sys.argv[1]).read_bytes())


asyncio.run(load())
"""

# Reserved names that resolve nowhere (RFC 2606, RFC 5737), each refusal swallowed.
_REACH_OUT = """
for reach in (
    lambda: socket.getaddrinfo("qqhost.invalid", 443),
    lambda: socket.socket().connect(("192.0.2.1", 443)),
    lambda: socket.socket().connect_ex(("192.0.2.2", 443)),
):
    try:
        reach()
    except OSError:
        pass

with socket.create_server(("127.0.0.1", 0)) as server:
    socket.create_connection(server.getsockname()).close()
"""

# An invented repository: the library must try the network, and the caller swallows the failure.
_LOOK_UP_A_MODEL = """
from huggingface_hub import hf_hub_download
from huggingface_hub.errors import LocalEntryNotFoundError

try:
    hf_hub_download("qqorg/qqmodel", "config.json")
except LocalEntryNotFoundError:
    pass
"""


def _run_offline(
    program: str, *arguments: str
) -> tuple[list[str], subprocess.CompletedProcess[str]]:
    """Run *program* behind the guard; the hosts it was refused and the finished child."""
    env = {name: value for name, value in os.environ.items() if name not in _HIDES_A_LOOKUP}
    with tempfile.TemporaryDirectory() as home:
        done = subprocess.run(  # noqa: S603 - the running interpreter and a fixed program
            [sys.executable, "-c", _GUARD + program, *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={
                **env,
                "HF_HOME": home,
                "HF_HUB_CACHE": hub_constants.HF_HUB_CACHE,
                "PYTHONUTF8": "1",
            },
            timeout=_CHILD_TIMEOUT_S,
            check=False,
        )
    lines = done.stdout.splitlines()
    if not lines:
        pytest.fail(f"the child printed nothing, exit code {done.returncode}:\n{done.stderr}")
    return json.loads(lines[-1]), done


def _missing_model() -> str | None:
    """The first start-up model that is not on this machine, named; ``None`` when all are."""
    voice = settings.models_dir / "piper" / f"{settings.piper_voice}.onnx"
    faces = settings.models_dir / "insightface" / "models" / settings.face_model
    import rapidocr  # noqa: PLC0415 - a dependency: a missing package fails, it never skips

    ocr = Path(rapidocr.__file__).parent / "models"
    if not whisper_is_cached():
        return f"Whisper model {settings.whisper_model!r}"
    if not voice.exists():
        return f"Piper voice {settings.piper_voice!r}"
    if not any(faces.glob("*.onnx")):
        return f"face model {settings.face_model!r}"
    if not _revision_is_cached_offline():
        return f"speaker model {settings.speaker_model!r}"
    if not all(any(ocr.glob(f"*_{part}_*.onnx")) for part in ("det", "cls", "rec")):
        return "RapidOCR's default models"
    return None


def test_the_guard_records_a_refused_host_even_when_the_caller_swallows_the_error() -> None:
    refused, done = _run_offline(_REACH_OUT)

    assert refused == ["qqhost.invalid", "192.0.2.1", "192.0.2.2"]
    assert done.returncode == 0, done.stderr


def test_the_start_up_loads_reach_no_host_outside_this_machine(tmp_path: Path) -> None:
    if (missing := _missing_model()) is not None:
        pytest.skip(f"{missing} not on disk")
    card = tmp_path / "card.jpg"
    card.write_bytes(_card())

    refused, done = _run_offline(_START_UP_LOADS, str(card))

    assert refused == [], done.stderr
    assert done.returncode == 0, done.stderr


def test_the_guard_sees_a_swallowed_hugging_face_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")  # the child must not inherit it

    refused, done = _run_offline(_LOOK_UP_A_MODEL)

    assert set(refused) == {"huggingface.co"}, done.stderr
    assert done.returncode == 0, done.stderr


def test_a_child_that_dies_silently_fails_with_its_code() -> None:
    with pytest.raises(pytest.fail.Exception, match="exit code 3"):
        _run_offline("import os\nos._exit(3)\n")

"""A local stand-in for Ollama: chat, streaming chat, embeddings and tags (Plan 0097).

It speaks just enough HTTP for the server's one Ollama seam, on a free loopback port, with no
model and no dependency. The same request always gets the same answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import random
from typing import TYPE_CHECKING, Any, Final, Self

if TYPE_CHECKING:
    from collections.abc import Callable

_EMBEDDING_DIM: Final = 768
_FIRST_REQUEST_TIMEOUT_S: Final = 30.0


def _embedding(text: str) -> list[float]:
    """A unit vector of the recall index's size, fixed by the text."""
    rng = random.Random(hashlib.sha256(text.encode()).digest())  # noqa: S311 - not a secret
    vector = [rng.gauss(0.0, 1.0) for _ in range(_EMBEDDING_DIM)]
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector]


class FakeOllama:
    """Answer every chat with one reply, after ``delay_s``.

    Attributes:
        requests: ``(path, decoded body)`` of every request, in arrival order.
        failing: While ``True`` every chat answers HTTP 500, as a model that cannot run.
    """

    def __init__(
        self,
        reply: str,
        delay_s: float = 0.0,
        *,
        # Any: decoded JSON bodies.
        answer: Callable[[dict[str, Any]], str | None] | None = None,
        embed: Callable[[str], list[float]] | None = None,
    ) -> None:
        """Keep the reply.

        Args:
            reply: What the model "says": in the JSON the classic turn and the diary ask for,
                or as plain text.
            delay_s: How long each chat takes; embeddings and tags answer at once.
            answer: The words for one chat request, or ``None`` for the usual reply.
            embed: The vector of one text, for a test that needs some texts to be near.
        """
        self._reply = reply
        self._delay_s = delay_s
        self._answer_for = answer
        self._embed = embed or _embedding
        self.failing = False
        self._chat_seen = asyncio.Event()
        self._handlers: set[asyncio.Task[None]] = set()
        self._server: asyncio.Server | None = None
        self.requests: list[tuple[str, dict[str, Any]]] = []  # Any: decoded JSON bodies

    @property
    def url(self) -> str:
        """The base URL to give the server as ``OLLAMA_URL``."""
        if self._server is None:
            raise RuntimeError("FakeOllama is not running")
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def first_request(self) -> None:
        """Wait until the first chat arrives (the start-up probe and warm-up do not count)."""
        await asyncio.wait_for(self._chat_seen.wait(), _FIRST_REQUEST_TIMEOUT_S)

    async def __aenter__(self) -> Self:
        """Start listening."""
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Stop listening and drop the calls still being answered."""
        if self._server is None:
            return
        self._server.close()
        for handler in self._handlers:
            handler.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        await self._server.wait_closed()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        # A caller that was cancelled or killed simply hangs up.
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            await self._answer(reader, writer)
        writer.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        path = head[0].split(" ")[1]
        headers = dict(line.lower().split(": ", 1) for line in head[1:] if ": " in line)
        raw = await reader.readexactly(int(headers.get("content-length", "0")))
        body = json.loads(raw) if raw else {}
        self.requests.append((path, body))
        if path == "/api/chat":
            self._chat_seen.set()
            await asyncio.sleep(self._delay_s)
        status = "500 Internal Server Error" if self.failing and path == "/api/chat" else "200 OK"
        lines = self._lines(path, body) if status == "200 OK" else [{"error": "no model"}]
        payload = "".join(f"{json.dumps(line)}\n" for line in lines).encode()
        writer.write(
            f"HTTP/1.1 {status}\r\n".encode()
            + b"Content-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        await writer.drain()

    def _lines(self, path: str, body: dict[str, Any]) -> list[dict[str, Any]]:  # Any: JSON
        match path:
            case "/api/chat":
                given = self._answer_for(body) if self._answer_for else None
                if body.get("stream"):
                    words = self._reply if given is None else given
                    delta = {"message": {"role": "assistant", "content": words}, "done": False}
                    return [delta, {"done": True}]
                content = self._content(body.get("format")) if given is None else given
                return [{"message": {"role": "assistant", "content": content}, "done": True}]
            case "/api/embed":
                text = str(body.get("input", ""))
                return [
                    {"embeddings": [self._embed(text)], "prompt_eval_count": len(text.split()) + 2}
                ]
            case _:
                return [{"models": []}]

    def _content(self, schema: object) -> str:
        """The reply in the shape the caller's JSON schema asks for."""
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if "response" in properties:
            return json.dumps({"response": self._reply, "emotion": "neutral"}, ensure_ascii=False)
        if "summary" in properties:
            return json.dumps({"summary": self._reply, "sensitivity": "normal"}, ensure_ascii=False)
        return self._reply

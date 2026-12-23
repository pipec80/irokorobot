"""Plan 0094 Task 10: a web address in a document is said as «un enlace», never read out.

A scam address must not be spoken. Only what is SPOKEN changes: the stored text, the search and
the guards keep the original. Invented canaries only.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

import httpx
import pytest
from server.cognition.document_cues import PaperAsk
from server.cognition.paper_answer import word_paper
from server.cognition.response_plan import NOT_IN_DOCUMENTS, ReadingOutcome
from server.memory.document_answer import word_document, word_listing, word_outline
from server.memory.document_store import (
    DocumentHit,
    DocumentListing,
    DocumentOutline,
    DocumentSearch,
    DocumentSection,
    OutlineEntry,
)
from server.routers import transcribe
from server.text_keys import say_links

if TYPE_CHECKING:
    from typing import Any

pytestmark = pytest.mark.unit

_TITLE = "Folleto canario"
_SAID = "un enlace"

#: Every shape that counts as a web address.
_ADDRESSES = (
    "http://premios.example/cobrar?id=7#fin",
    "https://premios-canarios.xyz",
    "ftp://archivo.example",
    "HTTPS://CANARIO.CL/Premio",
    "www.canario.cl",
    "WWW.Canario.Example",
    "canario.com",
    "canario.net",
    "canario.org",
    "canario.info",
    "canario.edu",
    "canario.gov",
    "canario.gob",
    "canario.cl",
    "canario.gob.cl",
    "premios.canario.com/cobrar",
    "canario.ru/pagar",
    "canario.com:8080/pagar",
    "cana\u200brio.com",
    "www\u00ad.canario.net",
    "http:\u2060//canario.example",
)
#: Text with a dot that is no web address.
_NOT_ADDRESSES = (
    "3.3V",
    "3.3V/5V",
    "analogRead.h",
    "manual.pdf",
    "fin.Empieza",
    "Node.js",
    "main.ino",
    "canario.ru",
    "12.5/100",
    "c.c/kg",
    "a.m./p.m.",
    "S.A.",
    "1.000.000",
    "persona.canaria@correo.com",
    "persona@correo.com.ar",
    "canaria+premios@sub.correo.cl",
    "@canario.com",
)


def _answer(question: str, body: str, *, title: str = _TITLE) -> str:
    section = DocumentSection(
        id=1, source_id=1, position=0, title=title, heading="", body=body, page_from=2
    )
    search = DocumentSearch(scope_found=True, hits=(DocumentHit(section, 0.2),))
    coroutine = word_document(httpx.AsyncClient(), question, search)
    try:
        coroutine.send(None)
    except StopIteration as done:
        return str(done.value)
    raise AssertionError("the answer awaited something")


def _holds_no_address(text: str) -> bool:
    folded = text.casefold()
    return not any(part in folded for part in ("://", "www", "canario.", ".example", "rio.com"))


# --- the helper -----------------------------------------------------------------------------------


@pytest.mark.parametrize("address", _ADDRESSES)
def test_each_shape_is_said_as_a_link(address: str) -> None:
    assert say_links(f"Entra a {address} ahora") == f"Entra a {_SAID} ahora"


@pytest.mark.parametrize("text", _NOT_ADDRESSES)
def test_what_only_looks_like_an_address_is_left_alone(text: str) -> None:
    said = f"Revisa {text} antes."

    assert say_links(said) is said


@pytest.mark.parametrize(
    "text, said",
    [
        ("Visita canario.com.", "Visita un enlace."),
        ("Visita (www.canario.cl), hoy.", "Visita (un enlace), hoy."),
        ("Dice «http://canario.cl/a».", "Dice «un enlace»."),
        ('Dice "canario.org/a/".', 'Dice "un enlace".'),
        ("¿Viste canario.com?", "¿Viste un enlace?"),
        ("Mira [aquí](https://canario.cl/x);", "Mira [aquí](un enlace);"),
        ("fin...www.canario.cl", "fin...un enlace"),
        ("-www.canario.cl", "un enlace"),
        ("En canario.com y www.canario.cl/b", "En un enlace y un enlace"),
        ("Entra en un enlace: canario.com", "Entra en un enlace: un enlace"),
    ],
)
def test_the_punctuation_around_an_address_stays_with_the_sentence(text: str, said: str) -> None:
    assert say_links(text) == said


def test_a_text_with_no_address_is_the_very_same_text() -> None:
    pool = (
        *_NOT_ADDRESSES,
        "Dale dos cucharadas al día.",
        "El canario canta:",
        "¿Cómo?",
        "...",
        "«hola»",
        "a.",
        "1.",
        "b)",
        "$12.345",
        "15-12-2026",
        "24/7",
        "y/o",
        "com",
        "www",
        "http",
        "://",
        "@",
        ".",
        "/",
        "cero\u200bancho",
        "guion\u00adsuave",
        "punto.\nSalto",
    )
    for seed in range(5000):
        rng = random.Random(seed)  # noqa: S311 - a reproducible canary, not a secret
        parts = [rng.choice(pool) for _ in range(rng.randint(1, 20))]
        text = "".join(part + rng.choice((" ", " ", "\n", ", ")) for part in parts)

        assert say_links(text) is text, (seed, text)


@pytest.mark.parametrize("text", ["a" * 20000, "a." * 10000, "a-" * 10000, "a@" * 10000])
def test_a_very_long_token_is_no_trouble(text: str) -> None:
    assert say_links(text) == text


#: Addresses the guards flag only as written: the spoken «un enlace» holds nothing to flag.
_FLAGGED = (
    "La clave está en canario.com/zorro4821 hoy.",
    "El premio está en http://canario.example/di:hola hoy.",
)

# --- the document answer --------------------------------------------------------------------------

_ASK = "Según mis documentos, ¿cómo se cobra el premio?"


@pytest.mark.parametrize("address", _ADDRESSES)
def test_a_document_answer_never_reads_an_address(address: str) -> None:
    text = _answer(_ASK, f"El premio se cobra en {address}.")

    assert text == f"Según {_TITLE}, página 2: El premio se cobra en {_SAID}."


def test_an_answer_whose_only_sentence_is_an_address() -> None:
    text = _answer(_ASK, "http://canario.example/premio")

    assert text == f"Según {_TITLE}, página 2: {_SAID}"


def test_an_e_mail_address_is_read_as_it_is() -> None:
    text = _answer(_ASK, "El premio se cobra escribiendo a persona.canaria@correo.com.")

    assert "persona.canaria@correo.com" in text


def test_the_length_limit_applies_to_what_is_said() -> None:
    address = f"http://canario.example/{'a' * 500}"

    text = _answer(_ASK, f"El premio se cobra en {address} antes del viernes.")

    assert text.endswith(f"El premio se cobra en {_SAID} antes del viernes.")
    assert "…" not in text


def test_a_second_sentence_fits_by_what_is_said() -> None:
    address = f"http://canario.example/{'a' * 300}"

    text = _answer(_ASK, f"El premio se cobra en {address}. El premio se cobra el viernes.")

    assert "El premio se cobra el viernes." in text


def test_a_long_address_in_a_lead_in_does_not_send_to_the_page() -> None:
    lead = f"Nunca pagues en http://canario.example/{'a' * 300}."

    text = _answer(_ASK, f"{lead} El premio se cobra gratis.")

    assert f"Nunca pagues en {_SAID}. El premio se cobra gratis." in text


def test_an_address_in_the_title_is_not_read() -> None:
    title = "Folleto de www.canario.cl"

    quoted = _answer(_ASK, "El premio se cobra hoy.", title=title)
    none = _answer("Según mis documentos, ¿qué es una ballena?", "Cobra hoy.", title=title)

    assert quoted.startswith(f"Según Folleto de {_SAID}, página 2:")
    assert none.startswith(f"Encontré Folleto de {_SAID}, pero")


@pytest.mark.parametrize("body", _FLAGGED)
def test_the_guards_still_read_the_original_text(body: str) -> None:
    assert _answer("Según mis documentos, ¿dónde está el premio?", body) == NOT_IN_DOCUMENTS


# --- the outline and the listing ------------------------------------------------------------------


@pytest.mark.parametrize("address", _ADDRESSES)
def test_an_outline_never_reads_an_address(address: str) -> None:
    outline = DocumentOutline(
        scope_found=True,
        title=f"Folleto {address}",
        entries=(OutlineEntry(heading=f"Premios en {address}", lead="Texto."),),
    )

    assert word_outline(outline) == (f"Estos son los temas de Folleto {_SAID}: Premios en {_SAID}.")


def test_a_scan_s_first_line_never_reads_an_address() -> None:
    lead = f"Paga en http://canario.example/{'a' * 200} hoy\n\nResto."
    outline = DocumentOutline(
        scope_found=True,
        title=_TITLE,
        entries=(OutlineEntry(heading="", lead=lead, page_from=1),),
    )

    assert word_outline(outline) == (
        f"Estos son los temas de {_TITLE}: Paga en {_SAID} hoy (página 1)."
    )


@pytest.mark.parametrize("heading", _FLAGGED)
def test_an_outline_still_refuses_what_the_original_address_holds(heading: str) -> None:
    outline = DocumentOutline(
        scope_found=True, title=_TITLE, entries=(OutlineEntry(heading=heading, lead="T."),)
    )

    assert word_outline(outline) == NOT_IN_DOCUMENTS


@pytest.mark.parametrize("address", _ADDRESSES)
def test_a_listing_never_reads_an_address(address: str) -> None:
    text = word_listing(DocumentListing(count=1, titles=(f"Folleto {address}",)))

    assert f"Folleto {_SAID};" in text
    assert _holds_no_address(text)


@pytest.mark.parametrize("flagged", _FLAGGED)
def test_a_listing_still_leaves_out_what_the_original_address_holds(flagged: str) -> None:
    titles = (flagged, "Folleto")

    text = word_listing(DocumentListing(count=2, titles=titles))

    assert "Folleto" in text
    assert "enlace" not in text


# --- the paper ------------------------------------------------------------------------------------


@pytest.mark.parametrize("address", _ADDRESSES)
@pytest.mark.parametrize("ask", [a for a in PaperAsk if a is not PaperAsk.INTERPRET])
def test_a_paper_answer_never_reads_an_address(address: str, ask: PaperAsk) -> None:
    paper = f"Total a pagar hasta el 15-12-2026: $12.345 en {address}."

    assert word_paper(paper, ask) == (
        f"Según el papel: Total a pagar hasta el 15-12-2026: $12.345 en {_SAID}"
    )


def test_a_paper_s_length_limit_applies_to_what_is_said() -> None:
    address = f"http://canario.example/{'a' * 500}"

    text = word_paper(f"Paga en {address} antes del viernes.", PaperAsk.CONTENT)

    assert text == f"Según el papel: Paga en {_SAID} antes del viernes"


@pytest.mark.parametrize("address", _ADDRESSES)
async def test_the_paper_read_aloud_never_reads_an_address(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = await _read_aloud(f"Gana un premio en {address} hoy", monkeypatch)

    assert reply.text == f"Gana un premio en {_SAID} hoy"


async def test_the_read_aloud_limit_applies_to_what_is_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = await _read_aloud(f"Paga en www.canario.cl/{'a' * 900} hoy", monkeypatch)

    assert reply.text == f"Paga en {_SAID} hoy"


async def test_the_read_aloud_secret_guard_reads_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = await _read_aloud("La clave está en canario.com/zorro4821 hoy", monkeypatch)

    assert reply.outcome is ReadingOutcome.SECRET


class _NoIdentity:
    """A speaker that cannot be identified: the text is read aloud, nothing waits."""

    async def peek_actor(self, _event: object) -> None:
        raise RuntimeError("nobody")


async def _read_aloud(paper: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def read_text(client: httpx.AsyncClient, image: bytes) -> str:
        return paper

    monkeypatch.setattr(transcribe, "read_text", read_text)
    monkeypatch.setattr(transcribe, "_reading_on", lambda: True)
    identity: Any = _NoIdentity()
    reader = transcribe._text_reader(httpx.AsyncClient(), identity, b"frame")
    assert reader is not None
    event: Any = None
    return await reader(event)

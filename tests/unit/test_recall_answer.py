"""Wording a recall answer only from what was found (Plan 0078 Task 8, ADR 0028 decision 8)."""

from __future__ import annotations

from datetime import UTC, date, datetime
import json
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from server.claim_guard import REPLACEMENT
from server.cognition.recall_cues import WhenKind
from server.exceptions import LLMError
from server.memory import conversation_summary, recall_answer
from server.memory.recall_answer import (
    NO_MEMORY,
    build_recall_messages,
    word_recall,
    word_when,
)
from server.memory.recall_search import RecallHit
from server.memory.recall_store import RecallUnit, UnitKind

pytestmark = pytest.mark.unit

_TZ = ZoneInfo("America/Santiago")
_TODAY = date(2026, 11, 4)
_GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "recall_prompt_golden.json"
_QUESTION = "¿Qué te conté del cerro?"


def _hit(unit_id: int, body: str, said: datetime, kind: UnitKind = "turn") -> RecallHit:
    unit = RecallUnit(id=unit_id, record_id=unit_id, kind=kind, body=body, said_at=said)
    return RecallHit(unit=unit, distance=None)


_HITS = (
    _hit(1, "Fuimos al cerro con Zeta y llevamos mate.", datetime(2026, 11, 3, 15, tzinfo=UTC)),
    _hit(2, "La persona contó que Omega subió el cerro.", datetime(2026, 10, 30, 15, tzinfo=UTC)),
)


async def _word(chat: AsyncMock, hits: tuple[RecallHit, ...] = _HITS) -> str:
    return await word_recall(httpx.AsyncClient(), _QUESTION, hits, today=_TODAY, tz=_TZ)


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    double = AsyncMock(return_value="Sí, ayer me contaste que fuiste al cerro con Zeta.")
    monkeypatch.setattr(recall_answer, "ollama_chat", double)
    return double


def test_the_prompt_matches_its_golden() -> None:
    messages = build_recall_messages(_QUESTION, _HITS, today=_TODAY, tz=_TZ)

    assert messages == json.loads(_GOLDEN.read_text(encoding="utf-8"))


def test_the_prompt_carries_only_the_found_units() -> None:
    messages = build_recall_messages(_QUESTION, _HITS[:1], today=_TODAY, tz=_TZ)
    text = json.dumps(messages, ensure_ascii=False)

    assert "Zeta y llevamos mate" in text
    assert "Omega" not in text
    assert len(messages) == 2


def test_the_bodies_are_capped_at_1200_characters() -> None:
    long_hits = tuple(_hit(i, "x" * 700, datetime(2026, 11, 3, tzinfo=UTC)) for i in range(3))

    user = build_recall_messages(_QUESTION, long_hits, today=_TODAY, tz=_TZ)[1]["content"]

    assert user.count("x") == 1200


async def test_the_model_answer_is_returned_and_called_as_the_plan_says(chat: AsyncMock) -> None:
    assert await _word(chat) == "Sí, ayer me contaste que fuiste al cerro con Zeta."
    assert chat.await_args is not None
    assert chat.await_args.kwargs["options"] == {"temperature": 0.1}


@pytest.mark.parametrize("error", [LLMError("x"), httpx.ConnectError("x"), TimeoutError()])
async def test_a_model_failure_uses_the_template(chat: AsyncMock, error: Exception) -> None:
    chat.side_effect = error

    assert await _word(chat) == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


_DIARY = "La persona contó que fue a la playa con Zeta."
_SPOKEN_DIARY = "Ayer me contaste que fue a la playa con Zeta."
_EPISODE_HITS = (_hit(6, _DIARY, datetime(2026, 11, 3, 15, tzinfo=UTC), "episode"),)
_OTHER_DIARY = "Conversaron sobre la playa y el mate."


@pytest.mark.parametrize("error", [LLMError("x"), httpx.ConnectError("x"), TimeoutError()])
async def test_a_diary_summary_is_spoken_to_the_owner_not_read_aloud(
    chat: AsyncMock, error: Exception
) -> None:
    """Hardware, 2026-11-16: «Ayer hablamos de esto: La persona contó que…» (option A).

    The diary's fixed opening becomes «me contaste que»; the rest is the summary as stored, so it
    is still never presented as the owner's own words (ADR 0031 decision 6).
    """
    chat.side_effect = error

    answer = await _word(chat, _EPISODE_HITS)

    assert answer == _SPOKEN_DIARY
    assert "La persona" not in answer


async def test_an_empty_answer_about_a_diary_summary_uses_the_episode_template(
    chat: AsyncMock,
) -> None:
    chat.return_value = "   "

    assert await _word(chat, _EPISODE_HITS) == _SPOKEN_DIARY


def test_the_diary_prompt_asks_for_the_opening_the_template_speaks() -> None:
    opening = recall_answer._DIARY_OPENING

    assert f"«{opening}…»" in conversation_summary._SYSTEM
    assert _DIARY.startswith(opening)


async def test_a_diary_summary_with_another_opening_keeps_hablamos_de_esto(
    chat: AsyncMock,
) -> None:
    chat.side_effect = LLMError("x")
    hits = (_hit(6, _OTHER_DIARY, datetime(2026, 11, 3, 15, tzinfo=UTC), "episode"),)

    answer = await _word(chat, hits)

    assert answer == f"Ayer hablamos de esto: {_OTHER_DIARY}"
    assert "me contaste" not in answer


async def test_the_template_follows_only_the_first_hit_kind(chat: AsyncMock) -> None:
    chat.side_effect = LLMError("x")

    answer = await _word(chat, (*_HITS[:1], *_EPISODE_HITS))

    assert answer == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


async def test_an_empty_answer_uses_the_template(chat: AsyncMock) -> None:
    chat.return_value = "   "

    assert (await _word(chat)).startswith("Ayer me contaste esto:")


@pytest.mark.parametrize(
    "said", ["No me acuerdo de eso.", "  «No me acuerdo de eso.»  ", "no me acuerdo de eso"]
)
async def test_a_model_that_still_says_it_does_not_remember_gets_the_template(
    chat: AsyncMock, said: str
) -> None:
    """Pipec's amendment (2026-11-03): with memories found, the robot always answers from them.

    On hardware the 3B model wrote the fixed phrase 12 of 12 times for a topic question whose
    two memories it had in front of it."""
    chat.return_value = said

    answer = await _word(chat)

    assert answer != NO_MEMORY
    assert answer == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


def test_the_prompt_offers_no_way_out_when_memories_were_found() -> None:
    system = str(build_recall_messages(_QUESTION, _HITS, today=_TODAY, tz=_TZ)[0]["content"])

    assert NO_MEMORY not in system
    assert "me contaste que" in system
    assert "oraciones cortas" in system
    # The 3B model repeated the word «tuteo» of the generic prompt back to Pipec; this prompt
    # asks for tú without naming it.
    assert "tuteo" not in system.lower()


async def test_a_claim_to_have_saved_is_neutralized(chat: AsyncMock) -> None:
    chat.return_value = "Ya lo guardé en mi memoria."

    assert await _word(chat) == REPLACEMENT


@pytest.mark.parametrize(
    "said",
    [
        "Cambié el aceite de mi auto.",
        "Me contaste que tu manual dice que se limpia con vinagre.",
    ],
)
async def test_an_answer_the_guard_refuses_as_action_or_source_gets_the_template(
    chat: AsyncMock, said: str
) -> None:
    """Plan 0094: here the model is retelling a memory, so a refusal would answer nothing."""
    chat.return_value = said

    assert await _word(chat) == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


@pytest.mark.parametrize(
    "said",
    [
        "Me contaste que fui al cerro con Zeta.",
        "Ayer me contaste que fuiste al cerro con mi amiga Zeta.",
        "Me contaste que yo llevé mate.",
        "Me contaste que fuiste con mis primos al cerro.",
    ],
)
async def test_an_answer_that_speaks_as_the_owner_gets_the_template(
    chat: AsyncMock, said: str
) -> None:
    """Hardware, 2026-11-04: the 3B model kept the owner's first person («fui con mi perrita»).

    A recall answer is Iroko telling the owner what the owner said, so «fui», «yo», «mi» and «mis»
    can only be the owner's words copied as Iroko's; the template quotes them instead."""
    chat.return_value = said

    assert await _word(chat) == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


@pytest.mark.parametrize(
    "said",
    [
        "Tú me dijiste que me gusta el cerro.",
        "Me contaste que me encanta subir con Zeta.",
        "Ayer me contaste que me fui al cerro con Zeta.",
    ],
)
async def test_an_answer_with_the_owners_me_gets_the_template(chat: AsyncMock, said: str) -> None:
    """«me gusta» copied from the memory is the owner's «me», not Iroko's (Plan 0097)."""
    chat.return_value = said

    assert await _word(chat) == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


@pytest.mark.parametrize(
    "said",
    [
        "Me contaste que fuiste al cerro con Zeta.",
        "Ayer me dijiste que te gusta el cerro.",
        "Me comentaste que subiste el cerro.",
        "Me lo contaste ayer: fuiste al cerro con Zeta.",
        "Me habías contado que fuiste al cerro.",
        "Me has contado que subes el cerro.",
        "Me contabas que fuiste al cerro con Zeta.",
        "Me acuerdo de que fuiste al cerro con Zeta.",
    ],
)
async def test_irokos_own_me_is_kept(chat: AsyncMock, said: str) -> None:
    chat.return_value = said

    assert await _word(chat, _HITS[:1]) == said


async def test_a_today_that_no_memory_is_from_gets_the_template(chat: AsyncMock) -> None:
    """The bodies say «hoy» on the day they were said; the answer must use the label instead."""
    chat.return_value = "Me contaste que hoy fuiste al cerro con Zeta."

    assert await _word(chat) == "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."


async def test_today_is_kept_when_a_memory_is_from_today(chat: AsyncMock) -> None:
    today_hit = _hit(3, "Hoy fuimos al cerro con Zeta.", datetime(2026, 11, 4, 15, tzinfo=UTC))
    chat.return_value = "Hoy me contaste que fuiste al cerro con Zeta."

    assert await _word(chat, (today_hit,)) == "Hoy me contaste que fuiste al cerro con Zeta."


def test_the_prompt_asks_for_the_second_person_and_the_label_day() -> None:
    system = str(build_recall_messages(_QUESTION, _HITS, today=_TODAY, tz=_TZ)[0]["content"])

    assert "«fui» por «fuiste»" in system
    assert "«mi» por «tu»" in system
    assert "entre paréntesis" in system


async def test_the_answer_is_cut_at_two_sentences(chat: AsyncMock) -> None:
    chat.return_value = "Fuiste al cerro. Llevaste mate. Y también fue Zeta."

    assert await _word(chat) == "Fuiste al cerro. Llevaste mate."


_FRIDAY = date(2026, 11, 6)
_BEACH = "Fui a la playa con Zeta y me quemé."
_NOT_RECORDED = "No tengo registrado cuándo fue."
_TUESDAY_HIT = _hit(4, _BEACH, datetime(2026, 11, 3, 15, tzinfo=UTC), "episode")


def _when(kind: WhenKind, hits: tuple[RecallHit, ...], today: date = _TODAY) -> str:
    return word_when(hits, kind, today=today, tz=_TZ)


def test_told_with_a_turn_said_yesterday_says_the_day_it_was_told() -> None:
    assert _when(WhenKind.TOLD, _HITS) == (
        "Ayer me contaste esto: Fuimos al cerro con Zeta y llevamos mate."
    )


def test_happened_with_a_turn_says_the_date_is_not_recorded_first() -> None:
    assert _when(WhenKind.HAPPENED, _HITS) == (
        f"{_NOT_RECORDED} Sí recuerdo que ayer me contaste esto: "
        "Fuimos al cerro con Zeta y llevamos mate."
    )


def test_told_with_an_episode_on_a_weekday() -> None:
    assert _when(WhenKind.TOLD, (_TUESDAY_HIT,), _FRIDAY) == "El martes hablamos de eso."


def test_happened_with_an_episode_on_a_weekday() -> None:
    assert _when(WhenKind.HAPPENED, (_TUESDAY_HIT,), _FRIDAY) == (
        f"{_NOT_RECORDED} Sí recuerdo que el martes hablamos de eso."
    )


def test_a_day_of_the_current_year_is_spoken_as_day_and_month() -> None:
    march = _hit(5, _BEACH, datetime(2026, 3, 3, 15, tzinfo=UTC))

    assert _when(WhenKind.TOLD, (march,)).startswith("El 3 de marzo me contaste esto:")
    assert "el 3 de marzo me contaste esto:" in _when(WhenKind.HAPPENED, (march,))


@pytest.mark.parametrize("kind", list(WhenKind))
def test_only_the_first_hit_is_reported(kind: WhenKind) -> None:
    answer = _when(kind, _HITS)

    assert "Zeta" in answer
    assert "Omega" not in answer
    assert "30 de octubre" not in answer


@pytest.mark.parametrize("kind", list(WhenKind))
@pytest.mark.parametrize("hits", [_HITS, (_TUESDAY_HIT,)])
def test_no_when_answer_turns_the_story_into_the_owner_second_person(
    kind: WhenKind, hits: tuple[RecallHit, ...]
) -> None:
    answer = _when(kind, hits, _FRIDAY)

    assert "fuiste" not in answer
    assert "fue el" not in answer


def test_a_happened_answer_never_states_a_date_as_the_day_of_the_event() -> None:
    answer = _when(WhenKind.HAPPENED, (_TUESDAY_HIT,), _FRIDAY)

    assert answer.startswith(_NOT_RECORDED)
    assert "el martes hablamos" in answer  # the day it was told, not the day of the trip
    assert "fue el" not in answer


def test_word_when_asks_no_model(chat: AsyncMock) -> None:
    _when(WhenKind.TOLD, _HITS)
    _when(WhenKind.HAPPENED, _HITS)

    chat.assert_not_awaited()


_LONG_STORY = (
    "Fui a la playa con Zeta. Nos metimos al agua y jugamos un rato. "
    "Después comimos sandía en la arena. Al final nos quedamos hasta tarde."
)
_FIRST_TWO = "Fui a la playa con Zeta. Nos metimos al agua y jugamos un rato."
_MAX_QUOTE = 200


def _story_hit(body: str) -> RecallHit:
    return _hit(6, body, datetime(2026, 11, 3, 15, tzinfo=UTC))


@pytest.mark.parametrize("kind", list(WhenKind))
def test_a_when_answer_quotes_at_most_two_sentences_of_the_story(kind: WhenKind) -> None:
    answer = _when(kind, (_story_hit(_LONG_STORY),))

    assert answer.endswith(f"me contaste esto: {_FIRST_TWO}")
    assert "sandía" not in answer


def test_a_single_long_sentence_is_cut_at_a_word_boundary_under_200() -> None:
    sentence = " ".join(["palabra"] * 40) + "."  # one sentence of about 320 characters
    answer = _when(WhenKind.TOLD, (_story_hit(sentence),))
    quote = answer.removeprefix("Ayer me contaste esto: ")

    assert len(quote) <= _MAX_QUOTE
    assert quote.endswith("…")
    assert quote.removesuffix("…").split(" ")[-1] == "palabra"  # no word cut in half


async def test_the_fallback_template_quotes_the_story_like_the_when_answer(
    chat: AsyncMock,
) -> None:
    chat.side_effect = LLMError("down")
    hits = (_story_hit(_LONG_STORY),)

    answer = await _word(chat, hits)

    assert answer == f"Ayer me contaste esto: {_FIRST_TWO}"


_TRIP_QUESTION = "¿Qué te conté del viaje a Puerto Lindo?"
_TRIP_HITS = (
    _hit(10, "En el viaje a Puerto Lindo comimos ceviche.", datetime(2026, 11, 3, tzinfo=UTC)),
    _hit(11, "En el viaje a Puerto Lindo subimos al faro.", datetime(2026, 11, 2, 15, tzinfo=UTC)),
)
_ONE_OF_TWO = "Me contaste que en el viaje a Puerto Lindo subiste al faro."


async def _trip(chat: AsyncMock, answer: str, hits: tuple[RecallHit, ...] = _TRIP_HITS) -> str:
    chat.return_value = answer
    return await word_recall(httpx.AsyncClient(), _TRIP_QUESTION, hits, today=_TODAY, tz=_TZ)


async def test_a_memory_the_model_left_out_is_quoted_after_its_answer(chat: AsyncMock) -> None:
    """Plan 0097: two things told of one trip, and the 3B model answered with one."""
    assert await _trip(chat, _ONE_OF_TWO) == (
        f"{_ONE_OF_TWO} Anteayer también me contaste esto: "
        "En el viaje a Puerto Lindo comimos ceviche."
    )


async def test_the_added_quote_says_the_day_it_was_told(chat: AsyncMock) -> None:
    """An old «hoy» quoted bare sounds like today (Plan 0097 review)."""
    hits = (
        _hit(
            15,
            "Hoy en el viaje a Puerto Lindo comimos ceviche.",
            datetime(2026, 10, 30, 15, tzinfo=UTC),
        ),
        _TRIP_HITS[1],
    )

    answer = await _trip(chat, _ONE_OF_TWO, hits)

    assert answer == (
        f"{_ONE_OF_TWO} El viernes también me contaste esto: "
        "Hoy en el viaje a Puerto Lindo comimos ceviche."
    )


async def test_an_unfinished_answer_is_closed_before_the_added_quote(chat: AsyncMock) -> None:
    answer = await _trip(chat, _ONE_OF_TWO.removesuffix("."))

    assert answer.startswith(f"{_ONE_OF_TWO} Anteayer también me contaste esto: ")


@pytest.mark.parametrize(
    "answer",
    [
        "Me contaste que en Puerto Lindo subiste al faro y comiste ceviche.",
        "Me contaste que subiste al faro. Y que comiste ceviche.",
        "Me contaste dos cosas. Una fue lo del faro.",
    ],
)
async def test_a_complete_or_two_sentence_answer_is_left_as_it_is(
    chat: AsyncMock, answer: str
) -> None:
    assert await _trip(chat, answer) == answer


async def test_an_answer_that_leaves_one_out_keeps_to_two_sentences(chat: AsyncMock) -> None:
    """ADR 0028 decision 8: the second sentence gives way to the memory left out."""
    answer = await _trip(chat, f"{_ONE_OF_TWO} Fue un lindo paseo.")

    assert answer == (
        f"{_ONE_OF_TWO} Anteayer también me contaste esto: "
        "En el viaje a Puerto Lindo comimos ceviche."
    )


@pytest.mark.parametrize(
    "second",
    [
        _hit(19, "En el viaje a Puerto Lindo comimos ceviche.", datetime(2026, 11, 3, tzinfo=UTC)),
        _hit(20, "La persona contó que comieron ceviche.", datetime(2026, 11, 3), "episode"),
    ],
)
async def test_a_memory_only_the_second_sentence_carries_is_not_dropped(
    chat: AsyncMock, second: RecallHit
) -> None:
    """With three memories, the third one took the place of the ceviche (Plan 0097 review)."""
    third = _hit(21, "En el viaje a Puerto Lindo compramos un mantel.", datetime(2026, 11, 3))
    answer = f"{_ONE_OF_TWO} También comiste ceviche."

    assert await _trip(chat, answer, (_TRIP_HITS[1], second, third)) == answer


async def test_only_the_first_sentence_of_the_left_out_memory_is_quoted(chat: AsyncMock) -> None:
    hits = (
        _hit(
            16,
            "En el viaje a Puerto Lindo comimos ceviche. Después llovió toda la tarde.",
            datetime(2026, 11, 3, tzinfo=UTC),
        ),
        _TRIP_HITS[1],
    )

    answer = await _trip(chat, _ONE_OF_TWO, hits)

    assert answer.endswith("En el viaje a Puerto Lindo comimos ceviche.")


async def test_nothing_is_added_past_the_length_of_a_spoken_answer(chat: AsyncMock) -> None:
    """443 characters were heard with the model down (Plan 0097 review)."""
    walked = "En el viaje a Puerto Lindo " + "caminamos por la orilla del mar " * 4 + "y cenamos."
    slept = "En el viaje a Puerto Lindo " + "dormimos en una cabaña de madera " * 4 + "y leímos."
    hits = (
        _hit(17, walked, datetime(2026, 11, 3, tzinfo=UTC)),
        _hit(18, slept, datetime(2026, 11, 2, 15, tzinfo=UTC)),
    )
    chat.side_effect = LLMError("down")

    answer = await word_recall(httpx.AsyncClient(), _TRIP_QUESTION, hits, today=_TODAY, tz=_TZ)

    assert answer == f"Anteayer me contaste esto: {walked}"


async def test_a_reworded_verb_still_carries_its_memory(chat: AsyncMock) -> None:
    hits = (
        _hit(12, "En Puerto Lindo nadamos.", datetime(2026, 11, 3, tzinfo=UTC)),
        _TRIP_HITS[1],
    )
    answer = "Me contaste que en Puerto Lindo nadaste y subiste al faro."

    assert await _trip(chat, answer, hits) == answer


async def test_a_diary_summary_or_another_subject_is_never_added(chat: AsyncMock) -> None:
    hits = (
        _TRIP_HITS[1],
        _hit(13, "La persona contó que comieron ceviche.", datetime(2026, 11, 3), "episode"),
        _hit(14, "Ayer pinté la reja.", datetime(2026, 11, 3, tzinfo=UTC)),
    )

    assert await _trip(chat, _ONE_OF_TWO, hits) == _ONE_OF_TWO


async def test_one_memory_in_other_words_is_not_quoted_again(chat: AsyncMock) -> None:
    """With nothing of the subject carried, the answer is a rewording, not an omission."""
    answer = "Me contaste que probaron pescado crudo."

    assert await _trip(chat, answer, _TRIP_HITS[:1]) == answer
    assert await _trip(chat, answer) == answer

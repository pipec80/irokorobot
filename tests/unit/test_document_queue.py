"""The document queue's pure parts: the night window, the pause, the section count, the settings.

Plan 0093 Task 5. Nothing here touches a database, a disk or a model: the worker itself is in
``tests/integration/test_document_queue.py``. Canary text only.
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError
import pytest
from server.memory import document_jobs, document_queue, document_sections
from server.memory.document_extract import ExtractedText
from server.memory.document_jobs import StagedUnit
from server.settings import Settings, settings

if TYPE_CHECKING:
    from server.memory.document_gate import DocumentFileFormat

pytestmark = pytest.mark.unit

_ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
_SANTIAGO = "America/Santiago"


def _utc(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


@pytest.fixture
def santiago(monkeypatch: pytest.MonkeyPatch) -> None:
    """The household lives in Santiago: UTC-3 in the southern summer, UTC-4 in winter."""
    monkeypatch.setattr(settings, "household_timezone", _SANTIAGO)


def _window(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(settings, "document_queue_window", text)


# --- the night window --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "utc_hour, utc_minute, inside",
    [
        (3, 59, False),  # 00:59 in Santiago (summer, UTC-3)
        (4, 0, True),  # 01:00: the window opens
        (8, 59, True),  # 05:59
        (9, 0, False),  # 06:00: the window is closed again
        (15, 0, False),
    ],
)
def test_the_default_window_is_one_to_six_in_the_household_zone(
    santiago: None, utc_hour: int, utc_minute: int, inside: bool
) -> None:
    assert document_queue.in_window(_utc(12, 9, utc_hour, utc_minute)) is inside


def test_the_window_follows_the_zone_through_the_change_of_hour(santiago: None) -> None:
    # In July Santiago is UTC-4: 01:00 there is 05:00 UTC, and 04:00 UTC is still 00:00.
    assert not document_queue.in_window(_utc(7, 15, 4, 0))
    assert document_queue.in_window(_utc(7, 15, 5, 0))
    assert not document_queue.in_window(_utc(7, 15, 10, 0))


@pytest.mark.parametrize(
    "utc_hour, inside",
    [
        (0, False),  # 21:00 local
        (1, True),  # 22:00: opens
        (4, True),  # 01:00, after midnight
        (5, False),  # 02:00: closed
        (12, False),
    ],
)
def test_a_window_may_cross_midnight(
    santiago: None, monkeypatch: pytest.MonkeyPatch, utc_hour: int, inside: bool
) -> None:
    _window(monkeypatch, "22:00-02:00")

    assert document_queue.in_window(_utc(12, 9, utc_hour)) is inside


def test_a_window_that_starts_where_it_ends_is_never_open(
    santiago: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _window(monkeypatch, "03:00-03:00")

    assert not any(document_queue.in_window(_utc(12, 9, hour)) for hour in range(24))


def test_the_window_text_reads_as_two_times() -> None:
    assert document_queue.window_bounds("01:00-06:00") == (time(1, 0), time(6, 0))
    assert document_queue.window_bounds("22:30-02:15") == (time(22, 30), time(2, 15))


# --- the pause between batches -----------------------------------------------------------------


def test_the_loop_waits_the_pause_after_a_batch_and_the_poll_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "document_queue_pause_s", 5.0)
    monkeypatch.setattr(settings, "document_queue_poll_s", 10.0)

    assert document_queue.wait_after(ran_batch=True) == 5.0
    assert document_queue.wait_after(ran_batch=False) == 10.0


# --- the sections a reading will cut into ------------------------------------------------------


def _units(*texts: str) -> list[StagedUnit]:
    return [StagedUnit(unit_index=i, text=text) for i, text in enumerate(texts)]


def test_a_paged_text_counts_the_sections_the_store_will_cut() -> None:
    units = _units("informe canario, primera pagina.", "segunda pagina canaria.")

    assert document_queue.sections_so_far("pdf", units) == 2


def test_a_text_over_the_cap_counts_as_one_more_than_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(document_sections, "MAX_PDF_SECTIONS", 3)
    # Letters, not numbers: the cleaning drops a line that repeats on page after page.
    units = _units(*(f"pagina canaria {chr(97 + i)}{chr(110 + i)}." for i in range(5)))

    assert document_queue.sections_so_far("pdf", units) == 4


def test_the_one_text_of_a_job_is_a_page_per_unit_with_its_confidences() -> None:
    units = [StagedUnit(0, "primera", 0.9), StagedUnit(1, "segunda", None)]

    text = document_jobs.extracted_from_units("pdf", units)

    assert (text.format, text.pages, text.confidences) == (
        "pdf",
        ("primera", "segunda"),
        (0.9, None),
    )


def test_the_one_text_of_a_recording_is_its_minutes_joined_into_one_page() -> None:
    units = _units("minuto uno", "", "minuto tres")

    text = document_jobs.extracted_from_units("audio", units)

    assert text.pages == ("minuto uno\nminuto tres",)
    assert text.confidences == (None,)


def test_the_worker_counts_the_sections_of_the_same_text_the_owner_reviews() -> None:
    """One function builds the text for the count, the review and the store (Task 8)."""
    units = _units("informe canario, primera pagina.", "segunda pagina canaria.")
    text = document_jobs.extracted_from_units("pdf", units)

    assert document_queue.sections_so_far("pdf", units) == len(
        document_sections.cut_sections(text, max_chars=document_sections.SECTION_MAX_CHARS)
    )


# --- the settings ------------------------------------------------------------------------------


def test_the_queue_settings_start_where_the_plan_says() -> None:
    fields = Settings.model_fields

    assert fields["document_queue_enabled"].default is False
    assert fields["document_queue_poll_s"].default == 10.0
    assert fields["document_queue_window"].default == "01:00-06:00"
    assert fields["document_queue_batch_pages"].default == 10
    assert fields["document_queue_batch_minutes"].default == 5
    assert fields["document_queue_pause_s"].default == 5.0
    assert fields["document_queue_min_free_mb"].default == 2500
    assert fields["document_queue_review_days"].default == 14
    assert fields["document_queue_ended_days"].default == 14


def test_the_env_example_names_every_queue_setting_with_its_starting_value() -> None:
    text = _ENV_EXAMPLE.read_text(encoding="utf-8")

    for line in (
        "DOCUMENT_QUEUE_ENABLED=false",
        "DOCUMENT_QUEUE_POLL_S=10.0",
        "DOCUMENT_QUEUE_WINDOW=01:00-06:00",
        "DOCUMENT_QUEUE_BATCH_PAGES=10",
        "DOCUMENT_QUEUE_BATCH_MINUTES=5",
        "DOCUMENT_QUEUE_PAUSE_S=5.0",
        "DOCUMENT_QUEUE_MIN_FREE_MB=2500",
        "DOCUMENT_QUEUE_REVIEW_DAYS=14",
        "DOCUMENT_QUEUE_ENDED_DAYS=14",
    ):
        assert f"\n{line}\n" in text


@pytest.mark.parametrize("window", ["01:00-06:00", "00:00-23:59", "22:00-02:00", "03:00-03:00"])
def test_a_window_of_two_times_is_accepted(window: str) -> None:
    assert Settings(document_queue_window=window).document_queue_window == window


@pytest.mark.parametrize(
    "window",
    ["", "01:00", "1:00-6:00", "01:00-24:00", "25:00-06:00", "01:60-06:00", "01:00 - 06:00", "a-b"],
)
def test_a_window_that_is_not_two_times_is_refused(window: str) -> None:
    with pytest.raises(ValidationError):
        Settings(document_queue_window=window)


@pytest.mark.parametrize(
    "name",
    ["document_queue_poll_s", "document_queue_pause_s"],
)
def test_the_waits_are_above_zero(name: str) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({name: 0})


@pytest.mark.parametrize(
    "name",
    [
        "document_queue_batch_pages",
        "document_queue_batch_minutes",
        "document_queue_min_free_mb",
        "document_queue_review_days",
    ],
)
def test_the_counts_are_above_zero(name: str) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({name: 0})


def test_a_batch_of_minutes_stays_within_what_the_childs_output_can_carry() -> None:
    assert Settings(document_queue_batch_minutes=20).document_queue_batch_minutes == 20
    with pytest.raises(ValidationError):
        Settings(document_queue_batch_minutes=21)


def _minutes(count: int, *, silent: frozenset[int] = frozenset()) -> list[StagedUnit]:
    """*count* canary minutes of speech (about 700 characters each); *silent* ones are empty."""
    return _units(
        *(
            ""
            if index in silent
            else " ".join(f"minuto {index} palabra canaria {word}." for word in range(30))
            for index in range(count)
        )
    )


@pytest.mark.parametrize("stored", ["audio", "video"])
def test_a_recording_counts_its_sections_the_way_docs_add_stores_it(
    stored: DocumentFileFormat,
) -> None:
    """``docs add`` joins the minutes into one page before the store cuts it (not a page each)."""
    # One short sentence a minute: several of them share one section once joined.
    units = _units(*("" if n in {3, 11} else f"minuto {n} palabra canaria." for n in range(30)))
    joined = "\n".join(unit.text for unit in units if unit.text)
    as_stored = ExtractedText(stored, (joined,), (None,))
    expected = len(
        document_sections.cut_sections(as_stored, max_chars=document_sections.SECTION_MAX_CHARS)
    )

    counted = document_queue.sections_so_far(stored, units)

    assert counted == expected
    assert counted < len(units)  # a page per minute would give at least one section each


def test_a_recording_of_only_silence_counts_no_section() -> None:
    assert document_queue.sections_so_far("audio", _minutes(5, silent=frozenset(range(5)))) == 0

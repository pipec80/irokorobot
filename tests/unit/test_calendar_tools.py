"""Unit tests for deterministic P0.3 calendar tools."""

from datetime import UTC, date, datetime

import pytest
from server.cognition.calendar_tools import (
    calculate_age,
    get_current_date,
    get_current_time,
    spoken_time,
)
from server.cognition.models import KnowledgeStatus
from server.cognition.spoken_dates import spoken_date
from server.memory import household_time
from server.settings import settings


def test_get_current_date_returns_the_injected_iso_date() -> None:
    """Reject a date tool that reads the system clock instead of its input."""
    result = get_current_date(date(2026, 8, 12))

    assert result.status is KnowledgeStatus.KNOWN
    assert result.value == "2026-08-12"


def test_calculate_age_counts_completed_years_at_birthday_boundary() -> None:
    """Reject an age calculation that rounds calendar years incorrectly."""
    before_birthday = calculate_age("2016-10-14", date(2026, 10, 13))
    on_birthday = calculate_age("2016-10-14", date(2026, 10, 14))

    assert before_birthday.value == 9
    assert on_birthday.value == 10
    assert before_birthday.status is KnowledgeStatus.KNOWN
    assert on_birthday.status is KnowledgeStatus.KNOWN


def test_calculate_age_uses_february_28_for_leap_day_birthdays_in_common_years() -> None:
    """Define the leap-day anniversary rule rather than leaving it implicit."""
    before_anniversary = calculate_age("2020-02-29", date(2021, 2, 27))
    on_anniversary = calculate_age("2020-02-29", date(2021, 2, 28))

    assert before_anniversary.value == 0
    assert on_anniversary.value == 1


def test_calculate_age_returns_unknown_for_future_or_invalid_birth_date() -> None:
    """Reject a tool that guesses an age for invalid input."""
    future = calculate_age("2027-01-01", date(2026, 8, 12))
    malformed = calculate_age("12/08/2020", date(2026, 8, 12))

    assert future.status is KnowledgeStatus.UNKNOWN
    assert malformed.status is KnowledgeStatus.UNKNOWN
    assert future.value is None
    assert malformed.value is None


def test_the_date_is_said_with_its_weekday_and_month() -> None:
    """A voice reads the date, so it is words and never the ISO form."""
    assert spoken_date(date(2026, 12, 24)) == "jueves 24 de diciembre de 2026"


@pytest.mark.parametrize(
    "clock_face,spoken",
    [
        ("00:00", "Son las doce en punto de la noche."),
        ("01:00", "Es la una en punto de la madrugada."),
        ("01:21", "Es la una y veintiuno de la madrugada."),
        ("05:22", "Son las cinco y veintidós de la madrugada."),
        ("06:23", "Son las seis y veintitrés de la mañana."),
        ("09:05", "Son las nueve y cinco de la mañana."),
        ("11:26", "Son las once y veintiséis de la mañana."),
        ("12:30", "Son las doce y treinta del mediodía."),
        ("13:31", "Es la una y treinta y uno de la tarde."),
        ("19:59", "Son las siete y cincuenta y nueve de la tarde."),
        ("20:00", "Son las ocho en punto de la noche."),
        ("23:01", "Son las once y uno de la noche."),
    ],
)
def test_the_time_is_spoken_in_words(clock_face: str, spoken: str) -> None:
    now = datetime.fromisoformat(f"2026-12-24T{clock_face}:00-03:00")

    assert spoken_time(now) == spoken


def test_the_time_tool_keeps_the_iso_value() -> None:
    result = get_current_time(datetime(2026, 12, 24, 9, 5, 42, tzinfo=UTC))

    assert result.tool_name == "get_current_time"
    assert result.status is KnowledgeStatus.KNOWN
    assert result.value == "09:05"


@pytest.mark.parametrize(
    "zone,spoken",
    [
        ("America/Santiago", "Son las once y treinta de la noche."),
        ("Asia/Tokyo", "Son las once y treinta de la mañana."),
    ],
)
def test_the_time_is_the_households(
    monkeypatch: pytest.MonkeyPatch, zone: str, spoken: str
) -> None:
    """One instant, two households: neither a fixed zone nor the machine's can pass both."""
    monkeypatch.setattr(
        household_time, "utc_now", lambda: datetime(2026, 12, 24, 2, 30, tzinfo=UTC)
    )
    monkeypatch.setattr(settings, "household_timezone", zone)

    assert spoken_time(household_time.household_now()) == spoken

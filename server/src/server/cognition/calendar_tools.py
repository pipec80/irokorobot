"""Pure deterministic calendar tools for the P0.3 controller, and how the time is said."""

from datetime import date, datetime

from server.cognition.models import KnowledgeStatus
from server.cognition.response_plan import ToolResult
from server.spoken_units import number_words

_HOURS_ON_A_CLOCK = 12
# Each part of the day with its last hour, in order.
_PARTS_OF_DAY = (
    (0, "de la noche"),
    (5, "de la madrugada"),
    (11, "de la mañana"),
    (12, "del mediodía"),
    (19, "de la tarde"),
    (23, "de la noche"),
)
_FEBRUARY = 2
_LEAP_DAY = 29
_COMMON_YEAR_LEAP_DAY_ANNIVERSARY = 28


def get_current_date(today: date) -> ToolResult:
    """Return an injected current date without reading a system clock.

    Args:
        today: Date supplied by the controller's clock boundary.

    Returns:
        A known deterministic ISO date result.
    """
    return ToolResult(
        tool_name="get_current_date",
        status=KnowledgeStatus.KNOWN,
        value=today.isoformat(),
    )


def get_current_time(now: datetime) -> ToolResult:
    """Return an injected current time without reading a system clock.

    Args:
        now: Household-local instant supplied by the controller's clock boundary.

    Returns:
        A known deterministic ISO ``HH:MM`` result.
    """
    return ToolResult(
        tool_name="get_current_time",
        status=KnowledgeStatus.KNOWN,
        value=now.strftime("%H:%M"),
    )


def spoken_time(now: datetime) -> str:
    """Return the answer to «¿qué hora es?», in words for the voice.

    Args:
        now: Household-local instant; only its hour and minute are said.

    Returns:
        A whole sentence, «Es la una y veintiuno de la madrugada.».
    """
    hour = now.hour % _HOURS_ON_A_CLOCK or _HOURS_ON_A_CLOCK
    verb = "Es la" if hour == 1 else "Son las"
    minutes = f"y {number_words(now.minute, bare=True)}" if now.minute else "en punto"
    part = next(name for last_hour, name in _PARTS_OF_DAY if now.hour <= last_hour)
    return f"{verb} {number_words(hour, feminine=True)} {minutes} {part}."


def calculate_age(birth_date: str, on_date: date) -> ToolResult:
    """Calculate completed years from a strict ISO birth date.

    Args:
        birth_date: Date of birth in exact ``YYYY-MM-DD`` form.
        on_date: Date on which age is evaluated.

    Returns:
        A known integer age or an unknown result with a safe reason.
    """
    born = _parse_iso_date(birth_date)
    if born is None:
        return _unknown_age("birth date must use strict ISO YYYY-MM-DD format")
    if born > on_date:
        return _unknown_age("birth date is in the future")
    anniversary = _anniversary_in_year(born, on_date.year)
    age = on_date.year - born.year
    if on_date < anniversary:
        age -= 1
    return ToolResult(
        tool_name="calculate_age",
        status=KnowledgeStatus.KNOWN,
        value=age,
    )


def _parse_iso_date(value: str) -> date | None:
    """Return an exact ISO date or no value for malformed input."""
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    if parsed.isoformat() != value:
        return None
    return parsed


def _anniversary_in_year(birth_date: date, year: int) -> date:
    """Return the birthday anniversary, using February 28 for leap-day births."""
    if birth_date.month == _FEBRUARY and birth_date.day == _LEAP_DAY:
        try:
            return birth_date.replace(year=year)
        except ValueError:
            return date(year, _FEBRUARY, _COMMON_YEAR_LEAP_DAY_ANNIVERSARY)
    return birth_date.replace(year=year)


def _unknown_age(reason: str) -> ToolResult:
    """Build one safe unknown age result."""
    return ToolResult(
        tool_name="calculate_age",
        status=KnowledgeStatus.UNKNOWN,
        reason=reason,
    )

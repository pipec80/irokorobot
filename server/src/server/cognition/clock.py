"""The one production clock of the cognition layer (Plan 0055)."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from server.settings import settings

__all__ = ["household_now", "household_zone", "utc_now"]


def utc_now() -> datetime:
    """Return the current aware UTC timestamp for production boundaries."""
    return datetime.now(UTC)


def household_zone() -> ZoneInfo:
    """Return the household time zone of ``HOUSEHOLD_TIMEZONE`` (ADR 0028 decision 7)."""
    return ZoneInfo(settings.household_timezone)


def household_now() -> datetime:
    """Return the current instant on the household's clock, whatever the machine's zone is.

    Returns:
        An aware datetime in ``HOUSEHOLD_TIMEZONE``.
    """
    return utc_now().astimezone(household_zone())

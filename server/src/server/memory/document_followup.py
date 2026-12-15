"""The document a voice answer just read, and the held title said with no cue (Plan 0093 D-27, D-28).

One in-process slot holds **ids only**: the person identified on the turn, the source that answered
and the instant. It follows the short-term session's rules (ADR 0020): another identified person,
``WORKING_MEMORY_IDLE_SECONDS`` of silence, another document answer or a restart ends it; an unknown
or ambiguous turn neither reads nor extends it. The slot only yields a source id: the answer still
runs the whole ``document_reply`` order (identity, levels, policy, audit row, read), and a source
that is deleted, replaced or not readable at this turn's levels finds nothing there.

The held-title cue (D-28) is ``cognition.held_titles``. Nothing here logs a title or a text.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from server.settings import settings

if TYPE_CHECKING:
    from datetime import datetime

__all__ = ["FOLLOWUP_SLOT", "FollowupSlot"]


@dataclass
class _Followup:
    person_id: int
    source_id: int
    at: datetime


class FollowupSlot:
    """The one document of the last answer, bound to the person it was read for."""

    def __init__(self) -> None:
        """Start empty."""
        self._followup: _Followup | None = None

    def __repr__(self) -> str:
        """Say whether a document waits, never which."""
        return f"FollowupSlot(open={self._followup is not None})"

    def remember(self, person_id: int, source_id: int, now: datetime) -> None:
        """Hold *source_id* for *person_id*, replacing any earlier one (a new answer renews it)."""
        self._followup = _Followup(person_id=person_id, source_id=source_id, at=now)

    def _live(self, now: datetime) -> _Followup | None:
        followup = self._followup
        if followup is not None and now - followup.at >= timedelta(
            seconds=settings.working_memory_idle_seconds
        ):
            self._followup = None
        return self._followup

    def is_open(self, now: datetime) -> bool:
        """Whether a document waits and its silence has not run out."""
        return self._live(now) is not None

    def observe(self, person_id: int | None, now: datetime) -> None:
        """Apply one turn's speaker: another identified person ends the slot; unknown leaves it."""
        followup = self._live(now)
        if followup is not None and person_id is not None and followup.person_id != person_id:
            self._followup = None

    def source_for(self, person_id: int | None, now: datetime) -> int | None:
        """Return the source of the last answer to its own person, else ``None``.

        Another identified person ends the slot on the spot; an unknown speaker (``None``) gets
        nothing and leaves it as it is.
        """
        self.observe(person_id, now)
        followup = self._live(now)
        if followup is None or person_id != followup.person_id:
            return None
        return followup.source_id

    def reset(self) -> None:
        """Forget the document."""
        self._followup = None


#: The server's one slot.
FOLLOWUP_SLOT: Final = FollowupSlot()

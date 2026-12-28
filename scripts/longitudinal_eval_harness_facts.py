"""What a report of a process run must name (Plan 0097 D-8, D-9, rulings R-37 and R-49).

Also what the parent knows of this installation that the child is handed: the model names and
where restic is. Settings are compared and named, never their values.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from server.settings import Settings, settings

from scripts.harness_protocol import (
    BACKUP_SETTINGS,
    COMPRESSED_CADENCES,
    MODEL_SETTINGS,
    REDIRECTED_SETTINGS,
    REPLACED_SENSES,
    SWITCHES_ON,
)
from scripts.longitudinal_eval_models import HarnessFacts

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: Named elsewhere in the report, or set by the harness: not compared with the defaults.
_NOT_COMPARED = frozenset(
    name.lower()
    for name in (
        *REDIRECTED_SETTINGS,
        *SWITCHES_ON,
        *MODEL_SETTINGS,
        *BACKUP_SETTINGS,
        *(cadence.setting for cadence in COMPRESSED_CADENCES),
    )
)


def installation_models() -> dict[str, str]:
    """This installation's model names, so the robot measured is the one to be delivered."""
    return {name: str(getattr(settings, name.lower())) for name in MODEL_SETTINGS}


def installation_restic() -> str | None:
    """The restic this installation would run, if it is there."""
    return shutil.which(settings.restic_executable)


def differing_settings() -> list[str]:
    """The settings this installation changes and the child takes at the product's default.

    Paths and secrets are not looked at.

    Returns:
        Their names, as the environment writes them. Never a value.
    """
    return [
        name.upper()
        for name, field in Settings.model_fields.items()
        if name not in _NOT_COMPARED
        and not any(kind in str(field.annotation) for kind in ("Path", "Secret"))
        and getattr(settings, name) != field.get_default(call_default_factory=True)
    ]


def _backup_note(restic: str | None) -> str:
    if restic is None:
        return (
            "restic is not installed here: backup and restore are UNSUPPORTED, and so is every "
            "step after a restore."
        )
    return (
        "Backup and restore are the real iroko-admin commands, with this machine's restic, over "
        "a repository and an invented password in the scenario's own folder. The owner's face "
        "and voice are enrolled again after a restore, and the copy a restore sets aside "
        "(backups/before-restore-…) is the owner's to delete: not searched."
    )


def harness_facts(models: Mapping[str, str], retries: Sequence[str]) -> HarnessFacts:
    """What a report of a process run must name.

    Args:
        models: The model names the child was given.
        retries: The scenarios played again, each with why.

    Returns:
        What was replaced, changed and left out.
    """
    restic = installation_restic()
    differing = differing_settings()
    notes = [
        "The child reads no .env: every setting not listed here, thresholds included, is the "
        "product's default. The model names are this installation's.",
        "Settings this installation changes, which the child took at the product's default "
        f"(paths and secrets not compared): {', '.join(differing)}."
        if differing
        else "No other setting of this installation differs from the product's defaults (paths "
        "and secrets not compared).",
        "Time: the child's clock starts at the suite's starts_at and ticks on, and a restart or "
        "a restore may move it whole days. time.monotonic is not moved, nor is SQLite's 'now': "
        "what SQLite stamps itself carries the real date (Plan 0097 D-9).",
        "Provenance and observed items are read from the owner's own export (iroko-admin export "
        "all, over a copy of the database). The export of a confirmed fact names no asserter.",
        "Observed items are the current facts, relations and proposals. The product proposes "
        "only likes, dislikes and prefers, so another forbidden item is met by the words.",
        "Derivatives: the rows of fact, episode, summary and embedding, orphan vectors, and for "
        "cache the bytes of omnibot.db, its WAL and deletions.jsonl, read as UTF-8 with JSON "
        "escapes, accents and case folded, plus the terms of the text indexes. The export, the "
        "logs, spoken.jsonl and senses.json are copies of the harness or the owner: not "
        "searched. One that was never seen present in the scenario is not counted as deleted.",
        _backup_note(restic),
    ]
    return HarnessFacts(
        replaced_senses=list(REPLACED_SENSES),
        redirected_settings=[*REDIRECTED_SETTINGS, *(BACKUP_SETTINGS if restic else ())],
        switches_on=list(SWITCHES_ON),
        cadences=[
            f"{c.setting}={c.used} (the product's is {c.product})" for c in COMPRESSED_CADENCES
        ],
        models=[f"{name}={value}" for name, value in models.items()],
        notes=notes,
        retries=list(retries),
    )

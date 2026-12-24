"""The closed list of document types a question may name, shared by the document grammars."""

from __future__ import annotations

from typing import Final

__all__ = ["DOCUMENT_TYPES"]

#: The closed list of document types a cue may name (folded).
DOCUMENT_TYPES: Final = (
    "manual",
    "receta",
    "documento",
    "instructivo",
    "guia",
    "carta",
    "informe",
    "contrato",
    "nota",
    "folleto",
    "papel",
    # A real session asked about «la epicrisis» of a stored file (Plan 0092 Task 18).
    "epicrisis",
    # «¿qué dice mi examen de sangre sobre la glucosa?» (Plan 0096, ADR 0044 decision 4).
    "examen",
)

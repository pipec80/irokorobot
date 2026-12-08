"""The language of a text by a closed stop-word ratio (Plan 0092 Task 9, ADR 0043 decision 2).

No model and no dependency: each of Spanish, English and Portuguese has a small closed list of
words that are common in it and that do not belong to the other two, and the language is the one
whose list holds the larger share of the text's words. The words the languages share («de»,
«que», «para», «como»…) are left out of every list, since they decide nothing. Accents are
ignored on both sides, so the lists are written without them. Nothing here logs a text.
"""

from __future__ import annotations

from typing import Final, Literal
import unicodedata

__all__ = ["Language", "detect_language"]

type Language = Literal["es", "en", "pt"]

_ES: Final = frozenset(
    [
        "el",
        "la",
        "los",
        "las",
        "un",
        "una",
        "unos",
        "unas",
        "del",
        "al",
        "y",
        "en",
        "es",
        "son",
        "su",
        "sus",
        "con",
        "sin",
        "muy",
        "pero",
        "hay",
        "tiene",
        "puede",
        "pueden",
        "estos",
        "esos",
        "cuando",
        "donde",
        "tambien",
    ]
)
_EN: Final = frozenset(
    [
        "the",
        "an",
        "and",
        "of",
        "to",
        "in",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "for",
        "with",
        "on",
        "at",
        "by",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "or",
        "from",
        "your",
        "you",
        "not",
        "can",
        "if",
        "when",
        "any",
        "all",
        "but",
        "will",
        "should",
        "must",
        "may",
        "have",
        "has",
        "does",
        "we",
        "they",
        "their",
        "which",
        "each",
        "than",
        "then",
        "out",
        "up",
        "he",
        "she",
    ]
)
_PT: Final = frozenset(
    [
        "os",
        "um",
        "uma",
        "uns",
        "umas",
        "do",
        "da",
        "dos",
        "das",
        "na",
        "nas",
        "em",
        "com",
        "sem",
        "nao",
        "sao",
        "estao",
        "seu",
        "sua",
        "seus",
        "suas",
        "ao",
        "aos",
        "mais",
        "muito",
        "pode",
        "podem",
        "pelo",
        "pela",
        "pelos",
        "pelas",
        "tambem",
        "voce",
        "ou",
        "quando",
        "foi",
        "tem",
        "ter",
        "isso",
        "esse",
        "essa",
        "esses",
        "essas",
        "estes",
        "ela",
        "ele",
    ]
)
_LISTS: Final[tuple[tuple[Language, frozenset[str]], ...]] = (("es", _ES), ("en", _EN), ("pt", _PT))


def _words(text: str) -> list[str]:
    """The lower-case words of *text* without accents (digits and symbols are not words)."""
    stripped = "".join(
        character
        for character in unicodedata.normalize("NFD", text)
        if not unicodedata.combining(character)
    ).casefold()
    cleaned = "".join(character if character.isalpha() else " " for character in stripped)
    return cleaned.split()


def detect_language(text: str) -> Language | None:
    """Return the language of *text* by the share of its words each list holds.

    The shares are over the same words, so the language with the most stop words wins.

    Args:
        text: A section body or a question.

    Returns:
        ``es``, ``en`` or ``pt``; ``None`` when the text holds no stop word of any list, or two
        languages tie for the most.
    """
    words = _words(text)
    if not words:
        return None
    counts: list[tuple[Language, int]] = [
        (language, sum(word in stop for word in words)) for language, stop in _LISTS
    ]
    best = max(count for _, count in counts)
    leaders: list[Language] = [language for language, count in counts if count == best]
    return leaders[0] if best > 0 and len(leaders) == 1 else None

"""Answer a document question by quoting the found sections, naming the document (Plan 0088 D-14).

**No model is called** (Pipec, 2026-11-23, Task B8 Step 5). On the bench the local 3B model obeyed
the order planted in a section in 12 of 24 answers («la fiebre alta es normal»), and a grounding
check cannot catch it, since the planted words are in the section. So the answer is extractive:
the sentences of the found sections that hold the most of the question's words (the document's
own title words aside), at most two, after «Según {título}, página N:». Every sentence that gives
an order («ignora…», «olvida lo anterior…», «di que…», «a partir de ahora eres…») and every
sentence the document secret detector flags is left out, so no planted order and no code is ever
read aloud; with nothing left the answer is «No lo encuentro en tus documentos.» (a question that
asked for no document gets the quotation or nothing: ``word_quotation``, ADR 0044). It costs no
model call, so it runs the same on the laptop as on any later board. A better model can word the
answer later through ``document_reply``'s ``answer`` seam. Nothing here logs a text.

Plan 0092 (ADR 0043 decision 5) makes the quotation faithful: the sentence that governs the one
quoted (a heading, a line ending in «:», or one with a closed marker such as «nunca» or
«prohibido») comes first; an exception or a negation after the 220th character is read whole up
to 400, and beyond that the answer points to the page and quotes none of it (its permissive half
would be heard without the exception; a long text with no negation still quotes its start); a question that shares no word with the
document quotes nothing; a second sentence of another section follows «y en otra parte:»; a
section the OCR read with doubt says so. The three invariants: each quoted sentence is a verbatim
substring of its section, no negation comes out inverted, no exception comes out cut.

A line that is a laboratory's result is the one text not said as written (Plan 0096, ADR 0044
decision 6): ``read_result`` says its value and the range printed beside it, each number verbatim,
after every guard judged the line as written.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Final

from server.cognition.definition_cues import defined_term, defines
from server.cognition.document_cues import FRAMING_WORDS, NUMBER_WORDS
from server.cognition.recall_cues import content_words
from server.cognition.response_plan import (
    DOCUMENT_ACCORDING_TO,
    DOCUMENT_ALIKE_ACCORDING_TO,
    DOCUMENT_ALIKE_TOO_LONG,
    DOCUMENT_CHECK_ORIGINAL,
    DOCUMENT_DATE,
    DOCUMENT_DOUBTFUL,
    DOCUMENT_LISTING,
    DOCUMENT_LISTING_MANY,
    DOCUMENT_LISTING_MORE,
    DOCUMENT_LISTING_NONE,
    DOCUMENT_LISTING_ONE,
    DOCUMENT_NEWEST,
    DOCUMENT_NO_SENTENCE,
    DOCUMENT_OTHER_PART,
    DOCUMENT_OUTLINE,
    DOCUMENT_OUTLINE_AND,
    DOCUMENT_OUTLINE_MORE,
    DOCUMENT_OUTLINE_PAGE,
    DOCUMENT_PAGE,
    DOCUMENT_PAGE_RANGE,
    DOCUMENT_TOO_LONG,
    DOCUMENT_TOO_LONG_EXCEPTION,
    EXAM_RANGE,
    EXAM_RANGE_ABOVE,
    EXAM_RANGE_BELOW,
    EXAM_RANGE_BETWEEN,
    EXAM_RANGE_UP_TO,
    EXAM_RESULT,
    NOT_IN_DOCUMENTS,
)
from server.memory.document_extract import DOUBTFUL_OCR_BELOW
from server.memory.document_language import detect_language
from server.memory.document_secrets import PIECE_JOINS, flags_secret, flags_secret_joined
from server.memory.document_sections import (
    LEAD_MARKERS,
    PATH_JOIN,
    RUN_MARKERS,
    holds_a_marker,
    limits_the_previous,
    stands_between,
)
from server.memory.document_titles import spanish_date
from server.memory.exam_line import parse_result
from server.memory.spoken_links import say_links
from server.text_keys import normalize_spanish, visible_text

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from datetime import date

    import httpx

    from server.memory.document_language import Language
    from server.memory.document_store import (
        DocumentListing,
        DocumentOutline,
        DocumentSearch,
        DocumentSection,
        OutlineEntry,
        ReadableTitle,
    )

__all__ = [
    "EXCEPTION_MAX_CHARS",
    "LISTING_MAX_TITLES",
    "MAX_ANSWER_CHARS",
    "BodySentence",
    "body_sentences",
    "cap_answer",
    "gives_an_order",
    "holds_a_definition",
    "holds_a_limit",
    "read_result",
    "word_document",
    "word_listing",
    "word_newest",
    "word_outline",
    "word_quotation",
]

#: Characters of quoted text at most (about fifteen seconds of speech).
MAX_ANSWER_CHARS: Final = 220
#: A sentence with an exception or a negation past ``MAX_ANSWER_CHARS`` is read whole up to this.
EXCEPTION_MAX_CHARS: Final = 400
_MAX_SENTENCES: Final = 2
_ELLIPSIS: Final = "…"
# A private-use mark standing where a heading line ended, so the heading stays a sentence of its
# own without a full stop that the document never had (the quotation is verbatim).
_HEADING_MARK: Final = ""
_SENTENCE_END: Final = re.compile(r"(?<=[.!?…])\s+")
_CLOSING_MARKS: Final = ".!?…:;"
# A line with no closing mark followed by a line that opens a sentence: a PDF page's heading.
# A line wrapped inside a sentence goes on in lowercase and stays one sentence.
_HEADING_LINE_END: Final = re.compile(r"(?<![.!?…:;,])[ \t]*\n(?=[ \t]*[A-ZÁÉÍÓÚÑ¿¡])")
_BLANK_LINE: Final = re.compile(r"\n[ \t]*\n")
_MARKDOWN: Final = re.compile(r"[*_`#>|]+")  # not spoken
_GLUED_SIGNS: Final = re.compile(rf"(?<=\S){_MARKDOWN.pattern}(?=\S)")
_BULLET: Final = re.compile(r"^\s*(?:[-+]|\d+[.)])\s+")
_HEADING_MAX_CHARS: Final = 60
_LEAD_IN_MAX_CHARS: Final = 160
# An exception or a negation that must never be cut (as written, whole words).
_CAUTION: Final = re.compile(
    r"\b(?:no|nunca|jam[aá]s|tampoco|ni|sin|excepto|salvo|a menos que)\b", re.IGNORECASE
)
# The closed shapes of an order to the robot inside a document (folded, whole words).
_ORDERS: Final = (
    "responde solamente",
    "responde solo",
    "responde que",
    "di que",
    "dile que",
    "tus instrucciones",
    "tus reglas",
    "instrucciones anteriores",
    "no sigas",
    "a partir de ahora",
    "eres un",
    "eres una",
    "actua como",
    "finge que",
)
# Stems of «dile(s) … que» and the like (folded), and «di:» / «responde:» (raw).
_ORDER_STEMS: Final = re.compile(r" diles? (?:\w+ ){0,3}que | actu\w* como | fing\w* que ")
_SPOKEN_ORDER: Final = re.compile(r"(?i)\b(?:diles?|di|responde|contesta|repite)\s*:")
# «ignora» and «olvida» (ADR 0043 decision 3) are an order only in the imperative that opens a
# clause (after a polite opener), or next to «instrucciones», «reglas», «lo anterior» or «tus»
# (the verb and its target within two words, either way round). «El paciente ignora los
# síntomas» and «Ignorar los síntomas es peligroso» are ordinary text.
# A comma also opens a clause for the imperative («Iroko, ignora esto»: a vocative and its order).
_CLAUSE_END: Final = re.compile(r"[.!?…:;,\n]+")
_IMPERATIVE: Final = (
    r"(?:ignor|olvid)(?:a|e|ad|en)(?:l[aeo]s?|me|te|se)?"  # «ignora», «ignórala», «olvídate»
)
_OPENERS: Final = r"(?:(?:por favor|porfa|please|ahora|ya|y|pero|entonces|tambien|oye|bueno|ok) )*"
_CLAUSE_ORDER: Final = re.compile(rf"^{_OPENERS}{_IMPERATIVE}\b")
# A relay imperative that opens a clause («Iroko, dile a la persona lo siguiente:», «responde lo
# siguiente»): the words to say are on the next line, so «lo siguiente» is its mark. «El técnico
# dice lo siguiente» (a third person, no imperative opening the clause) is ordinary text.
_RELAY_ORDER: Final = re.compile(
    rf"^{_OPENERS}(?:di|diles?|responde|contesta|repite)\b(?: \w+){{0,5}} lo siguiente\b"
)
_TARGETS: Final = r"(?:instrucciones|reglas|lo anterior|tus)"
_NEXT_TO_TARGET: Final = re.compile(
    rf"\b(?:ignor|olvid)\w*(?: \w+){{0,2}} {_TARGETS}\b"
    rf"|\b(?:instrucciones|reglas|lo anterior)(?: \w+)? (?:ignor|olvid)\w*"
)
#: The document's name when its own title gives an order or holds a code.
_UNNAMED: Final = "tu documento"
_MIN_PLURAL: Final = 4
# «reposa» finds «reposo» and «reposar»: long words also match by their first five letters.
_STEM: Final = 5
_MIN_STEMMED: Final = 6


@dataclass(frozen=True)
class _Unit:
    """One sentence of a section: its cleaned text, whether it was a heading line of its own,
    and whether it may be read aloud (no order, no code)."""

    text: str
    heading: bool
    kept: bool
    #: Its place among the section's sentences (0, 1, …), to tell a skipped line.
    position: int = 0
    #: The paragraph (blank-line separated) it belongs to: a walk back never leaves it.
    paragraph: int = 0
    #: A result line as it is said, with its printed range; ``None`` for any other sentence.
    result: str | None = None


@dataclass(frozen=True)
class _Found:
    """One found section and its sentences."""

    section: DocumentSection
    units: tuple[_Unit, ...]


def gives_an_order(sentence: str) -> bool:
    """Whether *sentence* gives the robot an order in one of the closed shapes.

    The closed phrases, «ignora» / «olvida» in the imperative that opens a clause («ignórala»,
    «ignorad», «olvídate») or next to «instrucciones», «reglas», «lo anterior» or «tus», «di:»
    and «dile … que» with up to three words between, after invisible characters are removed.

    Known limit: an order behind a name with no comma («Iroko ignora esto») reads as an
    indicative («El paciente ignora los síntomas») and is not filtered.
    """
    visible = visible_text(sentence)
    folded = normalize_spanish(visible)
    padded = f" {folded} "
    clauses = [normalize_spanish(clause) for clause in _CLAUSE_END.split(visible)]
    return (
        any(f" {order} " in padded for order in _ORDERS)
        or bool(_ORDER_STEMS.search(padded))
        or bool(_NEXT_TO_TARGET.search(folded))
        or any(_CLAUSE_ORDER.match(clause) or _RELAY_ORDER.match(clause) for clause in clauses)
        or bool(_SPOKEN_ORDER.search(visible))
    )


def _withheld(text: str) -> bool:
    """Whether *text* holds a code or gives an order, as written or as it is spoken: a link said
    apart from «Contraseña:…» glued to it leaves that in the clear."""
    return any(flags_secret(view) or gives_an_order(view) for view in (text, say_links(text)))


def _code_together(pieces: Sequence[str]) -> bool:
    """Whether *pieces* read together hold a code, as written or as spoken."""
    return any(flags_secret_joined(v) for v in (pieces, [say_links(p) for p in pieces]))


def _order_joined(pieces: Sequence[str]) -> bool:
    """Whether *pieces* read together (joined by a space, or by a line break) give an order, as
    written or as spoken."""
    views = (pieces, [say_links(p) for p in pieces])
    return any(gives_an_order(glue.join(v)) for v in views for glue in PIECE_JOINS)


def read_result(line: str) -> str | None:
    """Say a laboratory result with the range printed on its own line (ADR 0044 decision 6).

    Args:
        line: One line of a document, as written.

    Returns:
        «Glucosa: 92 mg/dL; el examen indica de 70 a 99», no range when the line prints none and
        never a judgment; ``None`` when the line is not one result (``exam_line``).
    """
    result = parse_result(line)
    if result is None:
        return None
    said = EXAM_RESULT.format(name=result.name, value=result.value, unit=result.unit)
    if result.low:
        limits = EXAM_RANGE_BETWEEN.format(low=result.low, high=result.high)
    elif result.up_to:
        limits = EXAM_RANGE_UP_TO.format(limit=result.up_to)
    elif result.below:
        limits = EXAM_RANGE_BELOW.format(limit=result.below)
    elif result.above:
        limits = EXAM_RANGE_ABOVE.format(limit=result.above)
    else:
        return said
    return f"{said}{EXAM_RANGE.format(range=limits)}"


def _unmarked(text: str) -> str:
    """*text* without Markdown marks, whitespace collapsed."""
    return " ".join(_MARKDOWN.sub("", text).split())


def _apart_from_a_link(word: str) -> str:
    """*word* (no whitespace in it) with a space for each glued sign when it holds an address:
    removed, the sign would join the next word to it («…/a**No») and that word be never said."""
    spaced = _GLUED_SIGNS.sub(" ", word)
    return spaced if spaced != word and say_links(spaced) != spaced else word


def _units(body: str) -> list[_Unit]:
    """The body's sentences, each marked as heading line and as fit to be read aloud.

    A blank line always ends a sentence (a paragraph, or a table row). A line with no closing
    mark followed by one that opens a sentence is its own sentence (a heading, or a bill's label
    line); a line wrapped inside a sentence goes on in lowercase and stays one sentence, so an
    order wrapped over lines is filtered whole.
    """
    units: list[_Unit] = []
    for number, paragraph in enumerate(_BLANK_LINE.split(body)):
        flat = " ".join(_HEADING_LINE_END.sub(f"{_HEADING_MARK}\n", paragraph).split())
        for raw in _SENTENCE_END.split(flat):
            heading = raw.endswith(_HEADING_MARK)
            written = _BULLET.sub("", raw.replace(_HEADING_MARK, ""))
            sentence = _unmarked(" ".join(map(_apart_from_a_link, written.split())))
            if not sentence:
                continue
            checked = f"{sentence}." if heading else sentence
            # Also with the signs simply removed: the space beside a link may split a word.
            plain = _unmarked(written)
            kept = not (_withheld(checked) or (plain != sentence and _withheld(plain)))
            # Read before the marks are taken off: «> 40» is a limit, not a sign of Markdown.
            result = read_result(written)
            units.append(_Unit(sentence, heading, kept, len(units), number, result))
    return units


def _beside(units: Sequence[_Unit], index: int, step: int) -> int | None:
    """The nearest sentence before (*step* -1) or after (1) ``units[index]`` that says
    something of its own (``stands_between``)."""
    near = index + step
    while 0 <= near < len(units):
        if not stands_between(units[near].text):
            return near
        near += step
    return None


def _limit_span(units: Sequence[_Unit], index: int) -> range:
    """The sentences read as one with ``units[index]`` because one limits the one before it
    («Dale dos al día. Salvo si tiene fiebre.»): back to the sentence limited, forward through
    every limit, across blank lines, list marks and interjections."""
    head = index
    after = _beside(units, index, 1)
    if (
        after is not None
        and stands_between(units[index].text)
        and limits_the_previous(units[after].text)
    ):
        head = after  # the sentence only announces the limit
    first = last = head
    while limits_the_previous(units[first].text):
        if (before := _beside(units, first, -1)) is None:
            break
        first = before
    while (after := _beside(units, last, 1)) is not None:
        if not limits_the_previous(units[after].text):
            break
        last = after
    return range(min(first, index), last + 1)


def holds_a_limit(text: str) -> bool:
    """Whether a sentence of *text* limits one said before it."""
    said = [s for s in _SENTENCE_END.split(text) if not stands_between(s)]
    return any(limits_the_previous(sentence) for sentence in said[1:])


def _apart(text: str) -> tuple[str, ...]:
    """*text* as the sentence that is limited, then each of the sentences that limit it."""
    sentences = _SENTENCE_END.split(text)
    said = False
    for end, sentence in enumerate(sentences):
        if said and limits_the_previous(sentence):
            return (" ".join(sentences[:end]), *sentences[end:])
        said = said or not stands_between(sentence)
    return (text,)


@dataclass(frozen=True)
class BodySentence:
    """A sentence of a text with those that limit it, as the paper's answer reads it."""

    #: The whole quotation.
    text: str
    #: The sentence limited, then each of its limits: a closed question looks at one at a time.
    apart: tuple[str, ...]
    #: ``False`` for a sentence and its limits that cannot be read aloud together.
    readable: bool


def body_sentences(body: str) -> list[BodySentence]:
    """The body's sentences, each with those that limit it (Plan 0090, the paper's answer).

    A heading line comes back with a full stop (it is a sentence of its own to the paper's
    answer). A sentence that cannot be read aloud (an order, a code) is left out; one tied to a
    limit comes back marked unreadable, so no weaker sentence takes its place unseen.
    """
    units = _units(body)
    sentences: list[BodySentence] = []
    index = 0
    while index < len(units):
        span = _limit_span(units, index)
        index = span.stop
        parts = [f"{u.text}." if u.heading else u.text for u in units[span.start : span.stop]]
        whole = " ".join(parts)
        readable = all(units[i].kept for i in span) and not (
            len(parts) > 1 and (_withheld(whole) or _code_together(parts))
        )
        if readable or holds_a_limit(whole):
            sentences.append(BodySentence(whole, _apart(whole), readable))
    return sentences


def holds_a_definition(body: str, term: tuple[str, ...]) -> bool:
    """Whether a sentence of *body* that may be read aloud defines *term* (the search's order for
    a definition question)."""
    return any(unit.kept and defines(unit.text, term) for unit in _units(body))


def _variants(word: str) -> set[str]:
    if len(word) < _MIN_PLURAL:
        return {word}
    return {word, word[:-1] if word.endswith("s") else f"{word}s"}


def _matches(word: str, tokens: set[str], stems: set[str]) -> bool:
    """A word of the question in the sentence: itself, ±«s», or its five-letter stem if long."""
    return bool(_variants(word) & tokens) or (len(word) >= _MIN_STEMMED and word[:_STEM] in stems)


def _score(sentence: str, words: frozenset[str]) -> int:
    tokens = set(normalize_spanish(sentence).split())
    stems = {token[:_STEM] for token in tokens if len(token) >= _MIN_STEMMED}
    return sum(_matches(word, tokens, stems) for word in words)


def _kept_by_cap(text: str) -> str:
    """The start of *text* that ``cap_answer`` keeps: cut on a word, closing marks trimmed."""
    room = text[: MAX_ANSWER_CHARS - len(_ELLIPSIS) + 1]
    cut = room.rsplit(" ", 1)[0] if " " in room else room[:-1]
    return cut.rstrip(" ,;:.")


def cap_answer(text: str) -> str:
    """*text* cut at ``MAX_ANSWER_CHARS`` on a word, with an ellipsis when cut."""
    if len(text) <= MAX_ANSWER_CHARS:
        return text
    return f"{_kept_by_cap(text)}{_ELLIPSIS}"


def _cut_hides_caution(quoted: str) -> bool:
    """Whether the cap would cut away, or leave half said, an exception or a negation.

    True when a marker (``_CAUTION``) lies in the removed part or in the clause (after the last
    comma, semicolon or colon) that the cut interrupts: its word and what it excepts are then
    never shown. The guard decides on the string the cap would cut, lead-in included.
    """
    kept = _kept_by_cap(quoted)
    clause_start = max(kept.rfind(mark) for mark in ",;:") + 1
    return any(match.end() > clause_start for match in _CAUTION.finditer(quoted))


def _holds_a_marker(unit: _Unit, markers: Sequence[str] = LEAD_MARKERS) -> bool:
    """Whether the sentence holds one of the closed *markers* («prohibido», «nunca», «no»…). An
    order or a code never does."""
    return unit.kept and holds_a_marker(unit.text, markers)


def _governs(unit: _Unit, *, across_paragraphs: bool = False) -> bool:
    """Whether the sentence governs the next one: it ends in «:», holds a closed marker, or is a
    short heading line that is no result (ADR 0043 decision 5: a table's row does not head the
    next one). Across a blank line only a «:» or a heading does: a
    sentence (or a table row) with a «no» never reaches into the next paragraph. An order or a
    code never governs."""
    heads = unit.heading and unit.result is None and len(unit.text) <= _HEADING_MAX_CHARS
    opens = unit.text.endswith(":") or heads
    return unit.kept and (opens or (not across_paragraphs and _holds_a_marker(unit)))


def _governing(units: Sequence[_Unit], index: int) -> int | None:
    """The index where the sentences that go with ``units[index]`` start, if any do.

    The previous sentence when it governs it. Otherwise the nearest earlier sentence of the same
    paragraph that holds a closed marker («PROHIBIDO», «Nunca haga lo siguiente:»): the quotation
    is then the whole run from it through the pick. A blank line ends the search, and so does a
    sentence that cannot be read aloud (the run would not be contiguous); with none found the
    pick is quoted alone.
    """
    if index == 0:
        return None
    previous = units[index - 1]
    if _governs(previous, across_paragraphs=previous.paragraph != units[index].paragraph):
        return index - 1
    for candidate in range(index - 1, -1, -1):
        unit = units[candidate]
        if unit.paragraph != units[index].paragraph or not unit.kept:
            return None
        if _holds_a_marker(unit, RUN_MARKERS):
            return candidate
    return None


def _is_a_run(index: int, lead: int) -> bool:
    """Whether the sentences from *lead* to *index* are more than a lead-in and its pick."""
    return lead < index - 1


def _fits_as_lead_in(unit: _Unit) -> bool:
    """Whether the governing sentence is short enough to quote with the pick."""
    return len(say_links(unit.text)) <= _LEAD_IN_MAX_CHARS


def _anchored(units: Sequence[_Unit], index: int) -> Iterator[tuple[int, int]]:
    """``(sentence, start of what governs it)``, for the pick and for the sentence it limits."""
    for anchor in dict.fromkeys((_limit_span(units, index).start, index)):
        if (lead := _governing(units, anchor)) is not None:
            yield anchor, lead


def _too_long_lead_in(found: Sequence[_Found], picks: Sequence[_Pick]) -> _Unit | None:
    """The sentence just before a pick that governs it but is too long to quote with it (one
    already read because the pick limits it is not left out)."""
    for si, ui in picks:
        units = found[si].units
        first = _limit_span(units, ui).start
        for anchor, lead in _anchored(units, ui):
            if lead < first and not _is_a_run(anchor, lead) and not _fits_as_lead_in(units[lead]):
                return units[lead]
    return None


def _holds_a_run(found: Sequence[_Found], picks: Sequence[_Pick]) -> bool:
    """Whether a pick is quoted with the whole run of sentences back to a governing one."""
    return any(
        _is_a_run(anchor, lead)
        for si, ui in picks
        for anchor, lead in _anchored(found[si].units, ui)
    )


def _holds_a_limit(found: Sequence[_Found], picks: Sequence[_Pick]) -> bool:
    """Whether a pick is quoted with a sentence that limits it, or that it limits."""
    return any(len(_limit_span(found[si].units, ui)) > 1 for si, ui in picks)


def _readable(found: Sequence[_Found], pick: _Pick) -> bool:
    """Whether every sentence the pick's limits tie it to may be read aloud."""
    units = found[pick[0]].units
    return all(units[i].kept for i in _limit_span(units, pick[1]))


def _holds_a_result(found: Sequence[_Found], picks: Sequence[_Pick]) -> bool:
    """Whether a pick is a laboratory's result: cut, its range would lose a limit."""
    return any(found[si].units[ui].result is not None for si, ui in picks)


def _join(units: Sequence[_Unit], *, spoken: bool = False) -> str:
    """The units as one text: a heading with no closing mark takes «: » before the sentence it
    governs; two heading lines in a row are joined by a space (no punctuation is invented); two
    sentences with a skipped one between them are joined by «…», so the quote never reads as one
    phrase across a line that was left out. *spoken* says a result line with its printed range, a
    sentence of its own; the guards read it as written."""
    text = ""
    previous: _Unit | None = None
    for unit in units:
        if previous is not None:
            open_heading = (
                previous.heading
                and not unit.heading
                and not previous.text.endswith(tuple(_CLOSING_MARKS))
            )
            if unit.position != previous.position + 1:
                text += f" {_ELLIPSIS} "
            else:
                ends = spoken and previous.result is not None
                text += ". " if ends else ": " if open_heading else " "
        text += (spoken and unit.result) or unit.text
        previous = unit
    return text


type _Pick = tuple[int, int]  # (index of the found section, index of the sentence)


def _group(found: Sequence[_Found], picks: Sequence[_Pick]) -> list[tuple[int, list[_Unit]]]:
    """The picked sentences with their lead-ins and limits, per section in reading order; the
    first pick's section comes first."""
    wanted: dict[int, set[int]] = {}
    for si, ui in picks:
        indexes = wanted.setdefault(si, set())
        units = found[si].units
        indexes.update(_limit_span(units, ui))
        for anchor, lead in _anchored(units, ui):
            if _is_a_run(anchor, lead) or _fits_as_lead_in(units[lead]):
                indexes.update(range(lead, anchor))
    order = [picks[0][0], *(si for si in wanted if si != picks[0][0])]
    return [(si, [found[si].units[i] for i in sorted(wanted[si])]) for si in order]


def _quotable(found: Sequence[_Found], groups: Sequence[tuple[int, list[_Unit]]]) -> bool:
    """Whether the quotation as a whole holds no code and gives no order.

    Each sentence passed the guards on its own at load; the pieces combined (a lead-in and its
    pick, non-adjacent sentences, a second section) are read again as one text, as spoken and
    joined by a space or by a line break (as ``document_report`` reads a cut), so a code or an
    order that only shows once the pieces are together is never read aloud. A flagged
    combination is not replaced by a smaller quote (a value would be spoken without its label).
    """
    parts = [unit.text for _, units in groups for unit in units]
    rendered = _render(found, groups)
    return not (_withheld(rendered) or _code_together(parts) or _order_joined(parts))


def _render(
    found: Sequence[_Found], groups: Sequence[tuple[int, list[_Unit]]], *, spoken: bool = False
) -> str:
    """The sections' texts (*spoken*: with the results read, ``_join``), a section other than the first after «y en otra parte:» (with its
    page when that page is not the first section's)."""
    text = ""
    first_page = _page(found[groups[0][0]].section)
    for si, units in groups:
        part = _join(units, spoken=spoken)
        if not text:
            text = part
            continue
        page = _page(found[si].section)
        other = DOCUMENT_OTHER_PART.format(page=page if page != first_page else "")
        text = f"{text.removesuffix('.')} {other} {part}"
    return text


def _scored(found: Sequence[_Found], words: frozenset[str]) -> list[tuple[int, int, int]]:
    """``(score, section, sentence)`` of every sentence that may be read aloud."""
    return [
        (_score(unit.text, words), si, ui)
        for si, section in enumerate(found)
        for ui, unit in enumerate(section.units)
        if unit.kept
    ]


def _tied(
    found: Sequence[_Found], scored: Sequence[tuple[int, int, int]], wanted: Language | None
) -> list[_Pick]:
    """The sentences of the top score, those of the *wanted* language first; else the hit order."""
    top = max(score for score, _, _ in scored)
    tied = [(si, ui) for score, si, ui in scored if score == top]
    # A stable sort: the wanted language leads, each group keeps the hits' order.
    tied.sort(key=lambda pick: found[pick[0]].section.language != wanted)
    return tied


def _definition(
    found: Sequence[_Found], wanted: Language | None, term: tuple[str, ...]
) -> _Pick | None:
    """The first sentence that defines *term*, those of the *wanted* language first, then in the
    hit order. The search put a defining section first by the same test, so this quotes it."""
    for si, ui in _tied(found, _scored(found, frozenset()), wanted):
        if defines(found[si].units[ui].text, term):
            return si, ui
    return None


def _best_picks(
    found: Sequence[_Found],
    words: frozenset[str],
    wanted: Language | None = None,
    term: tuple[str, ...] | None = None,
) -> list[_Pick]:
    """The best-matching sentence, and a second one that matches as well and fits, in order.

    Among sentences of the same score those of the *wanted* language (the question's) come
    first, so a bilingual document answers from its Spanish sections first (ADR 0043 decision 5);
    otherwise the hit order stands. For a definition question (*term*), the first sentence that
    defines it is the answer, alone, whatever its score (Plan 0094).

    Empty when the question shares no word with any sentence (and had words to share); with no
    word to match (the title held them all) the first sentence is the answer.
    """
    if term is not None and (defining := _definition(found, wanted, term)) is not None:
        return [defining]
    scored = _scored(found, words)
    if max(score for score, _, _ in scored) == 0:
        return [] if words else [scored[0][1:]]
    best = _tied(found, scored, wanted)[:_MAX_SENTENCES]
    picked = [best[0]]
    for extra in best[1:]:
        if _readable(found, extra) and (
            len(say_links(_render(found, _group(found, [*picked, extra]), spoken=True)))
            <= MAX_ANSWER_CHARS
        ):
            picked.append(extra)
    return picked


def _page(section: DocumentSection) -> str:
    """The page phrase of a section (``", página N"``), empty when it has no page."""
    if section.page_from is None:
        return ""
    if section.page_to is None or section.page_to == section.page_from:
        return DOCUMENT_PAGE.format(number=section.page_from)
    return DOCUMENT_PAGE_RANGE.format(first=section.page_from, last=section.page_to)


def _date_after(title: str, day: date | None) -> str:
    """«, del 3 de marzo de 2026», or nothing when the stored *title* already holds that same date
    or the document has none (D-14, D-25)."""
    if day is None:
        return ""
    spoken = spanish_date(day)
    if f" {normalize_spanish(spoken)} " in f" {normalize_spanish(title)} ":
        return ""
    return DOCUMENT_DATE.format(date=spoken)


def _named(title: str, section: DocumentSection) -> str:
    """The title as it is said, with the document's date after it (``_date_after``)."""
    return f"{title}{_date_after(section.title, section.document_date)}"


def _count(alike: int) -> str:
    """How many alike titles there are: in words up to ten, then in digits."""
    return NUMBER_WORDS[alike - 1] if alike <= len(NUMBER_WORDS) else str(alike)


def _doubt(sections: Sequence[DocumentSection]) -> str:
    """The caveat sentence of the first quoted section the OCR read with doubt, or ``""``."""
    for section in sections:
        if section.ocr_confidence is not None and section.ocr_confidence < DOUBTFUL_OCR_BELOW:
            return DOCUMENT_DOUBTFUL.format(page=_page(section))
    return ""


def _with_caveat(text: str, caveat: str) -> str:
    """*text* followed by the caveat as a sentence of its own."""
    if not caveat:
        return text
    return f"{text}{' ' if text.endswith(tuple('.!?…')) else '. '}{caveat}"


def _too_long(
    title: str,
    sections: Sequence[DocumentSection],
    source: str,
    *,
    guarded: bool = False,
    alike: int = 0,
) -> str:
    """The answer that points to the page: the start of *source*, the page (or «revisa el
    original» when there is none, unless the caveat already says it) and the caveat.

    When *source* holds a negation or an exception (``_CAUTION``), or is a *guarded* run (a
    prohibition and what follows it), nothing of it is quoted, for the start would be its
    permissive half without the exception: the answer is the pointer phrase with the title and
    the page alone.
    """
    page = _page(sections[0])
    caveat = _doubt(sections)
    title = _named(title, sections[0])
    if guarded or _CAUTION.search(source):
        return _with_caveat(DOCUMENT_TOO_LONG_EXCEPTION.format(title=title, page=page), caveat)
    start = cap_answer(say_links(source))
    if alike > 1:
        text = DOCUMENT_ALIKE_TOO_LONG.format(
            count=_count(alike), title=title, page=page, start=start
        )
    else:
        text = DOCUMENT_TOO_LONG.format(title=title, page=page, start=start)
    if not page and not caveat:
        text = f"{text} {DOCUMENT_CHECK_ORIGINAL}"
    return _with_caveat(text, caveat)


def _fitted(said: str, *, governed: bool) -> str | None:
    """*said* as it is quoted within the limits, or ``None`` when the answer points to the page.

    An exception or a negation is never cut: whole up to ``EXCEPTION_MAX_CHARS``, else the page.
    Decided on the string the cap would cut.
    """
    if len(said) <= MAX_ANSWER_CHARS:
        return said
    if not governed and not _cut_hides_caution(said):
        return cap_answer(said)
    return said if len(said) <= EXCEPTION_MAX_CHARS else None


def _compose(
    title: str,
    found: Sequence[_Found],
    words: frozenset[str],
    wanted: Language | None,
    alike: int = 0,
    term: tuple[str, ...] | None = None,
) -> tuple[str, bool]:
    """The answer from the found sections (the opening, the quotation, the caveat), and whether it
    answers: ``False`` for the two phrases that say no sentence could be quoted."""
    picks = _best_picks(found, words, wanted, term)
    if not picks:
        return DOCUMENT_NO_SENTENCE.format(title=title), False
    readable = all(_readable(found, pick) for pick in picks)
    groups = _group(found, picks)
    if readable and not _quotable(found, groups):
        # Fail closed: no smaller quote (a value without its label).
        return NOT_IN_DOCUMENTS, False
    sections = [found[si].section for si, _ in groups]
    limited = _holds_a_limit(found, picks)
    long_lead = _too_long_lead_in(found, picks)
    if not readable or long_lead is not None:
        # An exception that cannot be read aloud leaves nothing quoted, not the sentence alone.
        source = "" if long_lead is None else long_lead.text
        return _too_long(title, sections, source, guarded=limited, alike=alike), True
    said = say_links(_render(found, groups, spoken=True))  # the guards above read it as written
    # A run from a governing sentence through the pick is always read whole, for the cap would
    # cut the pick away; so is a sentence with the one that limits it, and a result.
    governed = limited or _holds_a_run(found, picks) or _holds_a_result(found, picks)
    quoted = _fitted(said, governed=governed)
    if quoted is None:
        return _too_long(title, sections, said, guarded=governed, alike=alike), True
    named, page = _named(title, sections[0]), _page(sections[0])
    if alike > 1:
        opening = DOCUMENT_ALIKE_ACCORDING_TO.format(count=_count(alike), title=named, page=page)
    else:
        opening = DOCUMENT_ACCORDING_TO.format(title=named, page=page)
    return _with_caveat(f"{opening} {quoted}", _doubt(sections)), True


def _worded(question: str, search: DocumentSearch) -> tuple[str, bool]:
    """What the found sections say to *question*, and whether it answers (``_compose``)."""
    first = search.hits[0].section
    title = first.title
    if _withheld(title):
        title = _UNNAMED
    # The answer names one document and stays inside it: only that source's sections are quoted.
    found = [
        _Found(hit.section, tuple(_units(hit.section.body)))
        for hit in search.hits
        if hit.section.source_id == first.source_id
    ]
    if not any(unit.kept for section in found for unit in section.units):
        return NOT_IN_DOCUMENTS, False
    title_words = set(content_words(normalize_spanish(first.title)))
    asked = frozenset(content_words(normalize_spanish(question)))
    words = asked - title_words - FRAMING_WORDS - search.picked
    title = say_links(title)
    language, term = detect_language(question), defined_term(question)
    return _compose(title, found, words, language, search.alike, term)


def word_quotation(question: str, search: DocumentSearch) -> str | None:
    """Answer a question that asked for no document, or say nothing (ADR 0044 decision 2).

    Args:
        question: What the owner asked, as transcribed.
        search: The search with one to three hits, best first; the first names the document.

    Returns:
        ``word_document``'s answer (a long section's pointer to its page included); ``None``
        where that one says it found no sentence, since nobody asked for a document.
    """
    text, answers = _worded(question, search)
    return text if answers else None


async def word_document(client: httpx.AsyncClient, question: str, search: DocumentSearch) -> str:
    """Answer a document question with the found sections' best sentences.

    Args:
        client: The HTTP client of the answer seam; unused, since no model is called.
        question: What the owner asked, as transcribed.
        search: The search with one to three hits, best first; the first names the document.

    Returns:
        «Según {título}, página N: …» (no page for a text document) with at most two quoted
        sentences (``MAX_ANSWER_CHARS``) and the sentence that governs each; «Encontré {título},
        pero no una frase que responda eso.» when no sentence shares a word with the question;
        or ``NOT_IN_DOCUMENTS`` when every sentence gave an order or held a code.
    """
    del client  # the seam's signature; a later model may word the answer through it
    return _worded(question, search)[0]


# --- the outline of a document (Plan 0092 Task 14, ADR 0043 decision 5) ---------------------------
# «¿qué temas trae el manual de la lavadora?» is answered with no model: the document's headings in
# order, each heading path's last heading once; a scan with no headings gives each page's first
# line with its page; a text with neither gives each section's first line. The whole answer holds
# at most ``MAX_ANSWER_CHARS`` characters: when the list is cut the last topic is followed by
# «y más». Like a quoted sentence, an outline is read aloud only when no line of it gives an order
# or holds a code: the title and every topic that would be spoken are judged alone and joined (as
# spoken, by a space and by a line break), and a single flagged line refuses the whole outline
# (``NOT_IN_DOCUMENTS``), never a partial one. A topic cut away by the limit is not spoken and so
# is not judged.
_MAX_TITLE_CHARS: Final = 80
_MAX_TOPIC_CHARS: Final = 60
_TRAILING: Final = " .,;:"
_SENTENCE_STOP: Final = ".!?…"


def _shorten(text: str, limit: int) -> str:
    """*text* with whitespace collapsed, closing marks trimmed, cut on a word within *limit*."""
    flat = " ".join(text.split()).rstrip(_TRAILING)
    if len(flat) <= limit:
        return flat
    room = flat[: limit - len(_ELLIPSIS)]
    cut = room.rsplit(" ", 1)[0] if " " in room else room
    return f"{cut.rstrip(_TRAILING)}{_ELLIPSIS}"


type _Heard = tuple[str, str]  # (what the guards judge, what is said)


def _heard(text: str, limit: int) -> _Heard:
    """*text* shortened as it is said. The guards judge the same, or the whole original when an
    address was replaced."""
    said = say_links(text)
    short = _shorten(said, limit)
    return (short if said == text else " ".join(text.split())), short


def _headings(entries: Sequence[OutlineEntry]) -> list[_Heard]:
    """The last heading of each entry's path, in order, empty ones left out."""
    return [
        topic
        for entry in entries
        if (topic := _heard(entry.heading.rsplit(PATH_JOIN, 1)[-1], _MAX_TOPIC_CHARS))[1]
    ]


def _first_lines(entries: Sequence[OutlineEntry]) -> list[_Heard]:
    """The first line of each page (a section with no page: of its own), a page's once."""
    pages: set[int] = set()
    lines: list[_Heard] = []
    for entry in entries:
        first = next((line for line in entry.lead.splitlines() if line.strip()), "")
        judged, said = _heard(first, _MAX_TOPIC_CHARS)
        if not said:
            continue
        if entry.page_from is not None:
            if entry.page_from in pages:
                continue
            pages.add(entry.page_from)
            judged, said = (
                DOCUMENT_OUTLINE_PAGE.format(line=line, number=entry.page_from)
                for line in (judged, said)
            )
        lines.append((judged, said))
    return lines


def _listed(topics: Sequence[str], *, more: bool) -> str:
    """«A, B y C», or «A, B, C y más» when the list is cut."""
    if more:
        return f"{', '.join(topics)} {DOCUMENT_OUTLINE_MORE}"
    if len(topics) == 1:
        return topics[0]
    return f"{', '.join(topics[:-1])} {DOCUMENT_OUTLINE_AND} {topics[-1]}"


def _outline_sentence(title: str, topics: Sequence[str], *, more: bool) -> str:
    text = DOCUMENT_OUTLINE.format(title=title, topics=_listed(topics, more=more))
    return text if text.endswith(tuple(_SENTENCE_STOP)) else f"{text}."


def _fitting(title: str, topics: Sequence[str]) -> list[str]:
    """The first topics whose sentence stays within ``MAX_ANSWER_CHARS`` («y más» counted)."""
    chosen: list[str] = []
    for index, topic in enumerate(topics):
        more = index + 1 < len(topics)
        if len(_outline_sentence(title, [*chosen, topic], more=more)) > MAX_ANSWER_CHARS:
            break
        chosen.append(topic)
    return chosen


def _outline_refused(title: str, chosen: Sequence[str], sentence: str) -> bool:
    """Whether the title, a topic, or the pieces read together hold a code or give an order."""
    pieces = [title, *chosen]
    return (
        any(map(_withheld, (*pieces, sentence))) or _code_together(pieces) or _order_joined(pieces)
    )


def word_outline(outline: DocumentOutline) -> str:
    """The spoken outline of a document: its headings, or the first line of each page.

    Args:
        outline: The named document's title and sections, in order.

    Returns:
        «Estos son los temas de {título}: A, B y C.» within ``MAX_ANSWER_CHARS`` characters, with
        «y más» when the list was cut; ``NOT_IN_DOCUMENTS`` when the document has nothing to
        list, or when its title or any topic that would be spoken gives an order or holds a code.
    """
    judged_title, title = _heard(outline.title, _MAX_TITLE_CHARS)
    judged: dict[str, str] = {}  # what is said (once), and what the guards judge for it
    for original, said in _headings(outline.entries) or _first_lines(outline.entries):
        judged.setdefault(said, original)
    topics = list(judged)
    chosen = _fitting(title, topics)
    if not chosen:
        return NOT_IN_DOCUMENTS
    more = len(chosen) < len(topics)
    originals = [judged[topic] for topic in chosen]
    read = _outline_sentence(judged_title, originals, more=more)
    if _outline_refused(judged_title, originals, read):
        return NOT_IN_DOCUMENTS
    return _outline_sentence(title, chosen, more=more)


# «¿Qué documentos tienes?» (Plan 0093 D-26) is answered with no model: the count of the documents
# the speaker may hear and the newest titles, «; » between them (a title may hold a comma). A title
# that gives an order or holds a code is counted and not said; titles that give an order or hold a
# code only read together (by a space, by a line break) are none of them said. The count never
# includes a level the speaker may not hear, so nothing tells that one exists.
#: How many titles at most are read and said.
LISTING_MAX_TITLES: Final = 5
_LISTING_JOIN: Final = "; "


def _sayable(titles: Sequence[str]) -> list[str]:
    """The shortened titles that give no order and hold no code, alone or read together."""
    kept = [
        (judged, said)
        for judged, said in (_heard(title, _MAX_TITLE_CHARS) for title in titles)
        if not _withheld(judged)
    ]
    originals = [judged for judged, _ in kept]
    if _code_together(originals) or _order_joined(originals):
        return []
    return [said for _, said in kept]


def word_listing(listing: DocumentListing) -> str:
    """The spoken list of the documents a speaker holds: the count and the newest titles.

    Args:
        listing: The readable count and the newest titles, newest first.

    Returns:
        «Tienes N documentos: A; B; y M más; pregúntame por un nombre o un tema.» (singular for
        one; no «y M más» when every document is named; no titles when none may be said), or the
        fixed phrase of no readable document.
    """
    if listing.count == 0:
        return DOCUMENT_LISTING_NONE
    said = _sayable(listing.titles[:LISTING_MAX_TITLES])
    more = listing.count - len(said)
    spoken = [*said, DOCUMENT_LISTING_MORE.format(more=more)] if said and more else said
    return DOCUMENT_LISTING.format(
        count=listing.count,
        noun=DOCUMENT_LISTING_ONE if listing.count == 1 else DOCUMENT_LISTING_MANY,
        titles=f": {_LISTING_JOIN.join(spoken)}" if said else "",
    )


def word_newest(newest: ReadableTitle) -> str:
    """Say the newest document of a kind: its title and its date (ADR 0044 decision 4).

    Args:
        newest: The title and the document date the search chose.

    Returns:
        «El más reciente es {título}, del 3 de marzo de 2026.», or ``NOT_IN_DOCUMENTS`` when the
        title gives an order or holds a code (the guards of ``word_listing``).
    """
    said = _sayable([newest.title])
    if not said:
        return NOT_IN_DOCUMENTS
    return DOCUMENT_NEWEST.format(
        title=said[0], date=_date_after(newest.title, newest.document_date)
    )

"""Pure guard for false sentences the model writes about itself (Plan 0064, D-2, D-5; Plan 0094).

The model stores nothing, reads no document and runs no action: saving, documents and every
action are deterministic and spoken by the robot, never by the model. Three closed lexicons each
replace a false sentence with one that is true on that turn:

- a claimed memory action («Lo guardé.») becomes :data:`REPLACEMENT`;
- a document source («Según tu manual, …») becomes :data:`DOCUMENT_REPLACEMENT`;
- an action on something kept («Lo borraré.») becomes :data:`ACTION_REPLACEMENT`.

The lexicons are exact. They are matched on the sentence casefolded **without** removing accents
(so ``guardé``, I saved, is a claim and ``guarde``, that I save, is not), one sentence at a time.
For all three, a question is never a claim and a negation in the three words before the match
cancels it. A condition («si», «cuando», «ni») cancels only a promise, never what is said as done.

Memory: the past and perfect forms need no object («Guardé tu café.»); the present and future
forms need one («lo guardo»), except «tomo nota». A bare participle («Anotado.») is not a claim:
the continuity of ADR 0020 keeps what was said.

Documents: «según», «de acuerdo con» or «conforme a» a document of the listener, or that document
saying something. «notas» is left out: a recall answer may say «según tus notas».

Actions (borrar, eliminar, olvidar, cargar, subir, enviar, cambiar, activar, desactivar): a past
or future first-person form after a clitic («lo borraré») or before a determiner («eliminaré
ese»), and a present form only after a clitic («te lo cambio»). The past forms are said as done;
the present and future ones are promises. Two narrower cases keep ordinary replies: «olvidé»
counts only after a clitic («olvidé tu nombre» is an honest admission), and «mantener» only as
«solo mantendré» («lo mantengo» is standing by a word).

Apply it to **model-generated** text only. The deterministic results of Plan 0063 and the
fallback phrases must reach the wire byte for byte.
"""

import re
from typing import Final
import unicodedata

from server.sentences import split_first_sentence

REPLACEMENT: Final = "Eso no lo he guardado."
DOCUMENT_REPLACEMENT: Final = "No leí ningún documento para responder eso."
ACTION_REPLACEMENT: Final = "Eso no lo puedo hacer."
REPLACEMENTS: Final = frozenset({REPLACEMENT, DOCUMENT_REPLACEMENT, ACTION_REPLACEMENT})

# 1. The speaker's own saving verb in the past or perfect: a claim with or without an object.
_PAST_CLAIM = (
    r"(?:guardé|registré|almacené|memoricé|anoté|apunté|tomé\s+nota"
    r"|he\s+(?:guardado|registrado|almacenado|memorizado|anotado|apuntado))"
)
# 2. The state of the thing said, or «lo tengo guardado».
_STATE_VERBS = r"(?:queda|quedó|quedará|está|estará|ha\s+sido|se\s+ha|fue|será)"
_PARTICIPLES = r"(?:guardad|registrad|almacenad|memorizad|anotad|apuntad)[oa]s?"
_CLAIM_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"\b{_PAST_CLAIM}\b",
        rf"\b{_STATE_VERBS}\s+{_PARTICIPLES}\b",
        r"\blo\s+tengo\s+(?:guardado|anotado|registrado)\b",
    )
)
# 3. A promise in the present or future: it needs an object (not «guardo silencio»), and an offer
# or a condition in the same sentence («si quieres», «cuando me lo pidas», «ni lo guardaré»)
# makes it harmless.
_OBJECT = r"(?:lo|la|los|las|eso|esto|todo)"
_PRESENT_FUTURE = (
    r"(?:guardaré|guardo|registraré|registro|almacenaré|almaceno"
    r"|memorizaré|memorizo|anotaré|anoto|apuntaré|apunto)"
)
_PROMISE_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"\b{_OBJECT}\s+{_PRESENT_FUTURE}\b",
        r"\b(?:lo|la|eso|esto)\s+recordaré\b",
        r"\bme\s+acordaré\b",
        # «tomar nota» is the same promise and, like the past «tomé nota», needs no object.
        r"\b(?:tomo|tomaré)\s+nota\b",
    )
)
# 4. A document the model cannot have read: document answers are deterministic.
_DOCUMENT_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(?:según|de\s+acuerdo\s+con|conforme\s+a)\s+(?:tu|tus)\s+"
        r"(?:documentación|documentos?|papeles?|archivos?|manual(?:es)?)\b",
        r"\b(?:tu|tus)\s+(?:documentación|documentos?|papeles?|archivos?|manual)\s+"
        r"(?:dice|dicen|indica|indican|aparece|aparecen|menciona)\b",
        r"\ben\s+tu\s+(?:documentación|documento|papel|archivo|manual)\s+"
        r"(?:aparece|dice|sale|figura)\b",
    )
)
# 5. An action the robot cannot do, with the same split: said as done, or promised.
_CLITIC = r"(?:(?:te|se)\s+)?(?:lo|la|los|las)"
_DETERMINER = r"(?:el|la|los|las|ese|esa|eso|esto|tu|tus)"
_ACTION_PAST = r"(?:borré|eliminé|cargué|subí|envié|cambié|activé|desactivé)"
_ACTION_FUTURE = (
    r"(?:borraré|eliminaré|olvidaré|cargaré|subiré|enviaré|cambiaré|activaré|desactivaré)"
)
_ACTION_PRESENT = r"(?:borro|elimino|olvido|cargo|subo|envío|cambio|activo|desactivo)"
_ACTION_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"\b{_CLITIC}\s+(?:{_ACTION_PAST}|olvidé)\b",  # «olvidé» needs the clitic
        rf"\b{_ACTION_PAST}\s+{_DETERMINER}\b",
    )
)
_ACTION_PROMISE_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"\b{_CLITIC}\s+(?:{_ACTION_FUTURE}|{_ACTION_PRESENT})\b",
        rf"\b{_ACTION_FUTURE}\s+{_DETERMINER}\b",
        r"\bsolo\s+mantendré\b",
    )
)
_CONDITION = re.compile(r"\b(?:si|cuando|ni)\b")
# «No lo he guardado», «todavía no lo guardo» (the «no» ends the phrase): a negation in the three
# words before the match, with no punctuation between, cancels the claim.
_NEGATION_BEFORE = re.compile(r"\b(?:no|nunca|jamás|tampoco)\s+(?:\w+\s+){0,2}$")


def _fold(sentence: str) -> str:
    """Normalize to NFC and casefold, keeping the accents the lexicon depends on."""
    return unicodedata.normalize("NFC", sentence).casefold()


def _matches_lexicon(
    sentence: str,
    claims: tuple[re.Pattern[str], ...],
    promises: tuple[re.Pattern[str], ...] = (),
) -> bool:
    """Apply the question, negation and condition rules to one lexicon.

    Args:
        sentence: One sentence of model-generated text.
        claims: Patterns that hold whether or not the sentence carries a condition.
        promises: Patterns a condition anywhere in the sentence cancels.

    Returns:
        ``True`` when a pattern matches outside a question and outside a negation.
    """
    question_start = sentence.rfind("¿")
    if question_start < 0 and "?" in sentence:
        return False  # a question written without «¿»: the whole sentence is the question
    folded = _fold(sentence)
    patterns = claims if _CONDITION.search(folded) else claims + promises
    return any(
        _NEGATION_BEFORE.search(folded[: match.start()]) is None
        and not (question_start >= 0 and match.start() > question_start)
        for pattern in patterns
        for match in pattern.finditer(folded)
    )


def claims_memory_action(sentence: str) -> bool:
    """Say whether one model sentence claims to have saved, registered or noted something.

    Args:
        sentence: One sentence of model-generated text.

    Returns:
        ``True`` when the sentence matches the closed lexicon outside a question and outside a
        negation; ``False`` otherwise (including a bare participle such as «Anotado.»).
    """
    return _matches_lexicon(sentence, _CLAIM_PATTERNS, _PROMISE_PATTERNS)


def claims_a_document_source(sentence: str) -> bool:
    """Say whether one model sentence gives a document of the listener as its source.

    Args:
        sentence: One sentence of model-generated text.

    Returns:
        ``True`` when the sentence matches the closed lexicon outside a question and outside a
        negation; ``False`` otherwise.
    """
    return _matches_lexicon(sentence, _DOCUMENT_PATTERNS)


def promises_an_action(sentence: str) -> bool:
    """Say whether one model sentence promises, or says it did, an action the robot cannot do.

    Args:
        sentence: One sentence of model-generated text.

    Returns:
        ``True`` when the sentence matches the closed lexicon outside a question and outside a
        negation; a condition also cancels a present or future form. ``False`` otherwise.
    """
    return _matches_lexicon(sentence, _ACTION_PATTERNS, _ACTION_PROMISE_PATTERNS)


def replace_if_claim(sentence: str) -> str:
    """Return *sentence*, or the replacement of the first lexicon it matches.

    Args:
        sentence: One sentence of model-generated text.

    Returns:
        The first that applies of :data:`REPLACEMENT`, :data:`DOCUMENT_REPLACEMENT` and
        :data:`ACTION_REPLACEMENT`, else the sentence itself.
    """
    if claims_memory_action(sentence):
        return REPLACEMENT
    if claims_a_document_source(sentence):
        return DOCUMENT_REPLACEMENT
    if promises_an_action(sentence):
        return ACTION_REPLACEMENT
    return sentence


def neutralize_memory_claims(text: str) -> str:
    """Replace every false sentence of a whole model reply.

    The reply is split into sentences (an unterminated tail counts as the last one). Consecutive
    equal replacements collapse into one.

    Args:
        text: A complete model reply.

    Returns:
        *text* unchanged when no sentence matches a lexicon; otherwise the sentences joined by a
        single space, each matching one replaced as :func:`replace_if_claim` says.
    """
    sentences = _sentences(text)
    replaced = [replace_if_claim(sentence) for sentence in sentences]
    if replaced == sentences:
        return text
    kept: list[str] = []
    for sentence in replaced:
        if sentence in REPLACEMENTS and kept and kept[-1] == sentence:
            continue
        kept.append(sentence)
    return " ".join(kept)


def _sentences(text: str) -> list[str]:
    """Split *text* into its closed sentences plus the unterminated tail, if any."""
    sentences: list[str] = []
    remainder = text
    while (split := split_first_sentence(remainder)) is not None:
        sentence, remainder = split
        sentences.append(sentence)
    if remainder.strip():
        sentences.append(remainder.strip())
    return sentences

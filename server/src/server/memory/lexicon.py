"""Spanish lexicon constants for memory retrieval.

Stopwords keep greetings from firing entity lookups; relation triggers map
possessive questions ("mis hijos", "mi mascota") to the canonical predicate
that answers them via reverse fact lookup (see memory/relations.py).

It also holds the closed Spanish grammar of memory candidates (ADR 0021): preference triggers,
lead-in, negation and clause words, articles, allowed infinitives, topics and the denied
person and sensitive vocabulary.
"""

from __future__ import annotations

import re
import unicodedata

from server import text_keys

# Common Spanish conversation words (4+ chars) that are never entity names.
# Without this filter every greeting fires LIKE queries against `entities`.
STOPWORDS_ES = frozenset(
    {
        "ahora",
        "algo",
        "alguien",
        "aquí",
        "bien",
        "bueno",
        "buenas",
        "buenos",
        "cada",
        "casa",
        "como",
        "cómo",
        "cual",
        "cuál",
        "cuales",
        "cuáles",
        "cuando",
        "cuándo",
        "cuanto",
        "cuánto",
        "decime",
        "desde",
        "días",
        "dias",
        "dime",
        "donde",
        "dónde",
        "entonces",
        "eres",
        "esta",
        "está",
        "estas",
        "estás",
        "este",
        "esto",
        "favor",
        "gracias",
        "hace",
        "hacer",
        "hasta",
        "hola",
        "llama",
        "llaman",
        "llamas",
        "llamo",
        "mucho",
        "nada",
        "noches",
        "para",
        "pero",
        "podes",
        "podés",
        "porque",
        "puedes",
        "quien",
        "quién",
        "quiero",
        "robot",
        "sabes",
        "sabés",
        "siempre",
        "sobre",
        "también",
        "tambien",
        "tarde",
        "tardes",
        "tenes",
        "tenés",
        "tengo",
        "tiene",
        "tienes",
        "todavía",
        "todo",
        "todos",
    }
)

# Relation words → canonical predicate answered by reverse fact lookup.
# "¿cómo se llaman mis hijos?" names no child, so forward name-lookup fails;
# the answer lives in facts with predicate hijo_de.
RELATION_TRIGGERS: dict[str, str] = {
    "hijo": "hijo_de",
    "hijos": "hijo_de",
    "hija": "hijo_de",
    "hijas": "hijo_de",
    "mascota": "mascota_de",
    "mascotas": "mascota_de",
    "perro": "mascota_de",
    "perra": "mascota_de",
    "perros": "mascota_de",
    "gato": "mascota_de",
    "gata": "mascota_de",
    "gatos": "mascota_de",
    "esposa": "pareja_de",
    "esposo": "pareja_de",
    "pareja": "pareja_de",
    "cumpleaños": "fecha_nacimiento",
    "nació": "fecha_nacimiento",
    "nacio": "fecha_nacimiento",
    "nací": "fecha_nacimiento",
    "naci": "fecha_nacimiento",
    # "¿cuántos años tengo?" / "¿qué edad tengo?" name no entity either —
    # self-referential age questions resolve via the owner's fecha_nacimiento
    # (found 2026-07-27 during M1: this phrasing returned zero context).
    "años": "fecha_nacimiento",
    "edad": "fecha_nacimiento",
}

_WORD_RE = re.compile(r"[a-záéíóúüñ]+")


def predicates_in(text: str) -> set[str]:
    """Return the canonical predicates triggered by relation words in *text*.

    Matches whole words only ("regata" does not trigger "gata").

    Args:
        text: Raw user input text.

    Returns:
        Set of canonical predicate names (possibly empty).
    """
    words = set(_WORD_RE.findall(text.casefold()))
    return {pred for word, pred in RELATION_TRIGGERS.items() if word in words}


# --- Memory candidates (ADR 0021, CM-3a) -----------------------------------------------
# Every word below is already folded the way `normalize_spanish` folds text: lower case, no
# accents, punctuation gone. The grammar is a closed, positive list — on doubt a phrase is
# dropped, so each table can only grow by a reviewed change.

#: The first-person phrases that may declare a taste, mapped to the canonical predicate.
#: `mi favorit[oa] es` may carry up to two words between `mi` and `favorito` ("mi color
#: favorito es", "mi comida favorita es"); that case is handled by `PREFERENCE_FAVOURITE`.
PREFERENCE_TRIGGERS: dict[str, str] = {
    "no me gusta": "dislikes",
    "no me gustan": "dislikes",
    "no soporto": "dislikes",
    "me gusta": "likes",
    "me gustan": "likes",
    "me encanta": "likes",
    "me encantan": "likes",
    "amo": "likes",
    "adoro": "likes",
    "odio": "dislikes",
    "detesto": "dislikes",
    "prefiero": "prefers",
}
PREFERENCE_FAVOURITE = re.compile(r"mi (?:[a-z]+ ){0,2}favorit[oa] es")
#: How the diary says each of the owner's taste triggers («La persona contó que le gusta …»).
DIARY_PREFERENCE_FORMS: dict[str, str] = {
    "no me gusta": "no le gusta",
    "no me gustan": "no le gustan",
    "no soporto": "no soporta",
    "me gusta": "le gusta",
    "me gustan": "le gustan",
    "me encanta": "le encanta",
    "me encantan": "le encantan",
    "amo": "ama",
    "adoro": "adora",
    "odio": "odia",
    "detesto": "detesta",
    "prefiero": "prefiere",
}

#: The spoken offer and its results (ADR 0021 decision 9). Neutral Spanish with tuteo (Pipec
#: lives in Santiago de Chile). ``{value}`` is the stored phrase, which already passed the gate
#: and the classifier. The offer dictates the short answer, a closed verb («sí, autorizo.»), so a
#: spoken «sí» alone can never promote anything; the statement before it names the value. It
#: promises no recall (that is CM-5). ``{verb}`` is used
#: only by the ``likes`` and ``dislikes`` statements (the plural form agrees with the value).
OFFER_STATEMENTS: dict[str, str] = {
    "likes": "Antes me dijiste que te {verb} {value}.",
    "dislikes": "Antes me dijiste que no te {verb} {value}.",
    "prefers": "Antes me dijiste que prefieres {value}.",
}
OFFER_QUESTION = "¿Quieres que lo guarde? Dime: sí, autorizo."
#: An object that starts with one of these takes the plural verb ("te gustan las empanadas").
PLURAL_ARTICLES = frozenset({"los", "las", "unos", "unas"})
OFFER_VERB_SINGULAR = "gusta"
OFFER_VERB_PLURAL = "gustan"
#: Fixed result phrases: they never carry the value, so what is said back leaks nothing.
ANSWER_SAVED_PHRASE = "Listo, lo guardé."
ANSWER_REJECTED_PHRASE = "Está bien, no lo guardo."
ANSWER_CONTRADICTION_PHRASE = "No lo guardé: ya tengo guardado algo distinto."
#: Said only to the verified owner whose open offer was found and then could not be settled,
#: so the model never improvises a "listo" for something that was not saved.
ANSWER_FAILED_PHRASE = "No pude guardarlo ahora. Dímelo de nuevo en un rato."
#: Changing a memory by voice (Plan 0086 D-5, ADR 0032 decisions 3 and 4): the robot reads the
#: change back, then the owner's face and a closed verb confirm it. ``{taste}`` is one of
#: ``CHANGE_TASTES`` (the verb agrees as in the offer); ``{target}`` is the name as said.
CHANGE_TASTES: dict[str, str] = {
    "likes": "te {verb} {value}",
    "dislikes": "no te {verb} {value}",
    "prefers": "prefieres {value}",
}
#: A recall that quotes a taste since changed (Plan 0097); ``{plural}`` is the «n» of a plural.
CHANGE_ENDED: dict[str, str] = {
    "likes": "ya no te {verb} {value}",
    "dislikes": "ya no te desagrada{plural} {value}",
    "prefers": "ya no prefieres {value}",
}
CHANGE_ENDED_NOTE = "Pero eso ya cambió: {changes}."
CHANGE_CORRECT_QUESTION = "Tenía guardado que {old}. ¿Lo cambio? Dime: sí, autorizo."
CHANGE_REPLACE_QUESTION = (
    "Tenía guardado que {old}. Ahora guardo que {new}. ¿Lo cambio? Dime: sí, autorizo."
)
CHANGE_ARCHIVE_ONE_QUESTION = (
    "Encontré un recuerdo de {target}. Lo dejo de lado y no te lo menciono más. "
    "¿Lo hago? Dime: sí, autorizo."
)
CHANGE_ARCHIVE_QUESTION = (
    "Encontré {count} recuerdos de {target}. Los dejo de lado y no te los menciono más. "
    "¿Lo hago? Dime: sí, autorizo."
)
CHANGE_NOTHING_TO_CORRECT = "No tenía guardado que {old}."
CHANGE_NOTHING_TO_ARCHIVE = "No tengo nada guardado de {target}."
CHANGE_ADMIN_ONLY = "Eso se cambia en iroko-admin, con tu PIN."
CHANGE_CORRECTED = "Listo, lo cambié."
CHANGE_ARCHIVED = "Listo, lo dejé de lado."
CHANGE_DECLINED = "Está bien, no cambio nada."
CHANGE_FAILED = "No pude hacerlo ahora. Dímelo de nuevo en un rato."
#: Said to a face-identified person whose open offer an answer named while their voice was not
#: verified (Plan 0068, D-1): it asks for a longer answer instead of letting the model guess. It
#: dictates, after the last colon, words the answer grammar accepts («que lo guardes»); a unit
#: test pins the round trip. It never carries the value.
ANSWER_RETRY_PHRASE = (
    "No reconocí bien tu voz. Dímelo un poco más largo: sí, autorizo que lo guardes."
)
#: The same retry for a refusal: it dictates the refusal, never an acceptance.
ANSWER_RETRY_REJECT_PHRASE = (
    "No reconocí bien tu voz. Dímelo un poco más largo: no autorizo que lo guardes."
)

#: Closed set of topics a taste may belong to; the extractor must place the object in one.
CANDIDATE_TOPICS = frozenset(
    {"food", "drink", "music", "colour", "pastime", "sport", "animal", "weather", "media"}
)

#: Words that may precede the trigger in the same clause ("la verdad, a mí me gusta ...").
#: «oye» is an interjection, never an attribution.
LEAD_IN_WORDS = frozenset(
    {
        "a", "mi", "yo", "la", "verdad", "siempre", "muy", "mucho", "muchisimo", "tambien",
        "y", "pero", "ademas", "en", "realidad", "honestamente", "sinceramente", "bueno",
        "che", "mira", "pues", "este", "eh", "igual", "entonces", "ahora", "claro",
        "personalmente", "oye",
    }
)  # fmt: skip

#: Closed filler phrases that may sit right before the trigger:
#: «la verdad es que me gusta…», «es que me encanta…». They are whole phrases, not free words,
#: so "siempre que me gusta…" (a habit or a condition) and "dice que me gusta…" still refuse.
LEAD_IN_PHRASES = ("la verdad es que", "es que")

#: Words that may open a sentence before a taste without attributing it to somebody else
#: ("hola Iroko, me gusta el mate"). A clause of other words before a soft break makes the next
#: taste somebody else's ("mi hija dice: me gusta el helado"). «es» is here only so the filler
#: «es que» / «la verdad es que» does not count as such a clause when it precedes a soft break.
GREETING_WORDS = text_keys.GREETING_WORDS

#: A word that negates what follows or precedes: the only negated forms accepted are the
#: triggers `no me gusta(n)` and `no soporto` themselves.
NEGATORS = frozenset({"no", "ya", "nunca", "jamas", "tampoco", "ni"})

#: A word that opens a clause instead of naming a thing ("me gusta que ...", "prefiero que ...").
CLAUSE_OPENERS = frozenset({"que", "cuando", "si", "como", "donde", "porque", "aunque", "para"})

#: Articles a spoken object may begin with; the comparison key drops them (``text_keys``).
ARTICLES = text_keys.ARTICLES

#: A bare infinitive object ("me gusta cantar") is accepted only from this list; "vivir",
#: "hablar" or "mudarme" describe a life, not a taste.
ALLOWED_INFINITIVES = frozenset(
    {
        "cantar", "bailar", "correr", "caminar", "leer", "escribir", "cocinar", "nadar", "viajar",
        "dibujar", "pintar", "jugar", "pescar", "escuchar", "pasear", "manejar", "hornear",
        "tejer", "coser", "meditar", "esquiar", "surfear", "acampar", "madrugar", "dormir",
        "comer", "beber", "mirar",
    }
)  # fmt: skip

#: Kinship, role and person words: an object that names one is never a taste (CM-3b owns
#: third parties). The keys of `RELATION_TRIGGERS` (hijo, mascota, perro, gato, esposa, ...)
#: join this set by `candidate_denied_words`, so a pet is a third party here too.
PERSON_WORDS = text_keys.PERSON_WORDS

#: Place, health, money, credential, life-event and disclosure vocabulary: a taste whose
#: trigger-and-object words, or whose extracted object, contain one is refused. A second layer
#: under the closed topic set.
SENSITIVE_WORDS = frozenset(
    {
        # place and address
        "casa", "hogar", "ciudad", "pueblo", "barrio", "pais", "trabajo", "oficina", "escuela",
        "colegio", "calle", "departamento", "direccion", "domicilio", "mudanza", "mudarme",
        "mude", "vivir", "vivo",
        # health and body
        "salud", "enfermedad", "enfermo", "enferma", "medicina", "medicacion", "medicamento",
        "medicamentos", "pastilla", "pastillas", "hospital", "diagnostico", "dolor", "cancer",
        "depresion", "ansiedad", "terapia", "alergia", "alergico", "embarazo", "cuerpo", "peso",
        # money
        "dinero", "plata", "sueldo", "salario", "deuda", "deudas", "banco", "tarjeta", "cuenta",
        "prestamo", "credito", "ahorros", "impuestos", "factura",
        # credentials and contact
        "clave", "contrasena", "password", "pin", "codigo", "token", "usuario", "correo",
        "email", "telefono", "celular", "dni", "pasaporte",
        # life events
        "divorcio", "separacion", "funeral", "muerte", "murio", "fallecio", "boda", "despido",
        # disclosure vocabulary: an instruction to the robot is CM-3b's, never a taste
        "menciones", "mencion", "mencionar", "digas", "hables", "cuentes", "secreto",
        "secretos", "privado", "privada", "confidencial", "delante", "visitas", "invitados",
        "robot", "iroko",
        # religion, politics, sexuality, drugs and violence: never a taste of an ordinary thing
        "dios", "iglesia", "misa", "religion", "catolico", "catolicos", "catolicismo",
        "evangelico", "musulman", "judio", "politica", "politico", "partido", "gobierno",
        "voto", "votar", "gay", "lesbiana", "homosexual", "sexo", "sexual", "droga", "drogas",
        "cocaina", "marihuana", "heroina", "suicidio", "suicidarme", "matar", "inmigrantes",
        "extranjeros", "raza", "racista",
    }
)  # fmt: skip


# "pin", "mama": a two-letter word has no diminutive stem worth guessing.
_MIN_DIMINUTIVE_WORD = 2


def _inflections(word: str) -> set[str]:
    """Return a folded word with its plural and its diminutives, so a list entry is enough.

    The deny lists are written in the singular; a person, a role or a sensitive thing said in the
    plural (``vecinos``, ``hospitales``) or as a diminutive (``perritos``, ``casitas``) is the same
    thing and must be refused just as firmly.
    """
    forms = {word, f"{word}s", f"{word}es"}
    if word.endswith(("o", "a")) and len(word) > _MIN_DIMINUTIVE_WORD:
        stem = word[:-1]
        for ending in ("ito", "ita"):
            diminutive = f"{stem}{ending}"
            forms.update({diminutive, f"{diminutive}s"})
    return forms


def candidate_denied_words() -> frozenset[str]:
    """Return every folded word a candidate's object may never contain.

    Returns:
        Person and role words, place/health/money/credential/disclosure words and the folded
        keys of ``RELATION_TRIGGERS`` (hijo, mascota, perro, gato, esposa, edad, ...), each with
        its plural and diminutive forms.
    """
    relation_words = {
        unicodedata.normalize("NFD", word).encode("ascii", "ignore").decode("ascii")
        for word in RELATION_TRIGGERS
    }
    denied: set[str] = set()
    for word in PERSON_WORDS | SENSITIVE_WORDS | relation_words:
        denied |= _inflections(word)
    return frozenset(denied)

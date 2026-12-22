"""What a PDF may not carry before its text is read (Pipec, 2026-11-24, Plan 0088 Task B10).

A loaded document is only ever read as text, and nothing in it is executed, followed or opened.
Still, a PDF that carries active content is refused whole, so the parser is never asked to touch
it: JavaScript, an action run on opening or on a page, an embedded or attached file, any other
action, a form with a signature field or an XFA form, and rich media. A link that only points (a
URL or a page of the same file) and an opening view (a destination, or a go-to) are allowed and
never followed (Plan 0094 P-1, ADR 0042 decision 6). A QR code or a barcode in an image is not
active content either: it is never decoded nor followed, and it does not refuse a PDF (Plan 0092
D-9, ADR 0043 decision 1). Run only inside the extraction's child process.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, cast

from pypdf.generic import ArrayObject, DictionaryObject, NameObject

if TYPE_CHECKING:
    from pypdf import PageObject, PdfReader
    from pypdf.generic import PdfObject

__all__ = ["holds_active_content"]

_CATALOG_KEYS: Final = frozenset({"/AA", "/Perms"})
_NAME_TREES: Final = frozenset({"/JavaScript", "/EmbeddedFiles"})
_ANNOTATIONS: Final = frozenset(
    {"/FileAttachment", "/RichMedia", "/Screen", "/Movie", "/Sound", "/3D"}
)
#: The action types that only point, by where they sit; every other type refuses (P-1).
_ALLOWED_LINK_ACTIONS: Final = frozenset({"/URI", "/GoTo"})
_GOTO_ONLY: Final = frozenset({"/GoTo"})


def _signed_form(catalog: DictionaryObject) -> bool:
    form = catalog.get("/AcroForm")
    if form is None:
        return False
    form = form.get_object()
    if "/XFA" in form:
        return True
    return any(field.get_object().get("/FT") == "/Sig" for field in form.get("/Fields", []))


def _not_plain_destination(destination: PdfObject) -> bool:
    """Whether a resolved destination could be anything but a place in the file.

    A dictionary, an empty array, and an array holding an array or an action (a dictionary with
    ``/S``; a page has none) are not plain. A name or a string names a destination and passes.
    """
    if isinstance(destination, DictionaryObject):
        return True
    if not isinstance(destination, ArrayObject):
        return False
    parts = [part.get_object() for part in destination]
    return not parts or any(
        isinstance(part, ArrayObject) or (isinstance(part, DictionaryObject) and "/S" in part)
        for part in parts
    )


def _refused_action(action: PdfObject, allowed: frozenset[str]) -> bool:
    """Whether *action*, or any action its ``/Next`` chain reaches, is not of an *allowed* type.

    Fails closed: what is not an action dictionary, one whose ``/S`` is not a name, one reached
    twice (a cycle) and a go-to whose ``/D`` is not a plain destination are refused. The walk is
    iterative; pypdf itself may drop the tail of a very deep nested chain while parsing.
    """
    pending: list[PdfObject] = [action]
    seen: set[int] = set()
    while pending:
        current = pending.pop().get_object()
        if not isinstance(current, DictionaryObject) or id(current) in seen:
            return True
        seen.add(id(current))
        if "/S" not in current or not isinstance(kind := current["/S"], NameObject):
            return True
        if kind not in allowed:
            return True
        if kind == "/GoTo" and "/D" in current and _not_plain_destination(current["/D"]):
            return True
        if "/Next" in current:
            following = current["/Next"]
            pending.extend(following if isinstance(following, ArrayObject) else [following])
    return False


def _refused_open_action(catalog: DictionaryObject) -> bool:
    if "/OpenAction" not in catalog:
        return False
    action = catalog["/OpenAction"]
    # An array is a destination: where the file opens, not something it does.
    if isinstance(action, ArrayObject):
        return _not_plain_destination(action)
    return _refused_action(action, _GOTO_ONLY)


def _active_annotation(annotation: DictionaryObject) -> bool:
    subtype = annotation.get("/Subtype")
    if subtype in _ANNOTATIONS or "/AA" in annotation or "/AF" in annotation:
        return True
    if annotation.get("/FT") == "/Sig":
        return True
    # Whatever the subtype says: only a link has a /Dest, and an indirect one still is checked.
    if "/Dest" in annotation and _not_plain_destination(annotation["/Dest"]):
        return True
    allowed = _ALLOWED_LINK_ACTIONS if subtype == "/Link" else _GOTO_ONLY
    return any(
        _refused_action(annotation[slot], allowed) for slot in ("/A", "/PA") if slot in annotation
    )


def _active_page(page: PageObject) -> bool:
    if "/AA" in page or "/AF" in page:
        return True
    return any(_active_annotation(a.get_object()) for a in page.get("/Annots", []) or [])


def holds_active_content(reader: PdfReader) -> bool:
    """Whether the PDF carries scripts, actions, files, signatures or rich media.

    A link that only points and an opening view are not active content, and nothing here follows
    them.

    Args:
        reader: The opened, not encrypted PDF.

    Returns:
        ``True`` when any closed kind of active content is present.
    """
    catalog = cast("DictionaryObject", reader.trailer["/Root"].get_object())
    if _CATALOG_KEYS & set(catalog.keys()) or _refused_open_action(catalog):
        return True
    if _signed_form(catalog):
        return True
    names = catalog.get("/Names")
    if names is not None and _NAME_TREES & set(cast("DictionaryObject", names.get_object()).keys()):
        return True
    return any(_active_page(page) for page in reader.pages)

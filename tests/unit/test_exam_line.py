"""A result line read with the range printed beside it (Plan 0096 Task 6, ADR 0044 decision 6).

The number and its printed range are said; the mark is never said nor judged. Canary lines only.
"""

from __future__ import annotations

import re

import pytest
from server.memory.document_answer import read_result

pytestmark = pytest.mark.unit

_READ = [
    ("Glucosa 92 mg/dL 70 - 99", "Glucosa: 92 mg/dL; el examen indica de 70 a 99"),
    (
        "Hemoglobina: 13,5 g/dL (12,0 - 16,0)",
        "Hemoglobina: 13,5 g/dL; el examen indica de 12,0 a 16,0",
    ),
    (
        "Colesterol total 210 mg/dL * hasta 200",
        "Colesterol total: 210 mg/dL; el examen indica hasta 200",
    ),
    (
        "Triglicéridos 150 mg/dL * < 150",
        "Triglicéridos: 150 mg/dL; el examen indica menos de 150",
    ),
    (
        "Triglicéridos 150 mg/dL menos de 150",
        "Triglicéridos: 150 mg/dL; el examen indica menos de 150",
    ),
    ("Colesterol HDL 45 mg/dL > 40", "Colesterol HDL: 45 mg/dL; el examen indica más de 40"),
    ("Creatinina 0,87 mg/dL", "Creatinina: 0,87 mg/dL"),
    ("Creatinina:0,87 mg/dL", "Creatinina: 0,87 mg/dL"),
    ("Insulina 8 µU/mL", "Insulina: 8 µU/mL"),
    ("Glucosa 105 mg/dL H", "Glucosa: 105 mg/dL"),
    ("Glucosa 105 mg/dL 70-99 H", "Glucosa: 105 mg/dL; el examen indica de 70 a 99"),
    ("Creatinina 0,87 mg/dL 0,5 - 1,2", "Creatinina: 0,87 mg/dL; el examen indica de 0,5 a 1,2"),
    ("Glucosa 105 mg/dL 70-99 Alto", "Glucosa: 105 mg/dL; el examen indica de 70 a 99"),
    ("Glucosa 105 mg/dL 70 - 99 mg/dL", "Glucosa: 105 mg/dL; el examen indica de 70 a 99"),
    (
        "Vitamina B12 350 pg/mL [200 - 900]",
        "Vitamina B12: 350 pg/mL; el examen indica de 200 a 900",
    ),
    ("Hematocrito 41% 36 - 46", "Hematocrito: 41 %; el examen indica de 36 a 46"),
]
_AS_WRITTEN = [
    "Glucosa 92 88 70-99",
    "Glucosa 92 88 mg/dL 70-99",  # the previous result beside the new one
    "Glucosa 92 mg/dL 88 70 - 99",
    "Glucosa 92 mg/dL 88",
    "Glucosa 92 mg/dL 70 - 99 g/L",  # the range is in another unit
    "Glucosa 92 mg/dL 12-03",  # a day and a month, not a range
    "Glucosa 92 mg/dL 12-03-2026",
    "Glucosa 92 mg/dL 03-12",  # a date whose numbers grow
    "Glucosa 92 mg/dL 3-08",
    "Glucosa 92 mg/dL 12-2025",
    "Hemoglobina 13,5 g/dL H 13 - 17",  # the men's range, or a mark: nobody can tell
    "Colesterol HDL 45 mg/dL (H) > 40",
    "Tomar 2 cada 8 horas",
    "Calle Canaria 123",
    "Total $12.345",
    "La glucosa salió en 95 mg/dL",
    "Su glucosa es 95 mg/dL",
    "No superar 200 mg/dL",
    "Glucosa mayor de 126 mg/dL",
    "Valores normales 70 mg/dL",
    "Colesterol alto 240 mg/dL",
    "TSH < 0,01 mUI/L",
    "Glucosa105 mg/dL 70 - 99",  # glued: never «Glucosa10: 5 mg/dL»
    "HDL45 mg/dL",
    "HbA1c5,6 %",
    "",
]


@pytest.mark.parametrize("line, said", _READ)
def test_a_result_is_said_with_its_printed_range(line: str, said: str) -> None:
    assert read_result(line) == said


@pytest.mark.parametrize("line", _AS_WRITTEN)
def test_any_other_line_is_no_result(line: str) -> None:
    assert read_result(line) is None


@pytest.mark.parametrize(
    "mark", ["", "*", "**", "HH", "L", "(HH)", "A", "B", "Alto", "BAJO", "normal", "↑"]
)
@pytest.mark.parametrize(
    "limits", ["", "70 - 99", "(70,5 \u2013 99,5)", "hasta 200", "< 150", "> 40"]
)
@pytest.mark.parametrize("value", ["92", "0,87", "250.000"])
def test_a_mark_is_never_said_and_every_number_is_the_line_s(
    value: str, limits: str, mark: str
) -> None:
    line = " ".join(f"Glucosa {value} mg/dL {mark} {limits}".split())

    said = read_result(line)

    assert said is not None
    shape = (
        rf"Glucosa: {re.escape(value)} mg/dL(?:; el examen indica (?:de|hasta|menos de|más de) .+)?"
    )
    assert re.fullmatch(shape, said)
    assert bool(limits) == ("el examen indica" in said)
    assert all(number in line for number in re.findall(r"\d+(?:[.,]\d+)?", said))
    assert not re.search(r"\*|[↑↓]|\b(?:alto|bajo|normal|H|L|A|B)\b", said)
    assert not re.search(r"(?i)alto|bajo|normal", said)

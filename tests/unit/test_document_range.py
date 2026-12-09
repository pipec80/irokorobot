"""The pure parts of the document queue's ranged reader (Plan 0093 Task 4).

The projected section count (D-4), the byte-level line filter that keeps a flood off the event
loop, and the pipe helpers. The reader itself, with a child, is ``tests/integration/test_document_range.py``.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from server.memory import document_range
from server.memory.document_gate import UNREADABLE, DocumentRefusedError
from server.memory.document_sections import max_sections

pytestmark = pytest.mark.unit

_PREFIX = b"zz unit "


# --- the projected number of sections (Plan 0093 D-4) ---------------------------------------


def test_a_pdf_whose_projection_lands_exactly_on_the_cap_is_not_refused() -> None:
    # 30 of 1,000 pages gave 120 sections: 120 x 1000 / 30 = 4,000, the PDF cap.
    assert max_sections("pdf") == 4000
    assert not document_range.projected_too_many_sections(
        sections_so_far=120, units_done=30, units_total=1000, stored="pdf"
    )


def test_a_pdf_whose_projection_passes_the_cap_by_one_section_is_refused() -> None:
    assert document_range.projected_too_many_sections(
        sections_so_far=121, units_done=30, units_total=1000, stored="pdf"
    )


def test_nothing_is_projected_before_the_minimum_of_units_is_read() -> None:
    """Dense front matter in one or two batches must not refuse a document that fits."""
    floor = document_range.MIN_UNITS_PROJECTED
    far_over = {"sections_so_far": 100_000, "units_total": 1000, "stored": "pdf"}

    assert not document_range.projected_too_many_sections(units_done=floor - 1, **far_over)
    assert document_range.projected_too_many_sections(units_done=floor, **far_over)


def test_the_minimum_is_three_batches_of_ten() -> None:
    assert document_range.MIN_UNITS_PROJECTED == 30


def test_a_document_shorter_than_the_minimum_is_checked_when_it_is_all_read() -> None:
    """Twelve pages cannot reach thirty units: the count after the last page is the real one."""
    assert document_range.projected_too_many_sections(
        sections_so_far=4001, units_done=12, units_total=12, stored="pdf"
    )
    assert not document_range.projected_too_many_sections(
        sections_so_far=4000, units_done=12, units_total=12, stored="pdf"
    )
    assert not document_range.projected_too_many_sections(
        sections_so_far=4001, units_done=11, units_total=12, stored="pdf"
    )  # not all read: still under the floor of a document that short


def test_the_projection_uses_the_cap_of_the_format() -> None:
    assert max_sections("docx") == 2000
    assert document_range.projected_too_many_sections(
        sections_so_far=3000, units_done=1, units_total=1, stored="xlsx"
    )
    assert not document_range.projected_too_many_sections(
        sections_so_far=3000, units_done=1, units_total=1, stored="pdf"
    )


def test_a_document_read_to_its_last_unit_is_checked_against_its_real_count() -> None:
    assert not document_range.projected_too_many_sections(
        sections_so_far=4000, units_done=1000, units_total=1000, stored="pdf"
    )
    assert document_range.projected_too_many_sections(
        sections_so_far=4001, units_done=1000, units_total=1000, stored="pdf"
    )


def test_nothing_is_projected_from_no_unit() -> None:
    assert not document_range.projected_too_many_sections(
        sections_so_far=0, units_done=0, units_total=1000, stored="pdf"
    )


# --- the line filter: protocol lines kept, everything else only counted ----------------------


def test_the_filter_keeps_only_the_lines_that_start_with_the_prefix() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=10_000, max_kept=10_000)

    kept = lines.feed(b"a library line\nzz unit one\n\n\nzzforged unit x\nzz unit two\n")

    assert kept == [b"zz unit one", b"zz unit two"]


def test_a_line_split_across_chunks_is_held_until_it_is_whole() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=10_000, max_kept=10_000)

    first = lines.feed(b"zz un")  # could still become a protocol line
    second = lines.feed(b"it a long pa")
    third = lines.feed(b"yload\nzz unit next")
    last = lines.finish()  # the end of the stream completes the unfinished last line

    assert (first, second) == ([], [])
    assert third == [b"zz unit a long payload"]
    assert last == [b"zz unit next"]


def test_a_line_that_cannot_become_a_protocol_line_is_dropped_at_once() -> None:
    """Junk without a line break never piles up: it is counted and let go chunk by chunk."""
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=250_000, max_kept=10_000)

    for _ in range(100):
        assert lines.feed(b"x" * 1000) == []
    assert lines._held is None
    assert lines._noise == 100_000


def test_junk_past_its_cap_is_a_refusal() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=5000, max_kept=10_000)

    for _ in range(5):
        lines.feed(b"\n" * 1000)  # 5,000: exactly the cap, allowed
    with pytest.raises(DocumentRefusedError) as raised:
        lines.feed(b"\n")
    assert raised.value.reason == UNREADABLE


def test_a_protocol_line_over_its_cap_is_a_refusal_whether_whole_or_unfinished() -> None:
    whole = document_range._LineFilter(_PREFIX, max_line=100, max_noise=10_000, max_kept=10_000)
    unfinished = document_range._LineFilter(
        _PREFIX, max_line=100, max_noise=10_000, max_kept=10_000
    )

    with pytest.raises(DocumentRefusedError):
        whole.feed(b"zz unit " + b"a" * 200 + b"\n")
    with pytest.raises(DocumentRefusedError):
        unfinished.feed(b"zz unit " + b"a" * 200)


def test_protocol_lines_past_their_total_cap_are_a_refusal() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=10_000, max_kept=250)

    assert len(lines.feed((b"zz unit " + b"a" * 90 + b"\n") * 2)) == 2
    with pytest.raises(DocumentRefusedError):
        lines.feed(b"zz unit " + b"a" * 90 + b"\n")


# --- the pipes ---------------------------------------------------------------------------------


def _broken(error: Exception) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.set_exception(error)
    return reader


async def test_a_pipe_that_broke_under_the_emptying_is_its_end_not_an_error() -> None:
    await document_range._discard(_broken(ConnectionResetError()))
    await document_range._discard(_broken(BrokenPipeError()))
    await document_range._discard(None)


async def test_any_other_error_while_emptying_a_pipe_is_not_hidden() -> None:
    with pytest.raises(PermissionError):
        await document_range._discard(_broken(PermissionError("not a broken pipe")))


async def test_a_pipe_that_fails_while_it_is_followed_is_a_refusal() -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        await document_range._read_chunk(_broken(ConnectionResetError()))
    assert raised.value.reason == UNREADABLE


# --- fix round 2: the filter is linear, and stderr noise has no cap -----------------------------

# A chunk of 32,768 two-byte junk lines (the reviewer's probe) took 8.6 ms; a per-line Python loop
# takes about 65 ms. 0.1 s is ten times the measured cost and still under that regression, with
# room for a busy Windows runner.
_CHUNK_BUDGET_S = 0.1
# 640 chunks of 64 KB, one 40 MB line: linear work is a few hundredths of a second; the quadratic
# version (it joined and split the whole tail for each chunk) took 12.4 s. One second is far from
# both.
_LONG_LINE_BUDGET_S = 1.0


def test_a_chunk_of_tens_of_thousands_of_junk_lines_costs_one_split() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=None, max_kept=10_000)
    chunk = b"x\n" * 32768
    started = time.perf_counter()

    kept = lines.feed(chunk)

    assert time.perf_counter() - started < _CHUNK_BUDGET_S
    assert kept == []
    assert lines._noise == len(chunk)


def test_one_unterminated_forty_megabyte_line_is_held_in_linear_time() -> None:
    lines = document_range._LineFilter(
        _PREFIX, max_line=50_000_000, max_noise=None, max_kept=50_000_000
    )
    body = b"a" * 65_536
    started = time.perf_counter()

    assert lines.feed(_PREFIX) == []
    for _ in range(640):
        assert lines.feed(body) == []
    done = lines.feed(b"\n")

    assert time.perf_counter() - started < _LONG_LINE_BUDGET_S
    assert [len(line) for line in done] == [len(_PREFIX) + 640 * 65_536]


def test_a_held_line_that_passes_its_cap_is_refused_and_not_kept_growing() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=1000, max_noise=None, max_kept=10_000)

    assert lines.feed(_PREFIX + b"a" * 500) == []
    with pytest.raises(DocumentRefusedError):
        lines.feed(b"a" * 500)


def test_a_filter_without_a_noise_cap_counts_but_never_refuses_junk() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=None, max_kept=10_000)

    for _ in range(100):
        assert lines.feed(b"WARNING a repaired object\n" * 2000) == []
    assert lines._noise == 100 * 2000 * len(b"WARNING a repaired object\n")


def test_the_rest_of_a_dropped_junk_line_is_never_taken_for_a_protocol_line() -> None:
    """A line that began as junk stays junk across chunks, whatever its tail looks like."""
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=10_000, max_kept=10_000)

    assert lines.feed(b"library text ") == []
    assert lines.feed(b"zz unit forged\nzz unit real\n") == [b"zz unit real"]


def test_a_held_protocol_line_is_dropped_when_it_turns_out_to_be_junk() -> None:
    lines = document_range._LineFilter(_PREFIX, max_line=4096, max_noise=10_000, max_kept=10_000)

    assert lines.feed(b"zz un") == []  # could still be a protocol line
    assert lines.feed(b"known\nzz unit ok\n") == [b"zz unit ok"]  # ... and was not: "zz unknown"
    assert lines._held is None

import hashlib
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pymupdf
import pytest
from icalendar import Calendar

from dienstplan import (
    DienstplanError,
    Shift,
    _parse_rows,
    build_ics,
    ics_filename,
    merge_shifts,
    parse_pdf,
)

BERLIN = ZoneInfo("Europe/Berlin")


def _row(values):
    row = [None] * 36
    for index, value in values.items():
        row[index] = value
    return row


def test_parse_rows_keeps_dates_aligned_with_shift_columns(caplog):
    dates = _row({
        3: "2. März 2026", 8: "bad date", 15: "4. Maerz 2026",
        18: "5. März 2026", 23: "6. März 2026", 28: "7. März 2026", 33: "8. März 2026",
    })
    shifts = _row({
        0: "02 ADA\n  Lovelace  ", 3: "9:00", 5: "17:00", 8: "8:00", 10: "16:00",
        13: "22:00", 15: "6:00", 18: " ", 20: "17:00", 23: "25:12", 25: "18:00",
        28: "8:00", 30: "8:00", 33: "9:00", 35: "17:00",
    })
    assert _parse_rows([dates, shifts], " ada  lovelace ") == [
        Shift(
            datetime(2026, 3, 2, tzinfo=BERLIN),
            datetime(2026, 3, 2, 9, tzinfo=BERLIN),
            datetime(2026, 3, 2, 17, tzinfo=BERLIN),
        ),
        Shift(
            datetime(2026, 3, 4, tzinfo=BERLIN),
            datetime(2026, 3, 4, 22, tzinfo=BERLIN),
            datetime(2026, 3, 5, 6, tzinfo=BERLIN),
        ),
        Shift(
            datetime(2026, 3, 8, tzinfo=BERLIN),
            datetime(2026, 3, 8, 9, tzinfo=BERLIN),
            datetime(2026, 3, 8, 17, tzinfo=BERLIN),
        ),
    ]
    assert "invalid time" in caplog.text
    assert "equal start and end times" in caplog.text
    assert "25:12" not in caplog.text


@pytest.mark.parametrize("month, expected", [
    ("Januar", 1), ("Februar", 2), ("März", 3), ("Maerz", 3), ("April", 4),
    ("Mai", 5), ("Juni", 6), ("Juli", 7), ("August", 8), ("September", 9),
    ("Oktober", 10), ("November", 11), ("Dezember", 12),
])
def test_parse_rows_accepts_german_months(month, expected):
    rows = [_row({3: f"2. {month} 2026"}), _row({0: "Ada", 3: "08:00", 5: "17:00"})]
    assert _parse_rows(rows, "Ada")[0].date == datetime(2026, expected, 2, tzinfo=BERLIN)


@pytest.mark.parametrize(
    "names, message",
    [(["Adalyn", "Brada"], "not found"), (["Ada Lovelace", "ADA Byron"], "ambiguous")],
)
def test_parse_rows_requires_one_whole_word_match(names, message):
    rows = [_row({3: "2. März 2026"}), *[_row({0: name}) for name in names]]
    with pytest.raises(DienstplanError, match=message):
        _parse_rows(rows, "Ada")


def test_parse_rows_rejects_narrow_table():
    with pytest.raises(DienstplanError, match="too narrow"):
        _parse_rows([[None, None, None, "2. März 2026"], ["Ada", None, None, "8:00"]], "Ada")


def test_build_ics_uses_legacy_uid_and_berlin_timezone():
    shifts = _parse_rows(
        [_row({3: "2. März 2026"}), _row({0: "Ada", 3: "22:00", 5: "6:00"})], "Ada"
    )
    calendar = Calendar.from_ical(build_ics(shifts, "Ada"))
    assert calendar["version"] == "2.0"
    assert calendar["prodid"] == "-//transcribot//dienstplan//DE"
    timezone, = calendar.walk("VTIMEZONE")
    assert timezone["tzid"] == BERLIN.key
    event, = calendar.walk("VEVENT")
    assert event["dtstart"].params["TZID"] == event["dtend"].params["TZID"] == BERLIN.key
    assert event.decoded("dtend") == datetime(2026, 3, 3, 6, tzinfo=BERLIN)
    assert event.decoded("dtstamp").utcoffset() == timedelta(0)
    assert event["uid"] == hashlib.md5(b"2026-03-02 00:00:00", usedforsecurity=False).hexdigest()
    assert event["summary"] == "Ada Work"


def test_merge_takes_later_pdf_and_filename_uses_chronological_iso_weeks():
    dates = _row({3: "28. Dezember 2026", 8: "4. Januar 2027"})
    shifts = _parse_rows(
        [dates, _row({0: "Ada", 3: "9:00", 5: "17:00", 8: "9:00", 10: "17:00"})], "Ada"
    )
    newer = _parse_rows([dates, _row({0: "Ada", 3: "8:00", 5: "16:00"})], "Ada")
    combined = merge_shifts([[shifts[1], shifts[0]], newer])
    assert combined == [newer[0], shifts[1]]
    assert ics_filename(combined, "Ada") == "Ada_KW53-01.ics"


def _draw_table(page, rows, top):
    x, width, height = 24, 55, 20
    right = x + 36 * width
    bottom = top + len(rows) * height
    for column in range(37):
        left = x + column * width
        page.draw_line((left, top), (left, bottom))
    for index, row in enumerate(rows):
        y = top + index * height
        page.draw_line((x, y), (right, y))
        for column, value in enumerate(row):
            if value:
                page.insert_text((x + column * width + 3, y + 13), value, fontsize=7)
    page.draw_line((x, bottom), (right, bottom))


def test_parse_pdf_scans_tables_on_all_pages():
    with pymupdf.open() as document:
        page = document.new_page(width=2050)
        _draw_table(page, [_row({0: "Unrelated"}), _row({0: "Row"})], 24)
        _draw_table(page, [_row({3: "2. März 2026"}), _row({0: "Ada", 3: "9:00", 5: "17:00"})], 100)
        page = document.new_page(width=2050)
        _draw_table(page, [
            _row({0: "Name", 3: "Dienstplan"}),
            _row({3: "3. März 2026"}),
            _row({0: "Ada", 3: "9:00", 5: "17:00"}),
        ], 24)
        contents = document.tobytes()
    assert [shift.date.date() for shift in parse_pdf(contents, "Ada")] == [date(2026, 3, 2), date(2026, 3, 3)]


@pytest.mark.parametrize("next_page", [False, True])
def test_parse_pdf_finds_employee_in_second_dated_table(next_page):
    with pymupdf.open() as document:
        page = document.new_page(width=2050)
        _draw_table(page, [_row({3: "2. März 2026"}), _row({0: "Grace", 3: "8:00", 5: "16:00"})], 24)
        if next_page:
            page = document.new_page(width=2050)
        _draw_table(page, [
            _row({3: "3. März 2026"}),
            _row({0: "Ada", 3: "9:00", 5: "17:00"}),
            _row({0: "Lin"}),
        ], 100)
        contents = document.tobytes()
    shift, = parse_pdf(contents, "Ada")
    assert shift.date.date() == date(2026, 3, 3)
    assert parse_pdf(contents, "Lin") == []
    with pytest.raises(DienstplanError, match="^not found$"):
        parse_pdf(contents, "Missing")


def test_parse_pdf_requires_a_table_with_dates():
    with pymupdf.open() as document:
        document.new_page()
        contents = document.tobytes()
    with pytest.raises(DienstplanError, match="no table with a date header"):
        parse_pdf(contents, "Ada")

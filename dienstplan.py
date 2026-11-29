"""Parse Dienstplan tables and export shifts as iCalendar events."""

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pymupdf as fitz
from icalendar import Calendar, Event

LOG = logging.getLogger(__name__)
BERLIN = ZoneInfo("Europe/Berlin")
MONTHS = {
    "januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4,
    "mai": 5, "juni": 6, "juli": 7, "august": 8, "september": 9,
    "oktober": 10, "november": 11, "dezember": 12,
}
DAY_COLUMNS = ((3, 5), (8, 10), (13, 15), (18, 20), (23, 25), (28, 30), (33, 35))
TABLE_WIDTH = DAY_COLUMNS[-1][1] + 1
DATE_PATTERN = re.compile(r"([0-9]{1,2})\. (\w+) ([0-9]{4})")
TIME_PATTERN = re.compile(r"[0-9]{1,2}:[0-9]{2}")


class DienstplanError(ValueError):
    """An error suitable for the Dienstplan status message."""


class _EmployeeNotFound(DienstplanError):
    pass


@dataclass(frozen=True)
class Shift:
    date: datetime
    start: datetime
    end: datetime


def _normalise(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _parse_date(value: str | None) -> date | None:
    match = DATE_PATTERN.fullmatch(_normalise(value))
    if match is not None:
        day, month, year = match.groups()
        try:
            return date(int(year), MONTHS[month], int(day))
        except (KeyError, ValueError):
            pass
    return None


def _date_header(rows: list[list[str | None]]) -> tuple[int, list[tuple[date, int, int]]] | None:
    # extract() includes the first row when the table has an internal title row.
    for index, row in enumerate(rows[:2]):
        days = []
        for start_col, end_col in DAY_COLUMNS:
            for col in (start_col, end_col):
                day = _parse_date(row[col]) if col < len(row) else None
                if day is not None:
                    days.append((day, start_col, end_col))
                    break
        if days:
            return index, days
    return None


def _parse_time(value: str) -> time:
    if not TIME_PATTERN.fullmatch(value):
        raise ValueError("invalid time format")
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def _parse_rows(rows: list[list[str | None]], employee: str) -> list[Shift]:
    header = _date_header(rows)
    if header is None:
        if max(map(len, rows[:2]), default=0) < TABLE_WIDTH:
            raise DienstplanError("table is too narrow")
        raise DienstplanError("no table with a date header found")
    header_index, days = header

    name = _normalise(employee)
    pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
    matches = [
        row for row in rows[header_index + 1:]
        if name and row and pattern.search(_normalise(row[0]))
    ]
    if not matches:
        raise _EmployeeNotFound("not found")
    if len(matches) > 1:
        raise DienstplanError("ambiguous")
    row = matches[0]
    if min(len(rows[header_index]), len(row)) < TABLE_WIDTH:
        raise DienstplanError("table is too narrow")

    shifts = []
    for day, start_col, end_col in days:
        start_text = (row[start_col] or "").strip()
        end_text = (row[end_col] or "").strip()
        if not start_text or not end_text:
            continue
        try:
            start_time, end_time = _parse_time(start_text), _parse_time(end_text)
        except ValueError:
            LOG.warning("Skipping shift with an invalid time")
            continue
        if end_time == start_time:
            LOG.warning("Skipping shift with equal start and end times")
            continue
        end_day = day + timedelta(days=1) if end_time < start_time else day
        midnight = datetime.combine(day, time.min, tzinfo=BERLIN)
        start = datetime.combine(day, start_time, tzinfo=BERLIN)
        end = datetime.combine(end_day, end_time, tzinfo=BERLIN)
        shifts.append(Shift(midnight, start, end))
    return shifts


def parse_pdf(pdf_bytes: bytes, employee: str) -> list[Shift]:
    shifts = []
    found_table = found_employee = False
    try:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
            if not document.is_pdf or document.needs_pass:
                raise DienstplanError("PDF is unreadable or password-protected")
            for page in document:
                for table in page.find_tables() or ():
                    rows = table.extract()
                    if _date_header(rows) is not None:
                        found_table = True
                        try:
                            shifts.extend(_parse_rows(rows, employee))
                        except _EmployeeNotFound:
                            continue
                        found_employee = True
    except fitz.FileDataError:
        raise DienstplanError("PDF is unreadable") from None
    if not found_table:
        raise DienstplanError("no table with a date header found")
    if not found_employee:
        raise DienstplanError("not found")
    return shifts


def merge_shifts(batches: list[list[Shift]]) -> list[Shift]:
    by_date = {shift.date: shift for batch in batches for shift in batch}
    return [by_date[day] for day in sorted(by_date)]


def build_ics(shifts: list[Shift], employee: str) -> bytes:
    calendar = Calendar()
    calendar.add("version", "2.0")
    calendar.add("prodid", "-//transcribot//dienstplan//DE")
    stamp = datetime.now(UTC)
    for shift in shifts:
        event = Event()
        event.add("dtstart", shift.start)
        event.add("dtend", shift.end)
        event.add("dtstamp", stamp)
        event.add("summary", f"{employee} Work")
        # Keep the UID generated from the legacy pandas midnight timestamp.
        midnight = f"{shift.date.date().isoformat()} 00:00:00".encode()
        event.add("uid", hashlib.md5(midnight, usedforsecurity=False).hexdigest())
        calendar.add_component(event)
    calendar.add_missing_timezones()
    return calendar.to_ical()


def ics_filename(shifts: list[Shift], employee: str) -> str:
    first = min(shift.date for shift in shifts).isocalendar().week
    last = max(shift.date for shift in shifts).isocalendar().week
    return f"{employee}_KW{first:02d}-{last:02d}.ics"

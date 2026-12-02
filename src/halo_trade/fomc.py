"""The Federal Reserve's meeting calendar page, read for the decision times of each meeting.

Shared by the market desk (the next meeting, for the rules) and the market database (every meeting
on the page, for backtests). Only month names and digits are read from the page.
"""
from __future__ import annotations

import calendar
import re
from typing import Optional

CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
_YEAR_HEADING = re.compile(r">\s*(20\d\d) FOMC Meetings\s*<", re.IGNORECASE)
_MEETING = re.compile(
    r'fomc-meeting__month[^>]{0,120}>\s*<strong>\s*([A-Za-z/]{3,24})\s*</strong>.{0,400}?fomc-meeting__date[^>]{0,120}>\s*([0-9]{1,2}(?:\s*-\s*[0-9]{1,2})?)',
    re.DOTALL,
)
_MONTHS = {name: index for index, name in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
DECISION_UTC_HOUR = 18  # the statement comes out at 2 pm Eastern; within an hour either way


class NoCalendar(ValueError):
    """The page had no year of meetings on it."""


def meetings(body: bytes) -> list[int]:
    """Every meeting's decision time on the page, in ms, oldest first."""
    document = body.decode("utf-8", "replace")
    headings = list(_YEAR_HEADING.finditer(document))
    if not headings:
        raise NoCalendar("no calendar")
    found = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(document)
        for meeting in _MEETING.finditer(document, heading.end(), end):
            when = decision_ms(int(heading.group(1)), meeting.group(1), meeting.group(2))
            if when is not None:
                found.append(when)
    return sorted(found)


def decision_ms(year: int, months: str, days: str) -> Optional[int]:
    parts = [part.strip()[:3].lower() for part in months.split("/")]
    month = _MONTHS.get(parts[-1])
    if month is None:
        return None
    last_day = int(days.split("-")[-1].strip())
    if not 1 <= last_day <= calendar.monthrange(year, month)[1]:
        return None
    return calendar.timegm((year, month, last_day, DECISION_UTC_HOUR, 0, 0)) * 1000

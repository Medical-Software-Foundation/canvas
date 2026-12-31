"""When a note template or rule acts on a booked visit.

By default a booked visit gets its template, and its rules run, when the visit
is booked. A template or rule can instead wait until ``apply_days_before`` days
(that many 24-hour days) before the visit starts, so a visit booked months
ahead gets the questionnaire versions current near the visit. The scheduled
task in ``handlers/scheduled_apply.py`` catches visits as they come into range.

Notes that aren't a booked visit (started directly, or with no appointment)
are never held back.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

MIN_DAYS_BEFORE = 1
MAX_DAYS_BEFORE = 60


def days_before(row: Any) -> int | None:
    """The row's days-before-the-visit setting, or None when it acts at booking."""
    value = getattr(row, "apply_days_before", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if MIN_DAYS_BEFORE <= value <= MAX_DAYS_BEFORE else None


def clean_days_before(raw: Any) -> tuple[int | None, str | None]:
    """An admin's days-before value: None for "at booking", or a whole number in range."""
    if raw is None:
        return None, None
    if raw == "":
        return None, "Enter how many days before the visit"
    if isinstance(raw, bool):
        return None, "Days before the visit must be a whole number"
    if isinstance(raw, str) and raw.strip().isdecimal():
        raw = int(raw.strip())
    if not isinstance(raw, int) or not MIN_DAYS_BEFORE <= raw <= MAX_DAYS_BEFORE:
        return None, f"Days before the visit must be a whole number from {MIN_DAYS_BEFORE} to {MAX_DAYS_BEFORE}"
    return raw, None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def due(row: Any, visit_start: datetime | None, now: datetime | None = None) -> bool:
    """Whether ``row`` acts now on a visit starting at ``visit_start``.

    True for a row that acts at booking, for a note with no visit, and once the
    visit is within the row's days before.
    """
    days = days_before(row)
    if days is None or visit_start is None:
        return True
    return visit_start - (now or now_utc()) <= timedelta(days=days)

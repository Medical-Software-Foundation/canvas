from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from charting_tools.timing import MAX_DAYS_BEFORE, MIN_DAYS_BEFORE, clean_days_before, days_before, due

NOW = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (7, 7), (MIN_DAYS_BEFORE, 1), (MAX_DAYS_BEFORE, 60), (0, None), (61, None), (True, None), ("7", None)],
)
def test_days_before_reads_a_whole_number_in_range(value: Any, expected: int | None) -> None:
    assert days_before(SimpleNamespace(apply_days_before=value)) == expected


def test_rows_without_the_column_act_at_booking() -> None:
    assert days_before(SimpleNamespace()) is None


@pytest.mark.parametrize(("raw", "expected"), [(None, None), (7, 7), ("14", 14), (" 3 ", 3), (60, 60)])
def test_clean_days_before_accepts(raw: Any, expected: int | None) -> None:
    assert clean_days_before(raw) == (expected, None)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "Enter how many days before the visit"),
        (True, "Days before the visit must be a whole number"),
        (0, "from 1 to 60"),
        (61, "from 1 to 60"),
        ("-1", "from 1 to 60"),
        (2.5, "from 1 to 60"),
        ("two", "from 1 to 60"),
    ],
)
def test_clean_days_before_refuses(raw: Any, message: str) -> None:
    value, error = clean_days_before(raw)
    assert value is None
    assert error is not None and message in error


def test_due_at_once_without_a_setting_or_a_visit() -> None:
    assert due(SimpleNamespace(apply_days_before=None), NOW + timedelta(days=90), now=NOW)
    assert due(SimpleNamespace(apply_days_before=7), None, now=NOW)


def test_due_once_the_visit_is_within_its_days() -> None:
    row = SimpleNamespace(apply_days_before=7)
    assert not due(row, NOW + timedelta(days=7, seconds=1), now=NOW)
    assert due(row, NOW + timedelta(days=7), now=NOW)
    assert due(row, NOW + timedelta(hours=1), now=NOW)

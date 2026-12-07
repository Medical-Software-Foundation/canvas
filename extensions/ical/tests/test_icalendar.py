"""Tests for the VEVENT and VCALENDAR text builders."""

from datetime import UTC, datetime

import pytest

from ical.icalendar import Calendar, Event

FULL_EVENT = {
    "id": "appt-1",
    "event_title": "Office Visit, Follow-up",
    "start_time": datetime(2026, 12, 10, 15, 0, tzinfo=UTC),
    "duration_minutes": 30,
    "location": "Main; Suite 2",
    "status": "confirmed",
    "organizer_name": "Pat Smith",
    "organizer_email": "smith@example.com",
}


def vevent_lines(event_data: dict) -> list[str]:
    return Event(event_data).to_vevent().split("\r\n")


def test_full_event_renders_every_property() -> None:
    lines = vevent_lines(FULL_EVENT)
    assert lines[0] == "BEGIN:VEVENT"
    assert "UID:appt-1" in lines
    assert "DTSTART:20261210T150000Z" in lines
    assert "DURATION:PT30M" in lines
    assert "SUMMARY:Office Visit\\, Follow-up" in lines
    assert "LOCATION:Main\\; Suite 2" in lines
    assert 'ORGANIZER;CN="Pat Smith":mailto:smith@example.com' in lines
    assert "STATUS:CONFIRMED" in lines
    assert lines[-1] == "END:VEVENT"


def test_null_duration_omits_duration() -> None:
    lines = vevent_lines({**FULL_EVENT, "duration_minutes": None})
    assert not any(line.startswith("DURATION") for line in lines)
    assert not any(line.startswith("DTEND") for line in lines)
    assert "DTSTART:20261210T150000Z" in lines


def test_zero_duration_is_kept() -> None:
    assert "DURATION:PT0M" in vevent_lines({**FULL_EVENT, "duration_minutes": 0})


def test_null_location_omits_location() -> None:
    lines = vevent_lines({**FULL_EVENT, "location": None})
    assert not any(line.startswith("LOCATION") for line in lines)


def test_empty_organizer_name_omits_common_name() -> None:
    lines = vevent_lines({**FULL_EVENT, "organizer_name": ""})
    assert "ORGANIZER:mailto:smith@example.com" in lines


def test_null_organizer_email_omits_organizer() -> None:
    lines = vevent_lines({**FULL_EVENT, "organizer_email": None})
    assert not any(line.startswith("ORGANIZER") for line in lines)


def test_calendar_wraps_events() -> None:
    calendar = Calendar()
    calendar.add_event(Event({**FULL_EVENT, "location": None, "duration_minutes": None}))
    text = calendar.to_vcalendar()
    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n")
    assert text.endswith("END:VEVENT\r\nEND:VCALENDAR")
    assert "None" not in text


def test_organizer_name_is_quoted() -> None:
    lines = vevent_lines({**FULL_EVENT, "organizer_name": 'Pat "PJ" Smith, Jr.; MD'})
    assert 'ORGANIZER;CN="Pat PJ Smith, Jr.; MD":mailto:smith@example.com' in lines


def test_calendar_skips_event_without_start_time() -> None:
    calendar = Calendar()
    calendar.add_event(Event({**FULL_EVENT, "id": "no-start", "start_time": None}))
    calendar.add_event(Event(FULL_EVENT))
    text = calendar.to_vcalendar()
    assert "UID:no-start" not in text
    assert text.count("BEGIN:VEVENT") == 1
    assert "UID:appt-1" in text


def test_summary_and_location_escape_rfc5545_text() -> None:
    lines = vevent_lines(
        {
            **FULL_EVENT,
            "event_title": "Visit\\Follow-up; part 1,\r\nEND:VEVENT",
            "location": "Main\\Annex,\r\nSuite; 2",
        }
    )
    assert r"SUMMARY:Visit\\Follow-up\; part 1\,\nEND:VEVENT" in lines
    assert r"LOCATION:Main\\Annex\,\nSuite\; 2" in lines
    assert "END:VEVENT" == lines[-1]
    assert lines.count("END:VEVENT") == 1


def test_uid_and_organizer_strip_line_breaks() -> None:
    lines = vevent_lines(
        {
            **FULL_EVENT,
            "id": "appt-1\r\nX-INJECTED:1",
            "organizer_name": "Pat\r\nX-INJECTED:2",
            "organizer_email": "smith@example.com\r\nX-INJECTED:3",
        }
    )
    assert "UID:appt-1X-INJECTED:1" in lines
    assert 'ORGANIZER;CN="PatX-INJECTED:2":mailto:smith@example.comX-INJECTED:3' in lines
    assert not any(line.startswith("X-INJECTED") for line in lines)


@pytest.mark.parametrize(
    "line_break",
    [
        pytest.param("\u2028", id="line-separator"),
        pytest.param("\u2029", id="paragraph-separator"),
        pytest.param("\x85", id="next-line"),
        pytest.param("\x0b", id="vertical-tab"),
        pytest.param("\x0c", id="form-feed"),
        pytest.param("\x1c", id="file-separator"),
    ],
)
def test_unicode_line_breaks_cannot_start_a_new_line(line_break: str) -> None:
    text = Event(
        {
            **FULL_EVENT,
            "id": f"appt-1{line_break}X-INJECTED:1",
            "event_title": f"Visit{line_break}X-INJECTED:2",
            "location": f"Main{line_break}X-INJECTED:3",
            "organizer_name": f"Pat{line_break}X-INJECTED:4",
            "organizer_email": f"smith@example.com{line_break}X-INJECTED:5",
        }
    ).to_vevent()
    assert line_break not in text
    assert not any(line.startswith("X-INJECTED") for line in text.splitlines())
    lines = text.split("\r\n")
    assert "UID:appt-1X-INJECTED:1" in lines
    assert r"SUMMARY:Visit\nX-INJECTED:2" in lines
    assert r"LOCATION:Main\nX-INJECTED:3" in lines
    assert 'ORGANIZER;CN="PatX-INJECTED:4":mailto:smith@example.comX-INJECTED:5' in lines

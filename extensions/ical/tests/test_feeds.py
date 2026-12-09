"""Tests for which appointments the calendar feeds publish.

Appointments are created in the test database with the SDK factories, so the
feed's real queryset runs against them. Each test reads the UIDs out of the
.ics body the route returns.
"""

from base64 import b64encode
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from django.utils import timezone

from canvas_sdk.test_utils.factories import (
    CanvasUserFactory,
    NoteFactory,
    PracticeLocationFactory,
    StaffFactory,
)
from canvas_sdk.v1.data.appointment import Appointment, AppointmentProgressStatus
from canvas_sdk.v1.data.note import CurrentNoteStateEvent, NoteStates

from ical.routes.feeds import Calendars

SALT = "test-salt"
SECRETS = {"CALENDAR_LINK_SALT__EXISTING_LINKS_BECOME_INVALID_IF_CHANGED": SALT}


def _token(identifier: str) -> str:
    digest = sha256(SALT.encode() + identifier.encode()).hexdigest()
    return b64encode(f"{digest}:{identifier}".encode()).decode()


def _handler(kind: str, identifier: str) -> Calendars:
    event = Mock()
    event.context = {"method": "GET", "path": f"/{kind}/{_token(identifier)}"}
    handler = Calendars(event=event, secrets=SECRETS)
    handler.__dict__["request"] = SimpleNamespace(
        path_params={"id": _token(identifier)}, headers={}, query_params={}
    )
    return handler


def _uids(responses: list[Any]) -> set[str]:
    (response,) = responses
    body = response.content.decode()
    return {line.removeprefix("UID:") for line in body.split("\r\n") if line.startswith("UID:")}


def _appointment(provider: Any, location: Any, **overrides: Any) -> Appointment:
    fields = {
        "provider": provider,
        "location": location,
        "start_time": timezone.now() + timedelta(days=1),
        "duration_minutes": 30,
        "status": AppointmentProgressStatus.CONFIRMED,
        "telehealth_instructions_sent": False,
    }
    fields.update(overrides)
    return Appointment.objects.create(**fields)


def _with_note_state(appointment: Appointment, state: str) -> Appointment:
    note = NoteFactory(provider=appointment.provider)
    CurrentNoteStateEvent.objects.create(note=note, state=state)
    appointment.note = note
    appointment.save()
    return appointment


@pytest.fixture
def provider() -> Any:
    return StaffFactory()


@pytest.fixture
def location() -> Any:
    return PracticeLocationFactory()


@pytest.mark.django_db
def test_provider_feed_keeps_appointments_that_are_still_happening(provider, location) -> None:
    kept = [
        _appointment(provider, location, status=status)
        for status in (
            AppointmentProgressStatus.UNCONFIRMED,
            AppointmentProgressStatus.CONFIRMED,
            AppointmentProgressStatus.ARRIVED,
        )
    ]
    booked = _with_note_state(_appointment(provider, location), NoteStates.BOOKED)

    uids = _uids(_handler("provider", str(provider.id)).provider_calendar())

    assert uids == {str(a.id) for a in [*kept, booked]}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status", [AppointmentProgressStatus.CANCELLED, AppointmentProgressStatus.NOSHOWED]
)
def test_provider_feed_leaves_out_cancelled_and_no_show_status(provider, location, status) -> None:
    kept = _appointment(provider, location)
    _appointment(provider, location, status=status)

    uids = _uids(_handler("provider", str(provider.id)).provider_calendar())

    assert uids == {str(kept.id)}


@pytest.mark.django_db
def test_provider_feed_leaves_out_entered_in_error(provider, location) -> None:
    kept = _appointment(provider, location)
    _appointment(provider, location, entered_in_error=CanvasUserFactory())

    uids = _uids(_handler("provider", str(provider.id)).provider_calendar())

    assert uids == {str(kept.id)}


@pytest.mark.django_db
@pytest.mark.parametrize("state", [NoteStates.CANCELLED, NoteStates.DELETED, NoteStates.NOSHOW])
def test_provider_feed_leaves_out_note_level_cancellations(provider, location, state) -> None:
    """A cancel or delete from the note footer leaves the appointment status untouched."""
    kept = _appointment(provider, location)
    _with_note_state(_appointment(provider, location), state)

    uids = _uids(_handler("provider", str(provider.id)).provider_calendar())

    assert uids == {str(kept.id)}


@pytest.mark.django_db
def test_provider_feed_keeps_only_the_new_time_of_a_rescheduled_appointment(provider, location) -> None:
    original = _appointment(provider, location)
    rescheduled = _appointment(
        provider,
        location,
        start_time=timezone.now() + timedelta(days=2),
        appointment_rescheduled_from=original,
    )

    uids = _uids(_handler("provider", str(provider.id)).provider_calendar())

    assert uids == {str(rescheduled.id)}


@pytest.mark.django_db
def test_provider_feed_window_and_provider_scope_are_unchanged(provider, location) -> None:
    kept = _appointment(provider, location)
    _appointment(provider, location, start_time=timezone.now() - timedelta(days=60))
    _appointment(provider, location, start_time=timezone.now() + timedelta(days=400))
    _appointment(StaffFactory(), location)

    uids = _uids(_handler("provider", str(provider.id)).provider_calendar())

    assert uids == {str(kept.id)}


@pytest.mark.django_db
def test_location_feed_applies_the_same_rules(provider, location) -> None:
    kept = _appointment(provider, location)
    _appointment(provider, location, status=AppointmentProgressStatus.CANCELLED)
    _appointment(provider, location, entered_in_error=CanvasUserFactory())
    _with_note_state(_appointment(provider, location), NoteStates.DELETED)
    _appointment(provider, location, appointment_rescheduled_from=kept)
    rescheduled_to = Appointment.objects.get(appointment_rescheduled_from=kept)

    uids = _uids(_handler("location", str(location.id)).location_calendar())

    assert uids == {str(rescheduled_to.id)}

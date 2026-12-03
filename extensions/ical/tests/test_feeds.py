"""Tests for the calendar feed routes and the staff calendar links page."""

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ical.routes import feeds
from ical.routes.feeds import Calendars, Information

SALT_KEY = "CALENDAR_LINK_SALT__EXISTING_LINKS_BECOME_INVALID_IF_CHANGED"
SALT = "test-salt"


def token_for(identifier: str, salt: str = SALT) -> str:
    """Build a token the way Information mints calendar links."""
    computed_hash = sha256(salt.encode() + identifier.encode()).hexdigest()
    return b64encode(f"{computed_hash}:{identifier}".encode()).decode()


def make_calendars(secrets: dict | None = None, token: str = "") -> Calendars:
    api = Calendars.__new__(Calendars)
    api.secrets = {SALT_KEY: SALT} if secrets is None else secrets
    api.request = SimpleNamespace(path_params={"id": token}, headers={})
    return api


def make_information(secrets: dict | None = None) -> Information:
    api = Information.__new__(Information)
    api.secrets = {SALT_KEY: SALT} if secrets is None else secrets
    api.request = SimpleNamespace(headers={"canvas-logged-in-user-id": "staff-1"})
    api.event = SimpleNamespace(
        context={"absolute_uri": "https://example.canvasmedical.com/plugin-io/api/ical/calendars"}
    )
    return api


def b64(raw: bytes) -> str:
    return b64encode(raw).decode()


# Token validation


def test_valid_token_returns_identifier() -> None:
    api = make_calendars()
    assert api.get_validated_calendar_identifier(token_for("abc123")) == "abc123"


def test_token_with_wrong_hash_returns_none() -> None:
    api = make_calendars()
    assert api.get_validated_calendar_identifier(token_for("abc123", salt="other")) is None


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("not base64 at all!!", id="non-base64"),
        pytest.param("abc", id="bad-padding"),
        pytest.param(b64(b"\xff\xfe\xfd:abc"), id="non-utf8"),
        pytest.param(b64(b"no-colon-here"), id="no-colon"),
        pytest.param(b64(b"hash:abc:extra"), id="two-colons"),
        pytest.param("", id="empty"),
    ],
)
def test_malformed_token_returns_none(token: str) -> None:
    api = make_calendars()
    assert api.get_validated_calendar_identifier(token) is None


def test_hash_compare_is_constant_time() -> None:
    api = make_calendars()
    with patch.object(feeds.hmac, "compare_digest", wraps=feeds.hmac.compare_digest) as spy:
        assert api.get_validated_calendar_identifier(token_for("abc123")) == "abc123"
    spy.assert_called_once()


@pytest.mark.parametrize(
    "secrets",
    [
        pytest.param({SALT_KEY: ""}, id="empty-salt"),
        pytest.param({SALT_KEY: "   "}, id="blank-salt"),
        pytest.param({}, id="missing-salt"),
    ],
)
def test_unconfigured_salt_rejects_tokens(secrets: dict) -> None:
    api = make_calendars(secrets=secrets)
    # A token minted from the same unconfigured salt must not unlock a calendar.
    salt = secrets.get(SALT_KEY, "")
    assert api.get_validated_calendar_identifier(token_for("abc123", salt=salt)) is None


# Feed routes


def assert_not_found(result: list) -> None:
    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.NOT_FOUND
    assert result[0].content == b"Calendar not found"


def test_location_route_malformed_token_is_404() -> None:
    api = make_calendars(token="not base64 at all!!")
    with patch.object(feeds, "PracticeLocation") as location_model:
        result = api.location_calendar()
    assert_not_found(result)
    location_model.objects.filter.assert_not_called()


def test_provider_route_malformed_token_is_404() -> None:
    api = make_calendars(token=b64(b"\xff\xfe"))
    with patch.object(feeds, "Staff") as staff_model:
        result = api.provider_calendar()
    assert_not_found(result)
    staff_model.objects.filter.assert_not_called()


def test_provider_route_empty_salt_is_404() -> None:
    api = make_calendars(secrets={SALT_KEY: ""}, token=token_for("staff-1", salt=""))
    with patch.object(feeds, "Staff") as staff_model:
        result = api.provider_calendar()
    assert_not_found(result)
    staff_model.objects.filter.assert_not_called()


def appointment_queryset(rows: list[dict]) -> MagicMock:
    """Mock `Appointment.objects.filter(...).filter(...).values(...)` returning rows."""
    model = MagicMock()
    model.objects.filter.return_value.filter.return_value.values.return_value = rows
    return model


SPARSE_APPOINTMENT = {
    "id": "appt-1",
    "note_type__display": "Office Visit",
    "start_time": datetime(2026, 12, 10, 15, 0, tzinfo=UTC),
    "duration_minutes": None,
    "location__short_name": None,
    "status": "confirmed",
    "provider__first_name": None,
    "provider__last_name": "Smith",
    "provider__user__email": "smith@example.com",
}


def test_provider_feed_renders_with_null_fields() -> None:
    api = make_calendars(token=token_for("staff-1"))
    provider = SimpleNamespace(first_name="Pat", last_name="Smith")
    appointments = appointment_queryset([SPARSE_APPOINTMENT])
    with (
        patch.object(feeds, "Staff") as staff_model,
        patch.object(feeds, "Appointment", appointments),
    ):
        staff_model.objects.filter.return_value.exists.return_value = True
        staff_model.objects.get.return_value = provider
        result = api.provider_calendar()

    staff_model.objects.get.assert_called_once_with(id="staff-1")
    appointments.objects.filter.assert_called_once_with(provider__id="staff-1")
    assert result[0].status_code == HTTPStatus.OK
    body = result[0].content.decode()
    assert "UID:appt-1" in body
    assert 'ORGANIZER;CN="Smith":mailto:smith@example.com' in body
    assert "LOCATION" not in body
    assert "DURATION" not in body
    assert "None" not in body


def test_location_feed_renders_with_null_fields() -> None:
    api = make_calendars(token=token_for("loc-1"))
    location = SimpleNamespace(short_name="Main")
    appointments = appointment_queryset([{**SPARSE_APPOINTMENT, "provider__last_name": None}])
    with (
        patch.object(feeds, "PracticeLocation") as location_model,
        patch.object(feeds, "Appointment", appointments),
    ):
        location_model.objects.filter.return_value.exists.return_value = True
        location_model.objects.get.return_value = location
        result = api.location_calendar()

    location_model.objects.get.assert_called_once_with(id="loc-1")
    appointments.objects.filter.assert_called_once_with(location__id="loc-1")
    assert result[0].status_code == HTTPStatus.OK
    body = result[0].content.decode()
    assert "UID:appt-1" in body
    assert "ORGANIZER:mailto:smith@example.com" in body
    assert "None" not in body


def test_provider_route_unknown_id_is_404() -> None:
    api = make_calendars(token=token_for("missing-staff"))
    with patch.object(feeds, "Staff") as staff_model:
        staff_model.objects.filter.return_value.exists.return_value = False
        result = api.provider_calendar()
    assert_not_found(result)
    staff_model.objects.filter.assert_called_once_with(id="missing-staff")
    staff_model.objects.get.assert_not_called()


def test_location_route_unknown_id_is_404() -> None:
    api = make_calendars(token=token_for("missing-loc"))
    with patch.object(feeds, "PracticeLocation") as location_model:
        location_model.objects.filter.return_value.exists.return_value = False
        result = api.location_calendar()
    assert_not_found(result)
    location_model.objects.filter.assert_called_once_with(id="missing-loc")
    location_model.objects.get.assert_not_called()


def test_provider_feed_skips_appointment_without_start_time() -> None:
    api = make_calendars(token=token_for("staff-1"))
    provider = SimpleNamespace(first_name="Pat", last_name="Smith")
    appointments = appointment_queryset(
        [{**SPARSE_APPOINTMENT, "id": "no-start", "start_time": None}, SPARSE_APPOINTMENT]
    )
    with (
        patch.object(feeds, "Staff") as staff_model,
        patch.object(feeds, "Appointment", appointments),
    ):
        staff_model.objects.filter.return_value.exists.return_value = True
        staff_model.objects.get.return_value = provider
        result = api.provider_calendar()

    assert result[0].status_code == HTTPStatus.OK
    body = result[0].content.decode()
    assert "UID:no-start" not in body
    assert body.count("BEGIN:VEVENT") == 1
    assert "UID:appt-1" in body


def test_provider_feed_filename_is_header_safe() -> None:
    api = make_calendars(token=token_for("staff-1"))
    provider = SimpleNamespace(first_name='Pat "PJ"\r\nSet-Cookie: a=b', last_name="\u5c71\u7530")
    with (
        patch.object(feeds, "Staff") as staff_model,
        patch.object(feeds, "Appointment", appointment_queryset([])),
    ):
        staff_model.objects.filter.return_value.exists.return_value = True
        staff_model.objects.get.return_value = provider
        result = api.provider_calendar()

    assert result[0].status_code == HTTPStatus.OK
    assert result[0].headers["Content-Disposition"] == (
        'attachment; filename="Provider Appointments Pat _PJ___Set-Cookie_ a_b __.ics"'
    )


def test_location_feed_filename_is_header_safe() -> None:
    api = make_calendars(token=token_for("loc-1"))
    location = SimpleNamespace(short_name="\u6771\u4eac")
    with (
        patch.object(feeds, "PracticeLocation") as location_model,
        patch.object(feeds, "Appointment", appointment_queryset([])),
    ):
        location_model.objects.filter.return_value.exists.return_value = True
        location_model.objects.get.return_value = location
        result = api.location_calendar()

    disposition = result[0].headers["Content-Disposition"]
    assert disposition == 'attachment; filename="Location Appointments __.ics"'
    disposition.encode("latin-1")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        pytest.param("Main Clinic-2_a.b", "Main Clinic-2_a.b", id="safe-unchanged"),
        pytest.param('a"b\r\nc', "a_b__c", id="quote-crlf"),
        pytest.param("\u6771\u4eac", "__", id="cjk"),
        pytest.param("", "calendar", id="empty"),
        pytest.param("   ", "calendar", id="blank"),
    ],
)
def test_safe_filename(name: str, expected: str) -> None:
    assert feeds.safe_filename(name) == expected


# Staff calendar links page


@pytest.mark.parametrize(
    "secrets",
    [
        pytest.param({SALT_KEY: ""}, id="empty-salt"),
        pytest.param({}, id="missing-salt"),
    ],
)
def test_links_page_without_salt_mints_no_links(secrets: dict) -> None:
    api = make_information(secrets=secrets)
    with (
        patch.object(feeds, "Staff") as staff_model,
        patch.object(feeds, "PracticeLocation") as location_model,
        patch.object(feeds, "render_to_string") as render,
    ):
        staff_model.objects.get.return_value = SimpleNamespace(
            id="staff-1", first_name="Pat", last_name="Smith"
        )
        location_model.objects.filter.return_value.values.return_value = [
            {"id": "loc-1", "short_name": "Main"}
        ]
        result = api.ical_links()

    render.assert_not_called()
    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.SERVICE_UNAVAILABLE
    body = result[0].content.decode()
    assert "Calendar links are not configured" in body
    assert "/ical/provider/" not in body


def test_links_page_with_salt_mints_links_that_validate() -> None:
    api = make_information()
    with (
        patch.object(feeds, "Staff") as staff_model,
        patch.object(feeds, "PracticeLocation") as location_model,
        patch.object(feeds, "render_to_string", return_value="<html></html>") as render,
    ):
        staff_model.objects.get.return_value = SimpleNamespace(
            id="staff-1", first_name="Pat", last_name="Smith"
        )
        location_model.objects.filter.return_value.values.return_value = [
            {"id": "loc-1", "short_name": "Main"}
        ]
        result = api.ical_links()

    assert result[0].status_code == HTTPStatus.OK
    context = render.call_args.args[1]
    provider_url = context["personal_calendar_url"]
    assert provider_url.startswith("https://example.canvasmedical.com/plugin-io/api/ical/provider/")
    provider_token = provider_url.rsplit("/", 1)[1]
    assert provider_token == token_for("staff-1")
    assert make_calendars().get_validated_calendar_identifier(provider_token) == "staff-1"
    assert context["location_calendars"][0]["url"].endswith(token_for("loc-1"))

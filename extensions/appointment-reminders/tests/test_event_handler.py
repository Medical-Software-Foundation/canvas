"""Tests for handlers/event_handler.py — appointment-event-driven
notifications and auto-form-assignment.

`compute()` orchestrates several services (config, forms, delivery,
templates, history). We mock all of them and verify the right things
are called in the right circumstances.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest


from appointment_reminders.handlers.event_handler import AppointmentEventHandler
from appointment_reminders.services.config import CampaignConfig


def _handler(
    event_name: str = "APPOINTMENT_CREATED",
    appointment_id: str = "appt-1",
    patient_id: str | None = "patient-1",
) -> AppointmentEventHandler:
    handler = AppointmentEventHandler.__new__(AppointmentEventHandler)
    event = MagicMock()
    event.name = event_name
    event.target.id = appointment_id
    event.context = {}
    if patient_id is not None:
        event.context = {"patient": {"id": patient_id}}
    handler.event = event
    handler.secrets = {
        "twilio-account-sid": "AC",
        "twilio-auth-token": "tok",
        "twilio-phone-number": "+1800",
        "sendgrid-api-key": "SG",
        "sendgrid-from-email": "from@example.com",
    }
    return handler


def _appointment(
    appt_id="appt-1",
    note_type_id="nt-1",
    note_type_name="Initial",
    days_out: int = 7,
) -> MagicMock:
    appt = MagicMock()
    appt.id = appt_id
    note_type = MagicMock()
    note_type.id = note_type_id
    note_type.name = note_type_name
    appt.note_type = note_type
    appt.start_time = datetime.now(timezone.utc) + timedelta(days=days_out)
    return appt


# ---- compute() — early returns ----

def test_compute_returns_empty_when_no_patient_id() -> None:
    handler = _handler(patient_id=None)
    with patch(
        "appointment_reminders.handlers.event_handler.load_config"
    ) as mock_load:
        result = handler.compute()
    assert result == []
    mock_load.assert_not_called()


def test_compute_returns_empty_when_appointment_not_found() -> None:
    handler = _handler(event_name="APPOINTMENT_CREATED")

    class DNE(Exception):
        pass

    with patch(
        "appointment_reminders.handlers.event_handler.load_config"
    ) as mock_load, patch(
        "appointment_reminders.handlers.event_handler.Appointment"
    ) as mock_appt_cls:
        mock_load.return_value = CampaignConfig()
        mock_appt_cls.DoesNotExist = DNE
        chain = mock_appt_cls.objects.select_related.return_value.prefetch_related.return_value
        chain.get.side_effect = DNE
        result = handler.compute()
    assert result == []


def test_compute_skips_when_event_is_unknown_and_not_create_or_update() -> None:
    """An unmapped event (e.g. APPOINTMENT_CHECKED_IN) → no-op."""
    handler = _handler(event_name="APPOINTMENT_CHECKED_IN")
    with patch(
        "appointment_reminders.handlers.event_handler.load_config"
    ) as mock_load, patch(
        "appointment_reminders.handlers.event_handler.Appointment"
    ) as mock_appt_cls:
        mock_load.return_value = CampaignConfig()
        result = handler.compute()
    assert result == []
    mock_appt_cls.objects.select_related.assert_not_called()


# ---- compute() — campaign disabled ----

def test_compute_records_skipped_metadata_when_campaign_disabled() -> None:
    handler = _handler(event_name="APPOINTMENT_CANCELED")
    appt = _appointment()
    # Globally enabled so we get past the master-switch check, but per-note-type
    # explicitly opts out — that's the "disabled" path that records the metadata.
    config = CampaignConfig(
        cancellation_enabled=True,
        note_type_reminders={
            "nt-1": {"note_type_id": "nt-1", "cancellation_enabled": False},
        },
    )
    patient = MagicMock()
    patient.telecom.all.return_value = []

    class DNE(Exception):
        pass

    with patch(
        "appointment_reminders.handlers.event_handler.load_config",
        return_value=config,
    ), patch(
        "appointment_reminders.handlers.event_handler.Appointment"
    ) as mock_appt_cls, patch(
        "appointment_reminders.handlers.event_handler.Patient"
    ) as mock_patient_cls, patch(
        "appointment_reminders.handlers.event_handler.AppointmentsMetadata"
    ) as mock_meta:
        mock_appt_cls.DoesNotExist = DNE
        mock_patient_cls.DoesNotExist = DNE
        chain = mock_appt_cls.objects.select_related.return_value.prefetch_related.return_value
        chain.get.return_value = appt
        mock_patient_cls.objects.select_related.return_value.prefetch_related.return_value.get.return_value = patient
        mock_meta.return_value.upsert.return_value = MagicMock()
        result = handler.compute()
    assert len(result) == 1
    upsert_arg = mock_meta.return_value.upsert.call_args.kwargs.get("value")
    assert upsert_arg.startswith("skipped|campaign_disabled")


# ---- compute() — full delivery happy path ----

def test_compute_full_cancellation_dispatches_delivery() -> None:
    handler = _handler(event_name="APPOINTMENT_CANCELED")
    appt = _appointment()
    config = CampaignConfig(
        cancellation_enabled=True,
        cancellation_channels=["sms"],
        cancellation_sms_template="Your appt is cancelled",
        cancellation_email_template="Your appt is cancelled",
    )
    patient = MagicMock()
    patient.first_name = "Jane"
    patient.last_name = "Doe"
    patient.telecom.all.return_value = []

    class DNE(Exception):
        pass

    with patch(
        "appointment_reminders.handlers.event_handler.load_config",
        return_value=config,
    ), patch(
        "appointment_reminders.handlers.event_handler.Appointment"
    ) as mock_appt_cls, patch(
        "appointment_reminders.handlers.event_handler.Patient"
    ) as mock_patient_cls, patch(
        "appointment_reminders.handlers.event_handler.get_template_variables",
        return_value={"patient_first_name": "Jane"},
    ), patch(
        "appointment_reminders.handlers.event_handler.deliver_to_patient",
        return_value=([MagicMock()], [MagicMock(channel="sms", success=True, error=None)]),
    ) as mock_deliver, patch(
        "appointment_reminders.handlers.event_handler.log_delivery"
    ) as mock_log:
        mock_appt_cls.DoesNotExist = DNE
        mock_patient_cls.DoesNotExist = DNE
        chain = mock_appt_cls.objects.select_related.return_value.prefetch_related.return_value
        chain.get.return_value = appt
        mock_patient_cls.objects.select_related.return_value.prefetch_related.return_value.get.return_value = patient
        result = handler.compute()
    assert len(result) == 1
    mock_deliver.assert_called_once()
    mock_log.assert_called_once()


def test_compute_returns_empty_when_patient_not_found() -> None:
    handler = _handler(event_name="APPOINTMENT_CANCELED")
    appt = _appointment()
    config = CampaignConfig(
        cancellation_enabled=True,
        cancellation_channels=["sms"],
        cancellation_sms_template="x",
    )

    class DNE(Exception):
        pass

    with patch(
        "appointment_reminders.handlers.event_handler.load_config",
        return_value=config,
    ), patch(
        "appointment_reminders.handlers.event_handler.Appointment"
    ) as mock_appt_cls, patch(
        "appointment_reminders.handlers.event_handler.Patient"
    ) as mock_patient_cls:
        mock_appt_cls.DoesNotExist = DNE
        mock_patient_cls.DoesNotExist = DNE
        chain = mock_appt_cls.objects.select_related.return_value.prefetch_related.return_value
        chain.get.return_value = appt
        mock_patient_cls.objects.select_related.return_value.prefetch_related.return_value.get.side_effect = DNE
        result = handler.compute()
    assert result == []


# ---- post-visit campaign (APPOINTMENT_UPDATED with status exited) ----

class _FakeClaims:
    """In-memory stand-in for the SendClaim store: second claim of a key loses."""

    def __init__(self, preclaimed: set[tuple[str, str]] | None = None) -> None:
        self.claimed: set[tuple[str, str]] = set(preclaimed or ())
        self.released: list[tuple[str, str]] = []

    def already_claimed(self, scope: str, key: str) -> bool:
        return (scope, key) in self.claimed

    def claim(self, scope: str, key: str) -> bool:
        if (scope, key) in self.claimed:
            return False
        self.claimed.add((scope, key))
        return True

    def release(self, scope: str, key: str) -> None:
        self.claimed.discard((scope, key))
        self.released.append((scope, key))


def _postvisit_config(**overrides) -> CampaignConfig:
    values = {
        "postvisit_enabled": True,
        "postvisit_sms_template": "Hi {{patient_first_name}}, default copy",
    }
    values.update(overrides)
    return CampaignConfig(**values)


def _run_postvisit(
    config: CampaignConfig,
    status: str = "exited",
    hours_since_start: float = 2,
    business_line: str | None = None,
    claims: _FakeClaims | None = None,
    delivery_success: bool = True,
    deliver_error: Exception | None = None,
    log_error: Exception | None = None,
):
    handler = _handler(event_name="APPOINTMENT_UPDATED")
    appt = _appointment()
    appt.status = status
    appt.start_time = datetime.now(timezone.utc) - timedelta(hours=hours_since_start)
    patient = MagicMock()
    patient.telecom.all.return_value = []
    if business_line is None:
        patient.business_line = None
    else:
        patient.business_line.name = business_line
    claims = claims if claims is not None else _FakeClaims()

    class DNE(Exception):
        pass

    result_row = MagicMock(
        channel="sms",
        success=delivery_success,
        error=None if delivery_success else "twilio 500",
    )
    with patch(
        "appointment_reminders.handlers.event_handler.load_config",
        return_value=config,
    ), patch(
        "appointment_reminders.handlers.event_handler.Appointment"
    ) as mock_appt_cls, patch(
        "appointment_reminders.handlers.event_handler.Patient"
    ) as mock_patient_cls, patch(
        "appointment_reminders.handlers.event_handler.get_template_variables",
        return_value={"patient_first_name": "Jordan"},
    ), patch(
        "appointment_reminders.handlers.event_handler.deliver_to_patient",
        return_value=([MagicMock()], [result_row]),
        side_effect=deliver_error,
    ) as mock_deliver, patch(
        "appointment_reminders.handlers.event_handler.log_delivery",
        side_effect=log_error,
    ) as mock_log, patch(
        "appointment_reminders.handlers.event_handler.claim_store",
        return_value=claims,
    ), patch(
        "appointment_reminders.handlers.event_handler.AppointmentsMetadata"
    ) as mock_meta:
        mock_appt_cls.DoesNotExist = DNE
        mock_patient_cls.DoesNotExist = DNE
        chain = mock_appt_cls.objects.select_related.return_value.prefetch_related.return_value
        chain.get.return_value = appt
        mock_patient_cls.objects.select_related.return_value.prefetch_related.return_value.get.return_value = patient
        result = handler.compute()
    return result, mock_deliver, mock_log, claims, mock_meta


def test_postvisit_sends_once_when_appointment_exits() -> None:
    result, mock_deliver, mock_log, claims, _ = _run_postvisit(_postvisit_config())
    assert len(result) == 1
    mock_deliver.assert_called_once()
    args = mock_deliver.call_args.args
    assert args[1] == "Hi Jordan, default copy"
    assert args[3] == ["sms"]
    assert args[4] == "postvisit"
    assert ("postvisit", "appt-1") in claims.claimed
    assert mock_log.call_args.args[2] == "postvisit"


def test_postvisit_ignores_updates_that_are_not_exited() -> None:
    for status in ("unconfirmed", "confirmed", "arrived", "roomed", "cancelled", "noshowed"):
        result, mock_deliver, _, _, _ = _run_postvisit(_postvisit_config(), status=status)
        assert result == [], status
        mock_deliver.assert_not_called()


def test_postvisit_does_not_resend_on_a_later_update() -> None:
    claims = _FakeClaims(preclaimed={("postvisit", "appt-1")})
    result, mock_deliver, _, _, _ = _run_postvisit(_postvisit_config(), claims=claims)
    assert result == []
    mock_deliver.assert_not_called()


def test_postvisit_skips_visits_that_started_more_than_a_day_ago() -> None:
    """Old exited appointments get edited later (billing, notes); no text then."""
    result, mock_deliver, _, claims, _ = _run_postvisit(
        _postvisit_config(), hours_since_start=30,
    )
    assert result == []
    mock_deliver.assert_not_called()
    assert claims.claimed == set()


def test_postvisit_is_silent_when_campaign_is_off() -> None:
    """Off by default: no send, no claim, and no metadata row on every exited edit."""
    result, mock_deliver, _, claims, mock_meta = _run_postvisit(CampaignConfig())
    assert result == []
    mock_deliver.assert_not_called()
    mock_meta.assert_not_called()
    assert claims.claimed == set()


def test_postvisit_uses_business_line_override_template() -> None:
    config = _postvisit_config(
        business_line_overrides={
            "Specialty Pharmacy": {
                "postvisit_override": True,
                "postvisit_sms_template": "Hi {{patient_first_name}}, default copy\n\nPharmacy line",
            },
        },
    )
    _, mock_deliver, _, _, _ = _run_postvisit(config, business_line="Specialty Pharmacy")
    assert mock_deliver.call_args.args[1] == "Hi Jordan, default copy\n\nPharmacy line"

    _, mock_deliver, _, _, _ = _run_postvisit(config, business_line="Other Line")
    assert mock_deliver.call_args.args[1] == "Hi Jordan, default copy"


def test_postvisit_releases_claim_when_nothing_went_out() -> None:
    result, _, _, claims, _ = _run_postvisit(_postvisit_config(), delivery_success=False)
    assert ("postvisit", "appt-1") not in claims.claimed
    assert claims.released == [("postvisit", "appt-1")]



def test_postvisit_skips_checkout_of_a_visit_that_starts_tomorrow() -> None:
    """An early checkout of a future visit is not a finished visit; no text then."""
    result, mock_deliver, _, claims, _ = _run_postvisit(
        _postvisit_config(), hours_since_start=-20,
    )
    assert result == []
    mock_deliver.assert_not_called()
    assert claims.claimed == set()


def test_postvisit_sends_when_checkout_is_slightly_before_scheduled_start() -> None:
    """A visit seen a little early and checked out before its slot still gets the text."""
    result, mock_deliver, _, _, _ = _run_postvisit(
        _postvisit_config(), hours_since_start=-1,
    )
    assert len(result) == 1
    mock_deliver.assert_called_once()


def test_postvisit_releases_claim_when_delivery_raises() -> None:
    claims = _FakeClaims()
    with pytest.raises(RuntimeError, match="twilio down"):
        _run_postvisit(
            _postvisit_config(), claims=claims, deliver_error=RuntimeError("twilio down"),
        )
    assert ("postvisit", "appt-1") not in claims.claimed
    assert claims.released == [("postvisit", "appt-1")]


def test_postvisit_releases_claim_when_logging_raises() -> None:
    claims = _FakeClaims()
    with pytest.raises(RuntimeError, match="history write failed"):
        _run_postvisit(
            _postvisit_config(), claims=claims, log_error=RuntimeError("history write failed"),
        )
    assert ("postvisit", "appt-1") not in claims.claimed
    assert claims.released == [("postvisit", "appt-1")]

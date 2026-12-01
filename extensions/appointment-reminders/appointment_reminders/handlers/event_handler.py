"""Event handler for appointment notification events."""
from datetime import datetime, timedelta, timezone

from canvas_sdk.effects import Effect
from canvas_sdk.effects.appointments_metadata import AppointmentsMetadata
from canvas_sdk.events import EventType
from canvas_sdk.handlers.base import BaseHandler
from canvas_sdk.v1.data.appointment import Appointment, AppointmentProgressStatus
from canvas_sdk.v1.data.patient import Patient
from logger import log

from appointment_reminders.handlers.reminder_scheduler import _send_should_be_retried
from appointment_reminders.services.business_line import (
    get_business_line_from_number,
    get_business_line_name,
)
from appointment_reminders.services.claims import POSTVISIT, claim_store
from appointment_reminders.services.config import get_effective_campaign_config, load_config
from appointment_reminders.services.delivery import deliver_to_patient
from appointment_reminders.services.history import log_delivery
from appointment_reminders.services.templates import get_template_variables, render_template


# Map event types to campaign types
_EVENT_TO_CAMPAIGN = {
    EventType.Name(EventType.APPOINTMENT_CREATED): "confirmation",
    EventType.Name(EventType.APPOINTMENT_CANCELED): "cancellation",
    EventType.Name(EventType.APPOINTMENT_NO_SHOWED): "noshow",
}

# The SDK has no checked-out event, so the post-visit campaign fires on the
# APPOINTMENT_UPDATED that carries status "exited". Exited appointments keep
# getting edited long after the visit (billing, notes, corrections), so only a
# visit that started within this window gets the message. The window also sits
# well inside the SendClaim retention, so a claim is always still on file for
# any update that could pass this check.
_POSTVISIT_WINDOW = timedelta(hours=24)
# A visit seen a little ahead of its slot can be checked out before its
# scheduled start. Anything further out (an early checkout of a later visit)
# is not a finished visit and gets nothing.
_POSTVISIT_EARLY_TOLERANCE = timedelta(hours=2)


def _is_recent_visit(appointment: Appointment) -> bool:
    """Whether the appointment started in the last 24 hours, or starts within 2 hours."""
    start = appointment.start_time
    if start is None:
        return False
    now = datetime.now(timezone.utc)
    return now - _POSTVISIT_WINDOW <= start <= now + _POSTVISIT_EARLY_TOLERANCE


class AppointmentEventHandler(BaseHandler):
    """Handle appointment events for instant patient notifications."""

    RESPONDS_TO = [
        EventType.Name(EventType.APPOINTMENT_CREATED),
        EventType.Name(EventType.APPOINTMENT_UPDATED),
        EventType.Name(EventType.APPOINTMENT_CANCELED),
        EventType.Name(EventType.APPOINTMENT_NO_SHOWED),
    ]

    def compute(self) -> list[Effect]:
        """Send appropriate notification based on event type."""
        event_type = self.event.name
        appointment_id = self.event.target.id

        patient_id = self.event.context.get("patient", {}).get("id")

        if not patient_id:
            log.warning(
                f"[notify] No patient ID in context for appointment {appointment_id}"
            )
            return []

        config = load_config()

        effects: list[Effect] = []

        is_create_or_update = event_type in (
            EventType.Name(EventType.APPOINTMENT_CREATED),
            EventType.Name(EventType.APPOINTMENT_UPDATED),
        )
        campaign_type = _EVENT_TO_CAMPAIGN.get(event_type)

        # Skip the appointment fetch entirely when neither branch needs it
        if not is_create_or_update and not campaign_type:
            return effects

        try:
            appointment = (
                Appointment.objects.select_related(
                    "note_type", "patient", "provider", "location"
                )
                .prefetch_related(
                    "provider__roles", "location__addresses", "location__telecom"
                )
                .get(id=appointment_id)
            )
        except Appointment.DoesNotExist:
            log.warning(f"[notify] Appointment {appointment_id} not found")
            return effects

        is_postvisit = (
            not campaign_type
            and event_type == EventType.Name(EventType.APPOINTMENT_UPDATED)
            and appointment.status == AppointmentProgressStatus.EXITED
        )
        if is_postvisit:
            # Every edit to an exited appointment lands here, so the off and
            # already-sent cases return quietly rather than writing metadata.
            if not config.postvisit_enabled or not _is_recent_visit(appointment):
                return effects
            if claim_store().already_claimed(POSTVISIT, str(appointment_id)):
                return effects
            campaign_type = "postvisit"

        if not campaign_type:
            return effects

        try:
            patient = (
                Patient.objects.select_related("business_line")
                # Both are read by the timezone resolver, which renders the
                # appointment time in the patient's own zone rather than the
                # clinic's: `settings` carries the chart's chosen scheduling
                # timezone, `addresses` the fallback when none is set.
                .prefetch_related("telecom", "addresses", "settings")
                .get(id=patient_id)
            )
        except Patient.DoesNotExist:
            log.error(f"[notify] Patient {patient_id} not found")
            return effects

        note_type_id = str(appointment.note_type.id) if appointment.note_type else None
        business_line = get_business_line_name(patient)

        enabled, channels, sms_template, email_template, *_ = (
            get_effective_campaign_config(
                config, note_type_id, campaign_type, business_line=business_line
            )
        )

        if not enabled:
            if is_postvisit:
                return effects
            meta = AppointmentsMetadata(
                appointment_id=str(appointment_id), key=f"notify:{campaign_type}"
            )
            effects.append(meta.upsert(value=f"skipped|campaign_disabled|note_type={note_type_id}"))
            return effects

        variables = get_template_variables(
            patient, appointment, config.reminder_timezone, config=config
        )
        sms_content = render_template(sms_template, variables)
        email_content = render_template(email_template, variables)

        claims = claim_store()
        if is_postvisit and not claims.claim(POSTVISIT, str(appointment_id)):
            return effects

        log.info(f"[notify] Sending {campaign_type} for appointment {appointment_id}")
        try:
            delivery_effects, results = deliver_to_patient(
                patient,
                sms_content,
                email_content,
                channels,
                campaign_type,
                self.secrets,
                str(appointment_id),
                from_number=get_business_line_from_number(config, business_line),
                config=config,
            )
            effects.extend(delivery_effects)

            log_delivery(
                str(appointment_id), str(patient_id), campaign_type, results,
                sms_content=sms_content, email_content=email_content,
                patient=patient,
            )
        except Exception:
            # A held claim would block the next exited edit, the only retry, so
            # a failed send or log gives it back before the error propagates.
            if is_postvisit:
                claims.release(POSTVISIT, str(appointment_id))
            raise

        # A later edit of the same exited appointment is the only retry, so a
        # send where nothing went out gives its claim back for that edit.
        if is_postvisit and _send_should_be_retried(results):
            claims.release(POSTVISIT, str(appointment_id))

        return effects

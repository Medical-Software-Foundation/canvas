"""Adds held-back templates and runs held-back rules as booked visits come into range.

A template or rule can wait until ``apply_days_before`` days before a booked
visit (see ``timing.py``). Every hour this task looks for visits that have come
within that range and haven't had it yet:

- **Templates:** visits of a note type whose template waits, on notes with no
  template applied yet (no marker, or ``NO_TEMPLATE``).
- **Rules:** visits for each waiting rule that is checked at booking, on notes
  the task hasn't run that rule on yet. Running it leaves a
  ``charting_tools:scheduled:<rule id>`` note marker, whether or not the rule's
  conditions held, so it isn't checked again here. Later changes on the note
  (metadata, questionnaires, diagnoses) still re-check it as usual.

Only a note's latest appointment counts, only while the note is open, and at
most MAX_NOTES_PER_RUN notes are handled per run, soonest visit first; the rest
wait for the next run.
"""

from datetime import timedelta
from typing import Any

from canvas_sdk.effects import Effect
from canvas_sdk.effects.note import Note as NoteEffect
from canvas_sdk.handlers.cron_task import CronTask
from canvas_sdk.v1.data.appointment import Appointment, AppointmentProgressStatus
from canvas_sdk.v1.data.note import NoteMetadata
from logger import log

from charting_tools.handlers.rule_engine import NOTE_BODY_THROUGH_NOTE, RULE_MARKER_PREFIX, RuleEngine
from charting_tools.insertion import APPLIED_METADATA_KEY, NO_TEMPLATE, auto_apply
from charting_tools.kinds import NON_TEMPLATE_KINDS, RULE, kind_of
from charting_tools.models.note_template import NoteTemplate
from charting_tools.note_states import note_is_open
from charting_tools.rules import CREATED, watched_commands
from charting_tools.timing import days_before, now_utc
from charting_tools.visit_change import switch_template

SCHEDULED_MARKER_PREFIX = "charting_tools:scheduled:"
MAX_NOTES_PER_RUN = 25
# Candidates read per template or rule per run, to fill MAX_NOTES_PER_RUN past
# any that turn out not to be open.
SCAN_LIMIT = 100
SKIPPED_STATUSES = (AppointmentProgressStatus.CANCELLED, AppointmentProgressStatus.NOSHOWED)


def _upcoming(now: Any, days: int) -> Any:
    """Live appointments starting from now through ``days`` days ahead, soonest first."""
    return (
        Appointment.objects.select_related("note", "note__patient", "note_type")
        .defer(*NOTE_BODY_THROUGH_NOTE)
        .filter(
            start_time__gt=now,
            start_time__lte=now + timedelta(days=days),
            entered_in_error__isnull=True,
            note__isnull=False,
            # Not one a reschedule replaced.
            appointment_rescheduled_to__isnull=True,
        )
        .exclude(status__in=SKIPPED_STATUSES)
        .order_by("start_time", "dbid")
    )


def _is_latest(appointment: Any) -> bool:
    """Whether this is its note's latest appointment (a reschedule leaves the old one)."""
    latest = (
        Appointment.objects.filter(note_id=appointment.note.dbid, entered_in_error__isnull=True)
        .order_by("-dbid")
        .values_list("id", flat=True)
        .first()
    )
    return str(latest) == str(appointment.id)


class ScheduledApply(CronTask):
    """Hourly: add waiting templates and run waiting rules on visits now in range."""

    SCHEDULE = "20 * * * *"

    def execute(self) -> list[Effect]:
        """Handle up to MAX_NOTES_PER_RUN notes whose visits have come into range."""
        waiting = [
            row
            for row in NoteTemplate.objects.filter(active=True, apply_days_before__isnull=False).order_by("name")
            if days_before(row) is not None
        ]
        templates = [row for row in waiting if row.kind not in NON_TEMPLATE_KINDS and row.note_types]
        rules = [row for row in waiting if kind_of(row) == RULE and CREATED in watched_commands(row.rule or {})]
        if not templates and not rules:
            return []

        now = now_utc()
        effects: list[Effect] = []
        handled: set[int] = set()
        for template in templates:
            effects.extend(self._apply_template(template, now, handled))
        notes_rules: dict[int, tuple[Any, list[Any]]] = {}
        for rule in rules:
            for appointment in self._rule_visits(rule, now, handled | set(notes_rules)):
                note = appointment.note
                notes_rules.setdefault(note.dbid, (note, []))[1].append(rule)
        if notes_rules:
            engine = RuleEngine(event=self.event, secrets=self.secrets, environment=self.environment)
            for note, due_rules in notes_rules.values():
                effects.extend(engine.evaluate_notes([note], due_rules, CREATED))
                effects.extend(
                    NoteEffect(instance_id=str(note.id)).upsert_metadata(
                        key=f"{SCHEDULED_MARKER_PREFIX}{rule.template_id}", value="1"
                    )
                    for rule in due_rules
                )
        if handled or notes_rules:
            log.info(
                f"Scheduled run: templates on {len(handled)} note(s), rules on {len(notes_rules)} note(s)"
            )
        return effects

    def _room(self, handled: set[int]) -> int:
        return MAX_NOTES_PER_RUN - len(handled)

    def _apply_template(self, template: Any, now: Any, handled: set[int]) -> list[Effect]:
        """Add one waiting template to the visits of its note types that are now in range."""
        if self._room(handled) <= 0:
            return []
        identifiers = [str(nt.get("unique_identifier")) for nt in template.note_types if nt.get("unique_identifier")]
        applied = NoteMetadata.objects.filter(key=APPLIED_METADATA_KEY).exclude(value=NO_TEMPLATE)
        candidates = (
            _upcoming(now, days_before(template) or 0)
            .filter(note_type__unique_identifier__in=identifiers)
            .exclude(note_id__in=applied.values("note_id"))
            .exclude(note_id__in=handled)
        )
        effects: list[Effect] = []
        for appointment in candidates[:SCAN_LIMIT]:
            if self._room(handled) <= 0:
                break
            note = appointment.note
            if not _is_latest(appointment) or not note_is_open(note.dbid):
                continue
            handled.add(note.dbid)
            identifier = str(appointment.note_type.unique_identifier)
            marker = NoteMetadata.objects.filter(note_id=note.dbid, key=APPLIED_METADATA_KEY).first()
            if marker is None:
                effects.extend(auto_apply(note, identifier, self.secrets, visit_start=appointment.start_time))
            else:
                effects.extend(switch_template(note, identifier, self.secrets, visit_start=appointment.start_time))
        return effects

    def _rule_visits(self, rule: Any, now: Any, taken: set[int]) -> list[Any]:
        """Visits now in range for a waiting rule that this task hasn't run it on."""
        room = MAX_NOTES_PER_RUN - len(taken)
        if room <= 0:
            return []
        done = NoteMetadata.objects.filter(
            key__in=[f"{SCHEDULED_MARKER_PREFIX}{rule.template_id}", f"{RULE_MARKER_PREFIX}{rule.template_id}"]
        )
        candidates = (
            _upcoming(now, days_before(rule) or 0)
            .exclude(note_id__in=done.values("note_id"))
            .exclude(note_id__in=taken)
        )
        visits: list[Any] = []
        for appointment in candidates[:SCAN_LIMIT]:
            if len(visits) >= room:
                break
            if _is_latest(appointment) and note_is_open(appointment.note.dbid):
                visits.append(appointment)
        return visits

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from canvas_generated.messages.effects_pb2 import EffectType
from canvas_sdk.events import EventType
from canvas_sdk.v1.data.appointment import AppointmentProgressStatus

from charting_tools.handlers.scheduled_apply import (
    MAX_NOTES_PER_RUN,
    SCHEDULED_MARKER_PREFIX,
    ScheduledApply,
    _is_latest,
    _upcoming,
)
from charting_tools.insertion import NO_TEMPLATE
from charting_tools.rules import CREATED
from tests.conftest import make_template, payload

SA = "charting_tools.handlers.scheduled_apply"
NOW = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
OFFICE = {"unique_identifier": "type-office", "name": "Office visit"}


class FakeQuery(list):
    """Stands in for an appointment queryset: it records filters and applies note exclusions."""

    def __init__(self, rows: list, calls: list | None = None) -> None:
        super().__init__(rows)
        self.calls: list[tuple[str, dict]] = [] if calls is None else calls

    def filter(self, **kwargs: Any) -> "FakeQuery":
        self.calls.append(("filter", kwargs))
        return self

    def exclude(self, **kwargs: Any) -> "FakeQuery":
        self.calls.append(("exclude", kwargs))
        notes = kwargs.get("note_id__in")
        if isinstance(notes, set):
            return FakeQuery([v for v in self if v.note.dbid not in notes], self.calls)
        return self


def _visit(dbid: int, days_out: float = 3) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"appt{dbid}",
        note=SimpleNamespace(id=f"{dbid:032x}", dbid=dbid, patient_id=1),
        note_type=SimpleNamespace(unique_identifier="type-office"),
        start_time=NOW + timedelta(days=days_out),
    )


def _template(**overrides: Any) -> SimpleNamespace:
    return make_template(template_id="office", note_types=[OFFICE], apply_days_before=7, **overrides)


def _rule(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "template_id": "r1",
        "kind": "rule",
        "apply_days_before": 14,
        "rule": {"conditions": [{"type": "note_type", "note_types": [OFFICE]}]},
    }
    fields.update(overrides)
    return make_template(**fields)


@pytest.fixture
def env(mocker: MagicMock) -> SimpleNamespace:
    rows: list = []
    mocker.patch(f"{SA}.NoteTemplate.objects.filter").return_value.order_by.return_value = rows
    mocker.patch(f"{SA}.now_utc", return_value=NOW)
    visits: dict[str, FakeQuery] = {}
    upcoming = mocker.patch(f"{SA}._upcoming", side_effect=lambda now, days: visits["query"])
    latest = mocker.patch(f"{SA}._is_latest", return_value=True)
    is_open = mocker.patch(f"{SA}.note_is_open", return_value=True)
    marker = mocker.patch(f"{SA}.NoteMetadata.objects.filter")
    marker.return_value.first.return_value = None
    auto_apply = mocker.patch(
        f"{SA}.auto_apply", side_effect=lambda note, identifier, secrets, visit_start=None: [f"applied:{note.dbid}"]
    )
    switch = mocker.patch(
        f"{SA}.switch_template", side_effect=lambda note, identifier, secrets, visit_start=None: [f"switched:{note.dbid}"]
    )
    engine = mocker.patch(f"{SA}.RuleEngine")
    engine.return_value.evaluate_notes.side_effect = lambda notes, rules, changed: [f"rules:{notes[0].dbid}"]
    mocker.patch("canvas_sdk.effects.note_metadata.base.Note.objects.filter").return_value.exists.return_value = True
    return SimpleNamespace(rows=rows, visits=visits, upcoming=upcoming, latest=latest, is_open=is_open,
                           marker=marker, auto_apply=auto_apply, switch=switch, engine=engine)


def _run() -> list:
    event = SimpleNamespace(type=EventType.CRON, name="CRON", context={}, target=SimpleNamespace(id="2026-11-02T15:20:00Z"))
    return ScheduledApply(event=event, secrets={}, environment={}).execute()


def test_runs_twenty_past_every_hour() -> None:
    assert ScheduledApply.SCHEDULE == "20 * * * *"


def test_nothing_waiting_reads_no_visits(env: SimpleNamespace) -> None:
    env.rows.append(make_template(note_types=[OFFICE]))  # acts at booking
    assert _run() == []
    env.upcoming.assert_not_called()


def test_waiting_template_is_added_to_visits_now_in_range(env: SimpleNamespace) -> None:
    env.rows.append(_template())
    first, second = _visit(1), _visit(2, days_out=6)
    env.visits["query"] = FakeQuery([first, second])
    assert _run() == ["applied:1", "applied:2"]
    env.upcoming.assert_called_once_with(NOW, 7)
    assert ("filter", {"note_type__unique_identifier__in": ["type-office"]}) in env.visits["query"].calls
    assert [c.kwargs["visit_start"] for c in env.auto_apply.call_args_list] == [first.start_time, second.start_time]


def test_note_marked_with_no_template_is_switched(env: SimpleNamespace) -> None:
    env.rows.append(_template())
    env.visits["query"] = FakeQuery([_visit(1)])
    env.marker.return_value.first.return_value = SimpleNamespace(value=NO_TEMPLATE)
    assert _run() == ["switched:1"]
    env.auto_apply.assert_not_called()


def test_replaced_visits_and_closed_notes_are_skipped(env: SimpleNamespace) -> None:
    env.rows.append(_template())
    env.visits["query"] = FakeQuery([_visit(1), _visit(2), _visit(3)])
    env.latest.side_effect = lambda appointment: appointment.note.dbid != 1
    env.is_open.side_effect = lambda dbid: dbid != 2
    assert _run() == ["applied:3"]


def test_at_most_max_notes_per_run(env: SimpleNamespace) -> None:
    env.rows.append(_template())
    env.visits["query"] = FakeQuery([_visit(n) for n in range(1, MAX_NOTES_PER_RUN + 6)])
    assert len(_run()) == MAX_NOTES_PER_RUN


def test_waiting_rule_runs_on_each_visit_and_leaves_a_marker(env: SimpleNamespace) -> None:
    rule = _rule()
    env.rows.append(rule)
    visit = _visit(1, days_out=10)
    env.visits["query"] = FakeQuery([visit])
    effects = _run()
    assert effects[0] == "rules:1"
    env.engine.return_value.evaluate_notes.assert_called_once_with([visit.note], [rule], CREATED)
    assert effects[1].type == EffectType.UPSERT_NOTE_METADATA
    data = payload(effects[1])["data"]
    assert (data["key"], data["value"]) == (f"{SCHEDULED_MARKER_PREFIX}r1", "1")
    env.upcoming.assert_called_once_with(NOW, 14)


def test_rules_checked_only_while_charting_are_left_to_their_events(env: SimpleNamespace) -> None:
    phq2 = {"code_system": "LOINC", "code": "55757-9", "schema_key": "questionnaire"}
    env.rows.append(_rule(rule={"conditions": [{"type": "score", "questionnaire": phq2, "op": ">=", "value": 3}]}))
    assert _run() == []
    env.upcoming.assert_not_called()


def test_a_note_given_a_template_this_run_waits_for_its_rules(env: SimpleNamespace) -> None:
    env.rows.extend([_template(), _rule()])
    env.visits["query"] = FakeQuery([_visit(1)])
    # The rule runs on that note in a later run.
    assert _run() == ["applied:1"]
    env.engine.return_value.evaluate_notes.assert_not_called()


def test_upcoming_reads_live_booked_visits_soonest_first(mocker: MagicMock) -> None:
    chain = mocker.patch(f"{SA}.Appointment.objects.select_related").return_value.defer.return_value
    _upcoming(NOW, 7)
    chain.filter.assert_called_once_with(
        start_time__gt=NOW,
        start_time__lte=NOW + timedelta(days=7),
        entered_in_error__isnull=True,
        note__isnull=False,
        appointment_rescheduled_to__isnull=True,
    )
    chain.filter.return_value.exclude.assert_called_once_with(
        status__in=(AppointmentProgressStatus.CANCELLED, AppointmentProgressStatus.NOSHOWED)
    )
    chain.filter.return_value.exclude.return_value.order_by.assert_called_once_with("start_time", "dbid")


def test_only_a_notes_latest_appointment_counts(mocker: MagicMock) -> None:
    query = mocker.patch(f"{SA}.Appointment.objects.filter")
    query.return_value.order_by.return_value.values_list.return_value.first.return_value = "appt2"
    assert _is_latest(SimpleNamespace(id="appt2", note=SimpleNamespace(dbid=5)))
    assert not _is_latest(SimpleNamespace(id="appt1", note=SimpleNamespace(dbid=5)))
    query.assert_called_with(note_id=5, entered_in_error__isnull=True)

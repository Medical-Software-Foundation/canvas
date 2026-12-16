"""Since Last Visit against real SDK models, from the queries to the endpoint reply.

Mocked models accept any attribute name, so they cannot notice a field the SDK does
not have. These tests write real rows instead.
"""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from canvas_sdk.test_utils.factories import (
    CanvasUserFactory,
    LabReportFactory,
    LabValueCodingFactory,
    LabValueFactory,
    NoteFactory,
    NoteTypeFactory,
    PatientFactory,
    StaffFactory,
)
from canvas_sdk.v1.data.appointment import Appointment
from canvas_sdk.v1.data.command import Command
from canvas_sdk.v1.data.condition import Condition, ConditionCoding
from canvas_sdk.v1.data.medication import Medication, MedicationCoding
from canvas_sdk.v1.data.medication_statement import MedicationStatement
from canvas_sdk.v1.data.prescription import Prescription
from canvas_sdk.v1.data.stop_medication_event import StopMedicationEvent
from canvas_sdk.v1.data.task import Task, TaskStatus
from django.db import connection

from visit_summaries.helpers.note_queries import (
    build_interim_context_for_llm,
    get_interim_activity,
    get_interim_end,
    has_interim_activity,
)
from visit_summaries.protocols.summary_api import SummaryGenerateApi

PRIOR_VISIT = datetime(2025, 1, 1, 15, 0, tzinfo=timezone.utc)
BETWEEN = datetime(2025, 1, 10, 15, 0, tzinfo=timezone.utc)
CURRENT_VISIT = datetime(2025, 1, 15, 15, 0, tzinfo=timezone.utc)
OUTSIDE = datetime(2020, 1, 1, 15, 0, tzinfo=timezone.utc)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _condition_created_column(db):
    """Add the created column that exists in Canvas but not on the SDK model."""
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE canvas_sdk_data_api_condition_001 ADD COLUMN created datetime")


def _add_medication(patient, name, start=OUTSIDE, end=OUTSIDE, **fields):
    medication = Medication.objects.create(
        patient=patient,
        deleted=False,
        status="active",
        start_date=start,
        end_date=end,
        clinical_quantity_description="tablet",
        erx_quantity=30,
        **fields,
    )
    if name:
        MedicationCoding.objects.create(medication=medication, display=name, system="fdb")
    return medication


def _add_condition(patient, name, code, onset=OUTSIDE, resolved=OUTSIDE, **fields):
    condition = Condition.objects.create(
        patient=patient,
        deleted=False,
        surgical=False,
        clinical_status="active",
        onset_date=onset.date(),
        resolution_date=resolved.date(),
        **fields,
    )
    ConditionCoding.objects.create(condition=condition, display=name, code=code, system="ICD-10")
    return condition


def _add_appointment(patient, start, **fields):
    return Appointment.objects.create(
        patient=patient,
        start_time=start,
        duration_minutes=20,
        telehealth_instructions_sent=False,
        status="confirmed",
        **fields,
    )


def _prior_note(patient):
    return NoteFactory.create(patient=patient, datetime_of_service=PRIOR_VISIT)


def _add_command(note, schema_key, data=None, anchor_type="", anchor=0):
    Command.objects.create(
        note=note,
        patient=note.patient,
        schema_key=schema_key,
        data=data or {},
        state="committed",
        anchor_object_type=anchor_type,
        anchor_object_dbid=anchor,
    )


@pytest.fixture
def patient():
    """A patient with one of everything between two visits."""
    patient = PatientFactory.create()

    report = LabReportFactory.create(patient=patient, date_performed=BETWEEN)
    value = LabValueFactory.create(
        report=report, value="7.2", units="%", reference_range="4.0-5.6", abnormal_flag="H"
    )
    LabValueCodingFactory.create(value=value, name="Hemoglobin A1c", code="4548-4")

    _add_medication(patient, "Metformin 500 mg tablet", start=BETWEEN)
    _add_medication(patient, "Lisinopril 10 mg tablet", end=BETWEEN)
    _add_condition(patient, "Type 2 diabetes mellitus", "E119", onset=BETWEEN)
    _add_condition(patient, "Acute bronchitis", "J209", resolved=BETWEEN)

    task = Task.objects.create(
        patient=patient, title="Schedule eye exam", status=TaskStatus.COMPLETED
    )
    Task.objects.filter(pk=task.pk).update(modified=BETWEEN)

    _add_appointment(patient, PRIOR_VISIT)
    _add_appointment(
        patient,
        BETWEEN,
        note_type=NoteTypeFactory.create(name="Telehealth"),
        provider=StaffFactory.create(first_name="Sarah", last_name="Smith"),
    )
    _add_appointment(patient, CURRENT_VISIT)
    return patient


def test_activity_holds_what_happened_between_the_visits(patient):
    assert get_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT) == {
        "lab_reports": [
            {
                "name": "Hemoglobin A1c",
                "value": "7.2",
                "units": "%",
                "reference_range": "4.0-5.6",
                "flag": "H",
                "date": "Jan 10, 2025",
            }
        ],
        "medication_changes": {
            "new": ["Metformin 500 mg tablet (started Jan 10, 2025)"],
            "stopped": ["Lisinopril 10 mg tablet (stopped Jan 10, 2025)"],
        },
        "condition_changes": {
            "new": ["Type 2 diabetes mellitus (E119)"],
            "resolved": ["Acute bronchitis (J209)"],
        },
        "completed_tasks": ["Schedule eye exam"],
        # The two visits have appointments of their own and must not be listed.
        "other_encounters": ["Telehealth with Sarah Smith on Jan 10, 2025 [confirmed]"],
    }


def test_activity_is_empty_for_a_quiet_period():
    patient = PatientFactory.create()
    activity = get_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)
    context = build_interim_context_for_llm(activity, PRIOR_VISIT, CURRENT_VISIT)
    assert "(14 days)" in context
    assert context.count("None in this period") == 5


def test_activity_skips_records_entered_in_error():
    patient = PatientFactory.create()
    user = CanvasUserFactory.create()
    _add_medication(patient, "Wrong drug", start=BETWEEN, entered_in_error=user)
    _add_condition(patient, "Wrong diagnosis", "X00", onset=BETWEEN, entered_in_error=user)
    _add_appointment(patient, BETWEEN, entered_in_error=user)

    activity = get_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)

    assert activity["medication_changes"] == {"new": [], "stopped": []}
    assert activity["condition_changes"] == {"new": [], "resolved": []}
    assert activity["other_encounters"] == []
    assert not has_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)


def test_medication_without_a_coding_falls_back_to_the_quantity():
    patient = PatientFactory.create()
    _add_medication(patient, "", start=BETWEEN)
    activity = get_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)
    assert activity["medication_changes"]["new"] == ["tablet (started Jan 10, 2025)"]


def test_condition_prefers_the_icd_10_coding():
    patient = PatientFactory.create()
    _add_condition(patient, "Diabetes mellitus type 2", "44054006", onset=BETWEEN)
    condition = Condition.objects.get(patient=patient)
    ConditionCoding.objects.update(system="http://snomed.info/sct")
    ConditionCoding.objects.create(
        condition=condition, display="Type 2 diabetes mellitus", code="E119", system="ICD-10"
    )
    activity = get_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)
    assert activity["condition_changes"]["new"] == ["Type 2 diabetes mellitus (E119)"]


def test_same_day_results_before_the_visit_are_included():
    patient = PatientFactory.create()
    morning = CURRENT_VISIT.replace(hour=9)
    report = LabReportFactory.create(patient=patient, date_performed=morning)
    LabValueFactory.create(report=report, value="5.1")
    _add_medication(patient, "Aspirin 81 mg tablet", start=morning)
    activity = get_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)
    assert [lab["value"] for lab in activity["lab_reports"]] == ["5.1"]
    assert activity["medication_changes"]["new"] == [
        "Aspirin 81 mg tablet (started Jan 15, 2025)"
    ]
    assert has_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)


def test_changes_made_by_the_prior_visit_are_not_interim():
    """The prior visit saves its changes after it starts, so they fall inside the dates."""
    patient = PatientFactory.create()
    note = _prior_note(patient)
    during = PRIOR_VISIT.replace(minute=20)
    author = {"patient": patient, "note": note}

    diagnosed = _add_condition(patient, "Hypertension", "I10", onset=during)
    _add_command(note, "diagnose", anchor_type="condition", anchor=diagnosed.dbid)
    resolved = _add_condition(patient, "Bronchitis", "J209", resolved=during)
    _add_command(note, "resolveCondition", {"condition": {"value": resolved.dbid, "text": "x"}})
    prescribed = _add_medication(patient, "Losartan", start=during)
    Prescription.objects.create(medication=prescribed, duration_in_days=30, **author)
    stated = _add_medication(patient, "Aspirin", start=during)
    MedicationStatement.objects.create(medication=stated, **author)
    stopped = _add_medication(patient, "Lisinopril", end=during)
    StopMedicationEvent.objects.create(medication=stopped, **author)
    # Links without a medication must not hide everything else.
    StopMedicationEvent.objects.create(medication=None, **author)

    assert not has_interim_activity(patient.id, note, CURRENT_VISIT)

    # The same records count once something happens to them after the visit.
    Medication.objects.filter(pk=prescribed.pk).update(end_date=BETWEEN)
    Condition.objects.filter(pk=diagnosed.pk).update(resolution_date=BETWEEN.date())
    activity = get_interim_activity(patient.id, note, CURRENT_VISIT)
    assert activity["medication_changes"] == {
        "new": [],
        "stopped": ["Losartan (stopped Jan 10, 2025)"],
    }
    assert activity["condition_changes"] == {"new": [], "resolved": ["Hypertension (I10)"]}


def test_interim_ends_when_the_current_visit_starts():
    note = NoteFactory.create(datetime_of_service=CURRENT_VISIT)
    assert get_interim_end(note.dbid) == CURRENT_VISIT
    assert get_interim_end(None) > CURRENT_VISIT


@pytest.mark.parametrize("kind", ["lab", "started", "stopped", "new", "resolved", "task", "visit"])
def test_any_kind_of_activity_shows_the_tab(kind):
    patient = PatientFactory.create()
    if kind == "lab":
        LabReportFactory.create(patient=patient, date_performed=BETWEEN)
    elif kind == "started":
        _add_medication(patient, "Aspirin", start=BETWEEN)
    elif kind == "stopped":
        _add_medication(patient, "Aspirin", end=BETWEEN)
    elif kind == "new":
        _add_condition(patient, "Hypertension", "I10", onset=BETWEEN)
    elif kind == "resolved":
        _add_condition(patient, "Hypertension", "I10", resolved=BETWEEN)
    elif kind == "task":
        Task.objects.create(patient=patient, title="Call", status=TaskStatus.COMPLETED)
        Task.objects.update(modified=BETWEEN)
    else:
        _add_appointment(patient, BETWEEN)
    assert has_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)


def test_prior_visit_alone_is_not_interim_activity():
    patient = PatientFactory.create()
    _add_appointment(patient, PRIOR_VISIT)
    assert not has_interim_activity(patient.id, _prior_note(patient), CURRENT_VISIT)


@pytest.mark.parametrize("provider", ["anthropic", "mock"])
def test_endpoint_shows_the_activity_in_the_tab(patient, provider):
    """The tab lists chart data with a real provider and in mock mode alike."""
    prior = NoteFactory.create(patient=patient, datetime_of_service=PRIOR_VISIT)
    current = NoteFactory.create(patient=patient, datetime_of_service=CURRENT_VISIT)
    handler = SummaryGenerateApi.__new__(SummaryGenerateApi)
    handler.request = MagicMock()
    handler.request.query_params = {"patient_id": patient.id, "note_id": current.dbid}
    handler.secrets = {"LLM_PROVIDER": provider, "LLM_API_KEY": "key"}
    client = MagicMock()
    client.attempt_requests.return_value = [
        MagicMock(code=200, response='{"lab_interpretation": "HbA1c is above range."}')
    ]

    with (
        patch(
            "visit_summaries.protocols.summary_api.get_most_recent_locked_note", return_value=prior
        ),
        patch("visit_summaries.helpers.llm_service._build_client", return_value=client),
    ):
        reply = json.loads(handler.generate_since_last_visit()[0].content)

    for text in (
        "<strong>Hemoglobin A1c</strong>: 7.2 %",
        "<strong>NEW:</strong> Metformin 500 mg tablet",
        "<strong>STOPPED:</strong> Lisinopril 10 mg tablet",
        "<strong>NEW:</strong> Type 2 diabetes mellitus",
        "<strong>RESOLVED:</strong> Acute bronchitis",
        "Schedule eye exam",
        "Telehealth with Sarah Smith",
    ):
        assert text in reply["html"]
    assert "No lab results" not in reply["html"]
    assert ("Mock data" in reply["html"]) is (provider == "mock")
    if provider == "anthropic":
        assert "HbA1c is above range." in reply["html"]
        assert "Hemoglobin A1c: 7.2 %" in client.set_user_prompt.call_args[0][0][0]

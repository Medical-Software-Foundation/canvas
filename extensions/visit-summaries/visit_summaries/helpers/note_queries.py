"""Data query helpers for visit-summaries plugin."""
from __future__ import annotations

from typing import Any

import arrow

from canvas_sdk.v1.data.appointment import Appointment
from canvas_sdk.v1.data.condition import Condition
from canvas_sdk.v1.data.lab import LabReport
from canvas_sdk.v1.data.medication import Medication
from canvas_sdk.v1.data.note import Note, NoteStates
from canvas_sdk.v1.data.task import Task, TaskStatus


LOCKED_STATES = {
    NoteStates.LOCKED,
    NoteStates.RELOCKED,
    NoteStates.SIGNED,
    NoteStates.DISCHARGED,
}

# Canvas stores datetime_of_service as a timezone-aware datetime in most
# configurations. When it arrives as a naive datetime (no tzinfo), we assume
# US Eastern. This fallback prevents dates from shifting forward by one day
# for US-timezone users.
_FALLBACK_TZ = "America/New_York"


def format_service_date(dt: Any, fmt: str = "MMMM D, YYYY") -> str:
    """Format a datetime_of_service value with timezone safety."""
    if dt is None:
        return ""
    a = arrow.get(dt)
    if a.tzinfo is None or a.tzinfo.tzname(None) in (None, "UTC", "utc"):
        a = a.to(_FALLBACK_TZ)
    return a.format(fmt)


def get_most_recent_locked_note(patient_id: str, exclude_note_id: str | None = None) -> Note | None:
    """Return the most recent locked note for a patient that occurred before the current note.

    If exclude_note_id is provided, the current note's service date is used as an upper bound
    so only notes chronologically before it are considered. If the current note has no service
    date or exclude_note_id is not provided, no upper bound is applied.
    """
    qs = (
        Note.objects.filter(
            patient__id=patient_id,
            current_state__state__in=LOCKED_STATES,
        )
        .select_related("patient")
        .order_by("-datetime_of_service")
    )
    if exclude_note_id:
        qs = qs.exclude(dbid=exclude_note_id)
        current_note = Note.objects.filter(dbid=exclude_note_id).only("datetime_of_service").first()
        if current_note and current_note.datetime_of_service:
            qs = qs.filter(datetime_of_service__lt=current_note.datetime_of_service)
    return qs.first()


def get_commands_for_note(note: Note, schema_keys: list[str] | None = None) -> list[Any]:
    """Return commands for a note, optionally filtered by schema_key list.

    Some Canvas instances leave committer as None even on locked notes, so we
    return all commands rather than filtering on committer__isnull=False.
    """
    qs = note.commands.all()
    if schema_keys:
        qs = qs.filter(schema_key__in=schema_keys)
    return list(qs)


def get_lab_reports_in_range(patient_id: str, start_date: Any, end_date: Any) -> list[Any]:
    """Return lab reports for a patient within a date range."""
    # Convert arrow.Arrow objects to ISO strings for Django ORM compatibility
    if hasattr(start_date, "format"):
        start_date = start_date.format("YYYY-MM-DD")
    if hasattr(end_date, "format"):
        end_date = end_date.format("YYYY-MM-DD")
    reports = (
        LabReport.objects.filter(
            patient__id=patient_id,
            date_performed__gte=start_date,
            date_performed__lte=end_date,
        )
        .prefetch_related("values")
        .order_by("date_performed")
    )
    return list(reports)


def extract_vitals_from_commands(commands: list[Any]) -> dict[str, str | None]:
    """
    Parse vitals data out of committed vitals commands.

    Returns a dict with keys: systolic, diastolic, heart_rate, spo2, weight, height, bmi,
    temperature. Values are strings or None.
    """
    vitals: dict[str, str | None] = {
        "systolic": None,
        "diastolic": None,
        "heart_rate": None,
        "spo2": None,
        "weight": None,
        "height": None,
        "bmi": None,
        "temperature": None,
    }
    for cmd in commands:
        if cmd.schema_key != "vitals":
            continue
        data = cmd.data or {}
        bp_sys = (
            data.get("blood_pressure_systole")
            or data.get("systolic_blood_pressure")
            or data.get("systolic")
        )
        if bp_sys:
            vitals["systolic"] = str(bp_sys)
        bp_dia = (
            data.get("blood_pressure_diastole")
            or data.get("diastolic_blood_pressure")
            or data.get("diastolic")
        )
        if bp_dia:
            vitals["diastolic"] = str(bp_dia)
        pulse = data.get("pulse") or data.get("heart_rate")
        if pulse:
            vitals["heart_rate"] = str(pulse)
        if data.get("oxygen_saturation"):
            vitals["spo2"] = str(data["oxygen_saturation"])
        if data.get("weight_lbs"):
            vitals["weight"] = str(data["weight_lbs"])
        ht = data.get("height") or data.get("height_inches") or data.get("height_cm")
        if ht:
            vitals["height"] = str(ht)
        if data.get("bmi"):
            vitals["bmi"] = str(data["bmi"])
        if data.get("body_temperature"):
            vitals["temperature"] = str(data["body_temperature"])
    return vitals


def extract_assess_plan_from_commands(commands: list[Any]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """
    Extract assess (diagnoses) and plan items from note commands.

    Returns (diagnoses, plan_items) where each plan_item is a dict with text and schema_key.
    """
    diagnoses: list[dict] = []
    plan_items: list[dict] = []
    for cmd in commands:
        if cmd.schema_key in ("assess", "diagnose"):
            data = cmd.data or {}
            # Format 1: {"icd10_codes": [{"code": "...", "display": "..."}]}
            icd_codes = data.get("icd10_codes", [])
            if isinstance(icd_codes, list) and icd_codes:
                for entry in icd_codes:
                    code = entry.get("code", "")
                    label = entry.get("display", "")
                    if code or label:
                        diagnoses.append({"code": code, "display": label, "tag": ""})
            # Format 2: {"diagnose": {"extra": {"coding": [{"code": "...", "display": "..."}]}}}
            elif isinstance(data.get("diagnose"), dict):
                dx = data["diagnose"]
                coding = (dx.get("extra") or {}).get("coding", [])
                if isinstance(coding, list) and coding:
                    for entry in coding:
                        system = str(entry.get("system", ""))
                        if "ICD" not in system.upper():
                            continue
                        code = str(entry.get("code", ""))
                        label = str(entry.get("display", ""))
                        if code or label:
                            diagnoses.append({"code": code, "display": label, "tag": ""})
                if not diagnoses and dx.get("text"):
                    diagnoses.append({"code": dx.get("value", ""), "display": str(dx["text"]), "tag": ""})
            elif data.get("condition"):
                cond = data["condition"]
                if isinstance(cond, dict):
                    display = (cond.get("text") or cond.get("display") or "").strip()
                    code = str(cond.get("value", ""))
                    if display:
                        diagnoses.append({"code": code, "display": display, "tag": ""})
                elif cond:
                    diagnoses.append({"code": "", "display": str(cond), "tag": ""})
        elif cmd.schema_key == "updateDiagnosis":
            data = cmd.data or {}
            new_cond = data.get("new_condition") or data.get("condition") or {}
            if isinstance(new_cond, dict):
                display = (new_cond.get("text") or "").strip()
                coding = (new_cond.get("extra") or {}).get("coding", [])
                code = ""
                for entry in coding if isinstance(coding, list) else []:
                    if isinstance(entry, dict) and "ICD" in str(entry.get("system", "")).upper():
                        code = str(entry.get("code", ""))
                        if not display:
                            display = str(entry.get("display", ""))
                        break
                if display:
                    diagnoses.append({"code": code, "display": display, "tag": "updated"})
        elif cmd.schema_key == "resolveCondition":
            data = cmd.data or {}
            cond = data.get("condition") or {}
            if isinstance(cond, dict):
                display = (cond.get("text") or "").strip()
                if display:
                    diagnoses.append({"code": "", "display": display, "tag": "resolved"})
        elif cmd.schema_key in ("plan", "instruct", "follow_up", "followUp"):
            data = cmd.data or {}
            narrative = data.get("narrative") or ""
            if not narrative and cmd.schema_key == "instruct":
                nested = data.get("instruct") or {}
                if isinstance(nested, dict):
                    narrative = nested.get("text") or nested.get("value") or ""
                if not narrative:
                    coding = data.get("coding") or {}
                    if isinstance(coding, dict):
                        narrative = coding.get("display") or ""
            if not narrative:
                narrative = data.get("comment") or ""
            if not narrative and cmd.schema_key == "followUp":
                narrative = data.get("reason_for_visit") or ""
                req_date = data.get("requested_date") or {}
                date_input = req_date.get("input") or req_date.get("date") or ""
                note_type = (data.get("note_type") or {}).get("text", "")
                if date_input:
                    narrative = f"Follow up in {date_input}"
                    if note_type:
                        narrative += f" ({note_type})"
            if narrative:
                plan_items.append({"text": str(narrative), "schema_key": cmd.schema_key})
    return diagnoses, plan_items


def extract_chief_complaint(commands: list[Any]) -> str:
    """Extract chief complaint from reason-for-visit commands, falling back to HPI."""
    for cmd in commands:
        if cmd.schema_key in ("reasonForVisit", "reason_for_visit", "rfv", "chief_complaint"):
            data = cmd.data or {}
            comment = data.get("comment") or data.get("narrative") or data.get("text") or ""
            if comment:
                return str(comment)
    for cmd in commands:
        if cmd.schema_key in ("hpi", "history_of_present_illness"):
            data = cmd.data or {}
            comment = data.get("narrative") or data.get("comment") or data.get("text") or ""
            if comment:
                return str(comment)
    return ""


def extract_medications_from_commands(commands: list[Any]) -> list[dict[str, str]]:
    """Extract medication entries from prescribe/medication_statement commands."""
    meds: list[dict] = []
    for cmd in commands:
        if cmd.schema_key in (
            "prescribe", "medicationStatement", "medication_statement",
            "stopMedication", "refill",
        ):
            data = cmd.data or {}
            med_field = data.get("prescribe") or data.get("medication") or {}
            if isinstance(med_field, dict):
                name = med_field.get("text") or med_field.get("value") or ""
            else:
                name = str(med_field) if med_field else ""
            sig = data.get("sig") or ""
            dose = data.get("quantity_to_dispense") or ""
            status = data.get("status") or ""
            if not status and cmd.schema_key == "stopMedication":
                status = "stopped"
            elif not status and cmd.schema_key == "refill":
                status = "refill"
            if name:
                meds.append(
                    {
                        "name": str(name),
                        "sig": str(sig),
                        "dose": str(dose),
                        "status": str(status),
                        "schema_key": cmd.schema_key,
                    }
                )
    return meds


def extract_questionnaires_from_commands(commands: list[Any]) -> list[dict[str, str]]:
    """Extract questionnaire responses from committed questionnaire commands."""
    results: list[dict[str, str]] = []
    for cmd in commands:
        if cmd.schema_key != "questionnaire":
            continue
        data = cmd.data or {}
        q_meta = data.get("questionnaire") or {}
        name = q_meta.get("text") or q_meta.get("extra", {}).get("name", "")
        if not name:
            continue

        questions = (q_meta.get("extra") or {}).get("questions", [])
        answers: list[str] = []
        for q in questions:
            q_name = q.get("name", "")
            q_label = q.get("label", "")
            raw_answer = data.get(q_name)
            if raw_answer is None:
                continue
            options = q.get("options", [])
            answer_text = str(raw_answer)
            for opt in options:
                if str(opt.get("value", "")) == str(raw_answer):
                    answer_text = opt.get("label", answer_text)
                    break
            if q_label:
                answers.append(f"{q_label}: {answer_text}")
            else:
                answers.append(answer_text)

        if answers:
            results.append({"name": str(name), "answers": ", ".join(answers)})
    return results


def extract_orders_from_commands(commands: list[Any]) -> list[dict[str, str]]:
    """Extract referrals, lab orders, and imaging orders from note commands."""
    orders: list[dict[str, str]] = []
    for cmd in commands:
        if cmd.schema_key == "refer":
            data = cmd.data or {}
            refer_to = data.get("refer_to") or {}
            name = refer_to.get("text", "") if isinstance(refer_to, dict) else ""
            name = name.strip()
            priority = data.get("priority") or ""
            notes = data.get("notes_to_specialist") or data.get("clinical_question") or ""
            if name:
                orders.append({
                    "type": "Referral",
                    "description": name,
                    "priority": priority,
                    "notes": str(notes),
                })
        elif cmd.schema_key == "labOrder":
            data = cmd.data or {}
            tests = data.get("tests") or []
            comment = data.get("comment") or ""
            fasting = data.get("fasting_status")
            test_names = []
            for t in tests:
                if isinstance(t, dict):
                    text = (t.get("text") or "").strip()
                    if text:
                        test_names.append(text)
                elif t:
                    test_names.append(str(t))
            if test_names:
                desc = ", ".join(test_names)
                if fasting:
                    desc += " (fasting required)"
                orders.append({
                    "type": "Lab order",
                    "description": desc,
                    "priority": "",
                    "notes": str(comment),
                })
        elif cmd.schema_key == "imagingOrder":
            data = cmd.data or {}
            image = data.get("image") or {}
            name = image.get("text", "") if isinstance(image, dict) else ""
            name = name.strip()
            priority = data.get("priority") or ""
            details = data.get("additional_details") or data.get("comment") or ""
            if name:
                orders.append({
                    "type": "Imaging order",
                    "description": name,
                    "priority": priority,
                    "notes": str(details),
                })
    return orders


def extract_allergies_from_commands(commands: list[Any]) -> list[dict[str, str]]:
    """Extract allergy entries from allergy commands."""
    allergies: list[dict[str, str]] = []
    for cmd in commands:
        if cmd.schema_key != "allergy":
            continue
        data = cmd.data or {}
        allergy_field = data.get("allergy") or {}
        if isinstance(allergy_field, dict):
            name = allergy_field.get("text", "")
        else:
            name = str(allergy_field) if allergy_field else ""
        name = name.strip()
        if not name:
            continue
        severity = data.get("severity") or ""
        narrative = data.get("narrative") or ""
        allergies.append({
            "name": name,
            "severity": str(severity),
            "narrative": str(narrative),
        })
    return allergies


def extract_immunizations_from_commands(commands: list[Any]) -> list[dict[str, str]]:
    """Extract immunization entries from immunize and immunizationStatement commands."""
    immunizations: list[dict[str, str]] = []
    for cmd in commands:
        if cmd.schema_key == "immunize":
            data = cmd.data or {}
            coding = data.get("coding") or {}
            name = coding.get("text", "") if isinstance(coding, dict) else ""
            name = name.strip()
            if name:
                immunizations.append({"name": name, "date": ""})
        elif cmd.schema_key == "immunizationStatement":
            data = cmd.data or {}
            statement = data.get("statement") or {}
            name = statement.get("text", "") if isinstance(statement, dict) else ""
            name = name.strip()
            date_field = data.get("date") or {}
            date_str = ""
            if isinstance(date_field, dict):
                date_str = date_field.get("input") or date_field.get("date") or ""
            if name:
                immunizations.append({"name": name, "date": str(date_str)})
    return immunizations


def build_note_context_for_llm(note: Note) -> str:
    """
    Build a structured text context from a note's committed commands for LLM consumption.
    """
    commands = get_commands_for_note(note)
    lines: list[str] = []

    service_date = format_service_date(note.datetime_of_service)
    lines.append(f"Note date: {service_date}")

    chief_complaint = extract_chief_complaint(commands)
    if chief_complaint:
        lines.append(f"\nChief Complaint: {chief_complaint}")

    vitals = extract_vitals_from_commands(commands)
    has_vitals = any(v is not None for v in vitals.values())
    if has_vitals:
        lines.append("\nVitals:")
        if vitals["systolic"] and vitals["diastolic"]:
            lines.append(f"  Blood Pressure: {vitals['systolic']}/{vitals['diastolic']} mmHg")
        if vitals["heart_rate"]:
            lines.append(f"  Heart Rate: {vitals['heart_rate']} bpm")
        if vitals["spo2"]:
            lines.append(f"  SpO2: {vitals['spo2']}%")
        if vitals["height"]:
            lines.append(f"  Height: {vitals['height']} in")
        if vitals["weight"]:
            lines.append(f"  Weight: {vitals['weight']} lbs")
        if vitals["bmi"]:
            lines.append(f"  BMI: {vitals['bmi']}")
        if vitals["temperature"]:
            lines.append(f"  Temperature: {vitals['temperature']} F")

    diagnoses, plan_items = extract_assess_plan_from_commands(commands)

    # Fallback: if no diagnoses found in commands, query the Condition model for
    # conditions linked to this note. The SDK Condition model does not expose note_id
    # as a field, so we use .extra(where=...) to access it in the underlying table.
    if not diagnoses:
        note_conditions = (
            Condition.objects.filter(
                patient=note.patient,
                deleted=False,
            )
            .extra(
                where=["canvas_sdk_data_api_condition_001.note_id = %s"],
                params=[note.dbid],
            )
            .prefetch_related("codings")
        )
        for cond in note_conditions:
            coding = cond.codings.first()
            if coding:
                code = getattr(coding, "code", "")
                display = getattr(coding, "display", "")
                if code or display:
                    diagnoses.append({"code": str(code), "display": str(display), "tag": ""})

    if diagnoses:
        lines.append("\nDiagnoses:")
        for dx in diagnoses:
            code_str = f" ({dx['code']})" if dx.get("code") else ""
            tag_str = f" [{dx['tag'].upper()}]" if dx.get("tag") else ""
            lines.append(f"  - {dx['display']}{code_str}{tag_str}")

    if plan_items:
        lines.append("\nPlan:")
        for item in plan_items:
            text = item.get("text", "") or str(item)
            lines.append(f"  - {text}")

    meds = extract_medications_from_commands(commands)
    if meds:
        lines.append("\nMedications:")
        for med in meds:
            dose_str = f" {med['dose']}" if med["dose"] else ""
            sig_str = f" - {med['sig']}" if med["sig"] else ""
            status_str = f" [{med['status'].upper()}]" if med.get("status") else ""
            lines.append(f"  - {med['name']}{dose_str}{sig_str}{status_str}")

    orders = extract_orders_from_commands(commands)
    if orders:
        lines.append("\nOrders & Referrals:")
        for order in orders:
            priority_str = f" [{order['priority']}]" if order["priority"] else ""
            notes_str = f" - {order['notes']}" if order["notes"] else ""
            lines.append(f"  - {order['type']}: {order['description']}{priority_str}{notes_str}")

    allergies = extract_allergies_from_commands(commands)
    if allergies:
        lines.append("\nAllergies:")
        for allergy in allergies:
            severity_str = f" ({allergy['severity']})" if allergy["severity"] else ""
            lines.append(f"  - {allergy['name']}{severity_str}")

    immunizations = extract_immunizations_from_commands(commands)
    if immunizations:
        lines.append("\nImmunizations:")
        for imm in immunizations:
            date_str = f" (given {imm['date']})" if imm["date"] else ""
            lines.append(f"  - {imm['name']}{date_str}")

    questionnaires = extract_questionnaires_from_commands(commands)
    if questionnaires:
        lines.append("\nQuestionnaires:")
        for q in questionnaires:
            lines.append(f"  - {q['name']}: {q['answers']}")

    return "\n".join(lines)


def _format_day(value: Any) -> str:
    """Return a short date, or an empty string when there is none."""
    return arrow.get(value).format("MMM D, YYYY") if value else ""


def _get_lab_values(patient_id: str, since_date: Any, until_date: Any) -> list[dict[str, str]]:
    """Return one row per lab value reported in the date range."""
    rows: list[dict[str, str]] = []
    for report in get_lab_reports_in_range(patient_id, since_date, until_date):
        for value in report.values.all():
            # The SDK keeps the test name on the coding, LabValue has no name field.
            coding = value.codings.first()
            rows.append(
                {
                    "name": (coding.name if coding else "") or "Unnamed test",
                    "value": value.value or "",
                    "units": value.units or "",
                    "reference_range": value.reference_range or "",
                    "flag": value.abnormal_flag or "",
                    "date": _format_day(report.date_performed),
                }
            )
    return rows


def _medication_name(medication: Any) -> str:
    """Return the drug name. clinical_quantity_description only describes the quantity."""
    coding = medication.codings.first()
    name = coding.display if coding else ""
    return name or medication.clinical_quantity_description or "Unknown medication"


def _get_medication_changes(
    patient_id: str, since_date: Any, until_date: Any
) -> dict[str, list[str]]:
    """Return medications started and stopped in the date range."""
    medications = Medication.objects.filter(
        patient__id=patient_id, entered_in_error__isnull=True
    ).prefetch_related("codings")
    started = medications.filter(start_date__gte=since_date, start_date__lte=until_date)
    stopped = medications.filter(end_date__gte=since_date, end_date__lte=until_date)
    return {
        "new": [f"{_medication_name(m)} (started {_format_day(m.start_date)})" for m in started],
        "stopped": [f"{_medication_name(m)} (stopped {_format_day(m.end_date)})" for m in stopped],
    }


def _condition_label(condition: Any) -> str:
    """Return the condition display with its code, preferring the ICD-10 coding."""
    codings = list(condition.codings.all())
    icd = [c for c in codings if "ICD" in c.system.upper()]
    coding = next(iter(icd or codings), None)
    display = (coding.display if coding else "") or "Unknown condition"
    code = coding.code if coding else ""
    return f"{display} ({code})" if code else display


def _get_condition_changes(
    patient_id: str,
    since_date: Any,
    until_date: Any,
    since_datetime: Any,
    until_datetime: Any,
) -> dict[str, list[str]]:
    """Return conditions that are new or resolved in the date range."""
    conditions = Condition.objects.filter(
        patient__id=patient_id, entered_in_error__isnull=True
    ).prefetch_related("codings")
    new = conditions.extra(
        where=[
            "((onset_date >= %s AND onset_date <= %s) OR (onset_date IS NULL AND canvas_sdk_data_api_condition_001.created >= %s AND canvas_sdk_data_api_condition_001.created <= %s))"
        ],
        params=[since_date, until_date, since_datetime, until_datetime],
    )
    resolved = conditions.filter(resolution_date__gte=since_date, resolution_date__lte=until_date)
    return {
        "new": [_condition_label(c) for c in new],
        "resolved": [_condition_label(c) for c in resolved],
    }


def _get_completed_tasks(patient_id: str, since_date: Any, until_date: Any) -> list[str]:
    """Return titles of tasks completed in the date range."""
    tasks = Task.objects.filter(
        patient__id=patient_id,
        status=TaskStatus.COMPLETED,
        modified__gte=since_date,
        modified__lte=until_date,
    )
    return [task.title or "Untitled task" for task in tasks]


def _get_other_encounters(patient_id: str, since_date: Any, until_date: Any) -> list[str]:
    """Return appointments strictly between the two visits.

    An appointment starts at the same moment as its note, so an inclusive range
    would list the two visits themselves as other encounters.
    """
    appointments = Appointment.objects.filter(
        patient__id=patient_id,
        entered_in_error__isnull=True,
        start_time__gt=since_date,
        start_time__lt=until_date,
    ).select_related("provider", "note_type")
    encounters: list[str] = []
    for appt in appointments:
        visit_type = appt.note_type.name if appt.note_type else ""
        label = appt.description or visit_type or "Appointment"
        provider = ""
        if appt.provider:
            name = f"{appt.provider.first_name or ''} {appt.provider.last_name or ''}".strip()
            provider = f" with {name}" if name else ""
        status = f" [{appt.status}]" if appt.status else ""
        encounters.append(f"{label}{provider} on {_format_day(appt.start_time)}{status}")
    return encounters


def has_interim_activity(patient_id: str, since_date: Any, until_date: Any) -> bool:
    """Check whether any interim clinical activity exists in the date window.

    Runs .exists() on each activity type, short circuiting on the first True.
    Ordered by most common activity type first to minimize queries.
    """
    since_arrow = arrow.get(since_date)
    until_arrow = arrow.get(until_date)
    since_iso = since_arrow.format("YYYY-MM-DD")
    until_iso = until_arrow.format("YYYY-MM-DD")
    since_dt_iso = since_arrow.format("YYYY-MM-DDTHH:mm:ssZ")
    until_dt_iso = until_arrow.format("YYYY-MM-DDTHH:mm:ssZ")

    if LabReport.objects.filter(
        patient__id=patient_id,
        date_performed__gte=since_dt_iso,
        date_performed__lte=until_dt_iso,
    ).exists():
        return True

    if Medication.objects.filter(
        patient__id=patient_id,
        entered_in_error__isnull=True,
        start_date__gte=since_dt_iso,
        start_date__lte=until_dt_iso,
    ).exists():
        return True

    if Medication.objects.filter(
        patient__id=patient_id,
        entered_in_error__isnull=True,
        end_date__gte=since_dt_iso,
        end_date__lte=until_dt_iso,
    ).exists():
        return True

    if Condition.objects.filter(
        patient__id=patient_id,
        entered_in_error__isnull=True,
    ).extra(
        where=[
            "((onset_date >= %s AND onset_date <= %s) OR (onset_date IS NULL AND canvas_sdk_data_api_condition_001.created >= %s AND canvas_sdk_data_api_condition_001.created <= %s))"
        ],
        params=[since_iso, until_iso, since_dt_iso, until_dt_iso],
    ).exists():
        return True

    if Task.objects.filter(
        patient__id=patient_id,
        status=TaskStatus.COMPLETED,
        modified__gte=since_dt_iso,
        modified__lte=until_dt_iso,
    ).exists():
        return True

    if Appointment.objects.filter(
        patient__id=patient_id,
        entered_in_error__isnull=True,
        start_time__gt=since_dt_iso,
        start_time__lt=until_dt_iso,
    ).exists():
        return True

    return False


def get_interim_activity(patient_id: str, since_date: Any, until_date: Any) -> dict[str, Any]:
    """Return clinical activity between two visits.

    This is the single source for both the LLM prompt and the rendered summary.
    The keys match the arguments of generate_since_last_visit_summary.
    """
    since_arrow = arrow.get(since_date)
    until_arrow = arrow.get(until_date)
    since_iso = since_arrow.format("YYYY-MM-DD")
    until_iso = until_arrow.format("YYYY-MM-DD")
    since_dt_iso = since_arrow.format("YYYY-MM-DDTHH:mm:ssZ")
    until_dt_iso = until_arrow.format("YYYY-MM-DDTHH:mm:ssZ")

    return {
        "lab_reports": _get_lab_values(patient_id, since_dt_iso, until_dt_iso),
        "medication_changes": _get_medication_changes(patient_id, since_dt_iso, until_dt_iso),
        "condition_changes": _get_condition_changes(
            patient_id, since_iso, until_iso, since_dt_iso, until_dt_iso
        ),
        "completed_tasks": _get_completed_tasks(patient_id, since_dt_iso, until_dt_iso),
        "other_encounters": _get_other_encounters(patient_id, since_dt_iso, until_dt_iso),
    }


def _format_lab_value(lab: dict[str, str]) -> str:
    """Return one lab value as a line of text for the LLM."""
    reference = f" (ref: {lab['reference_range']})" if lab["reference_range"] else ""
    flag = f" [{lab['flag']}]" if lab["flag"] else ""
    date = f" on {lab['date']}" if lab["date"] else ""
    return f"{lab['name']}: {lab['value']} {lab['units']}{reference}{flag}{date}"


def build_interim_context_for_llm(
    activity: dict[str, Any], since_date: Any, until_date: Any
) -> str:
    """Format the result of get_interim_activity as text for the LLM."""
    since_arrow = arrow.get(since_date)
    until_arrow = arrow.get(until_date)
    medications = activity["medication_changes"]
    conditions = activity["condition_changes"]
    sections = {
        "Lab Results": [_format_lab_value(lab) for lab in activity["lab_reports"]],
        "Medication Changes": [f"NEW: {m}" for m in medications["new"]]
        + [f"STOPPED: {m}" for m in medications["stopped"]],
        "Diagnosis Changes": [f"NEW: {c}" for c in conditions["new"]]
        + [f"RESOLVED: {c}" for c in conditions["resolved"]],
        "Completed Care Tasks": activity["completed_tasks"],
        "Other Encounters": activity["other_encounters"],
    }

    lines = [
        f"Period: {since_arrow.format('MMMM D, YYYY')} to {until_arrow.format('MMMM D, YYYY')}"
        f" ({(until_arrow - since_arrow).days} days)"
    ]
    for title, items in sections.items():
        if items:
            lines.append(f"\n{title}:")
            lines.extend(f"  - {item}" for item in items)
        else:
            lines.append(f"\n{title}: None in this period")
    return "\n".join(lines)

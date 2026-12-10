"""Staff-authenticated endpoints for the consent_capture plugin.

Two SimpleAPI handlers:

- ``ConsentApi`` (``/consent``) — the capture endpoint the picker's record
  buttons call. It resolves the selected ``ConsentDefinition`` by code
  (authoritative — the browser never supplies the verbiage), builds a
  documentation PDF (with the signature when it was signed on the device), and
  creates a FHIR Consent. ``/consent/decline`` records a declined consent.
- ``ConsentAdminApi`` (``/admin``) — CRUD over ``ConsentDefinition`` and the
  practice settings for the Consent Settings admin UI.
"""

import base64
import re
from datetime import date, datetime, timezone
from http import HTTPStatus

# Matches an ISO calendar date (YYYY-MM-DD) sent by the browser.
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

import json

from canvas_sdk.clients.canvas_fhir import CanvasFhir
from canvas_sdk.effects import Effect
from canvas_sdk.effects.action_button import ReloadPatientActionButtonsEffect
from canvas_sdk.effects.patient_consent import (
    ConsentCodingReference,
    ConsentDocument,
    RecordPatientConsent,
)
from canvas_sdk.effects.simple_api import HTMLResponse, JSONResponse, Response
from canvas_sdk.handlers.simple_api import SimpleAPI, StaffSessionAuthMixin, api
from canvas_sdk.templates import render_to_string
from canvas_sdk.utils.http import Http
from canvas_sdk.v1.data import (
    BannerAlert,
    Patient,
    PatientConsent,
    PatientConsentCoding,
    PatientConsentRejectionCoding,
    PatientConsentStatus,
    Staff,
)

from logger import log

from consent_capture.banner import add_banner_effect, remove_banner_effect
from consent_capture.constants import (
    BANNER_KEY,
    RECORDED_STATES,
    banners_enabled,
    DEFAULT_CAPACITY_PATIENT,
    DEFAULT_CAPACITY_REPRESENTATIVE,
    MAX_DOCUMENT_BYTES,
    METHOD_OPTIONS,
    PDF_MAGIC,
    method_generates_pdf,
    normalize_method_options,
    normalize_satisfied_by,
    parse_statement,
    render_capacity,
)
from consent_capture.fhir import _attachment_filename, build_consent_payload
from consent_capture.models import ConsentCaptureDetail, ConsentDefinition
from consent_capture.pdf import (
    fold_for_pdf,
    generate_consent_pdf_base64,
    pdf_page_count,
    unprintable_chars,
)
from consent_capture.questions import evaluate_answers, normalize_questions
from consent_capture.service import (
    allowed_decline_reasons,
    clean_decline_reasons,
    clean_keep_red_reasons,
    clean_practice_settings,
    consent_statuses,
    decline_keeps_due,
    decline_options,
    definition_by_code,
    expiration_date_for,
    is_consent_admin,
    is_ineligible_display,
    keep_red_from_codings,
    normalize_staff_id,
    patients_missing_required,
    pending_decision,
    practice_settings,
    reason_key,
    save_decline_reasons,
    save_keep_red_reasons,
    save_practice_settings,
    signature_label,
)
from consent_capture.signing import (
    SIGNED_WITH,
    accepted_signed_with,
    clean_signature_jpeg,
    questions_fingerprint,
    same_name,
    statement_fingerprint,
)


def _clean_time(value):
    """Sanitize a browser-supplied local time like '2:32 PM' for display."""
    if not value:
        return ""
    allowed = set("0123456789: APMapm")
    cleaned = "".join(ch for ch in value.strip() if ch in allowed).strip()
    return cleaned[:12]


def _clean_tz(value):
    """Sanitize a browser-supplied timezone label like 'PDT' or 'GMT+2'."""
    if not value:
        return ""
    allowed = set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+-:/_ "
    )
    cleaned = "".join(ch for ch in str(value).strip() if ch in allowed).strip()
    return cleaned[:16]


def _clean_text(value, limit=80):
    """Trim free text and drop control characters for safe display."""
    if not value:
        return ""
    cleaned = "".join(ch for ch in str(value) if ch == " " or ch.isprintable())
    return cleaned.strip()[:limit]


def _representative_name(body):
    """The cleaned representative name from the request body (may be empty)."""
    return _clean_text(body.get("representative_name"))


def _consented_by(body):
    """Return (label, error). label is who consented, e.g. 'Patient' or
    'Jane Doe (Daughter)'. error is a user-facing string or None."""
    who = (body.get("consent_by") or "patient").strip().lower()
    if who != "representative":
        return "Patient", None
    name = _representative_name(body)
    if not name:
        return None, "Please enter the representative's name."
    relationship = _clean_text(body.get("representative_relationship"), limit=60)
    # Accented Latin letters print as their plain letter; other scripts can't print.
    bad = unprintable_chars(fold_for_pdf("%s %s" % (name, relationship)))
    if bad:
        return None, (
            "The representative's name or relationship has characters the PDF can't "
            "print (%s). Enter them in Latin letters." % " ".join(bad)
        )
    if relationship:
        return "%s (%s)" % (name, relationship), None
    return name, None


def _clean_method(value, allowed):
    """Return the method if it is one of the ``allowed`` options, else ''."""
    method = _clean_text(value, limit=40)
    return method if method in (allowed or []) else ""


def _clean_document_pdf(raw):
    """Validate a browser-supplied consent document (base64 PDF).

    The picker assembles the uploaded/captured pages into a single PDF client-side
    (pdf-lib) and sends it as base64 (optionally with a ``data:...;base64,`` prefix).
    Returns ``(clean_base64, error)``: the re-encoded base64 on success, or an empty
    string and a user-facing message on failure."""
    if not raw or not isinstance(raw, str):
        return "", "Add the signed consent document before recording."
    payload = raw.split(",", 1)[1] if raw.startswith("data:") else raw
    try:
        data = base64.b64decode(payload, validate=True)
    except Exception:  # noqa: BLE001 - any decode failure is a bad upload
        return "", "That document couldn't be read. Please try again."
    if not data.startswith(PDF_MAGIC):
        return "", "The consent document must be a PDF."
    if len(data) > MAX_DOCUMENT_BYTES:
        return "", "That document is too large. Please keep it under 10 MB."
    return base64.b64encode(data).decode("ascii"), None


def _full_name(first, last, fallback):
    name = ("%s %s" % (first or "", last or "")).strip()
    return name or fallback


def _resolve_patient(patient_id):
    """Return (full_name, date_of_birth_iso) or None if the patient isn't found."""
    row = (
        Patient.objects.filter(id=patient_id)
        .values_list("first_name", "last_name", "suffix", "birth_date")
        .first()
    )
    if not row:
        return None
    # The suffix (Jr, Sr, III) is part of who the patient is: the name check
    # compares suffixes, so leaving it off would flag a correctly printed name.
    name = " ".join(n for n in (row[0], row[1], row[2]) if n) or "(name unavailable)"
    dob = row[3].isoformat() if row[3] else ""
    return name, dob


def _resolve_staff(staff_id):
    if not staff_id:
        return "Unknown"
    row = (
        Staff.objects.filter(id=staff_id)
        .values_list("first_name", "last_name")
        .first()
    )
    if not row:
        return "Unknown"
    return _full_name(row[0], row[1], "Unknown")


def _error(message):
    return JSONResponse({"ok": False, "error": message}, status_code=HTTPStatus.OK)


def _stale_statement(body, statement_sha256, code, patient_id, questions=None):
    """Refuse a recording when the consent text changed after the picker showed it.

    The picker sends back the fingerprint of the text it displayed; the PDF and the
    stored fingerprint are built from the text now in Consent Settings. If an admin
    edited the consent while the signer was reading it, the two differ, and
    recording would put the new wording above a signature given to the old one.

    ``questions`` is passed when the questions were shown and print on the PDF. A
    reworded question keeps its id, so without this check the signer's answer would
    print under the new wording. Returns an error response list, or ``None`` when
    nothing changed."""
    changed = body.get("statement_sha256") != statement_sha256
    if questions is not None:
        changed = changed or body.get("questions_sha256") != questions_fingerprint(questions)
    if not changed:
        return None
    log.info(
        "ConsentApi: consent %s not recorded for patient %s (text changed while open)"
        % (code, patient_id)
    )
    return [
        _error(
            "This consent was changed while it was open. Close Consents, reopen it, "
            "and have the signer review it again."
        )
    ]


def _unprintable_record(statement_text, questions, capacity_statement):
    """An error when text that prints on this consent's PDF has characters the PDF
    can't print, or ``None``. Consent Settings refuses these on save; this catches
    consents saved by an earlier version, so the PDF never shows "?" where the stored
    text and its fingerprint have the real character."""
    bad = unprintable_chars(statement_text)
    for question in questions or []:
        bad += [ch for ch in unprintable_chars(question.get("prompt") or "") if ch not in bad]
    bad += [ch for ch in unprintable_chars(fold_for_pdf(capacity_statement)) if ch not in bad]
    if not bad:
        return None
    return [
        _error(
            "This consent's text has characters the PDF can't print (%s). An admin "
            "needs to fix it in Consent Settings." % " ".join(bad)
        )
    ]


def _store_capture_detail(
    patient_id,
    system,
    code,
    effective_date,
    obtained_by_id,
    obtained_by_name,
    method,
    consented_by,
    capacity_statement,
    pages=0,
    extra=None,
):
    """Upsert the capture detail for a just-recorded consent, keyed by the natural key
    ``(patient_id, system, code, effective_date)``. ``extra`` carries the newer
    fields (status, the device-signature detail, the consent text and its hash).

    Never raises: a recording is already saved via FHIR by the time this runs (a
    decline is saved by the effect Canvas applies after the response, once the
    codings and date have been checked), so a storage failure is logged and
    swallowed rather than failing the capture. Uses the
    queryset upsert pattern (``.filter(...).update(...)`` else ``.create(...)``) because
    per-field ``setattr`` is guarded in the plugin sandbox."""
    key = {
        "patient_id": patient_id or "",
        "system": system or "",
        "code": code or "",
        "effective_date": effective_date or "",
    }
    values = {
        "obtained_by_id": obtained_by_id or "",
        "obtained_by_name": obtained_by_name or "",
        "method": method or "",
        "consented_by": consented_by or "",
        "capacity_statement": capacity_statement or "",
        "pages": int(pages or 0),
    }
    values.update(extra or {})
    try:
        updated = ConsentCaptureDetail.objects.filter(**key).update(**values)
        if not updated:
            ConsentCaptureDetail.objects.create(**dict(key, **values))
    except Exception as exc:  # noqa: BLE001 - must not fail an already-recorded consent
        log.error(
            "ConsentApi: failed to store capture detail for patient %s: %s"
            % (patient_id, exc)
        )


def _url_host(url):
    """Lower-cased host of a URL, or '' if it can't be parsed."""
    match = re.match(r"^https?://([^/]+)", url or "")
    return match.group(1).lower() if match else ""


def _is_trusted_fhir_host(url, customer_identifier):
    """Whether ``url`` points at this Canvas instance's own host.

    ``sourceAttachment.url`` on a Consent is only trustworthy if it lives on this
    instance. A Consent written via the FHIR API could set it to an attacker host;
    fetching that (and minting a token against its host) would send our FHIR client
    credentials off-instance. So restrict to the instance's own app/fumage host,
    derived from ``CUSTOMER_IDENTIFIER``. If that isn't available, require at least a
    Canvas-owned host rather than an arbitrary one."""
    host = _url_host(url)
    if not host:
        return False
    customer = (customer_identifier or "").strip().lower()
    if customer:
        return host in {
            "%s.canvasmedical.com" % customer,
            "fumage-%s.canvasmedical.com" % customer,
        }
    return host.endswith(".canvasmedical.com")


def _fhir_access_token(fumage_url, client_id, client_secret):
    """Mint an OAuth access token for the instance that hosts ``fumage_url``.

    The FHIR client authenticates internally, but the sandbox forbids reading its
    private token (attributes starting with ``_``). So to fetch an authenticated
    ``sourceAttachment`` URL we run the client-credentials flow ourselves against the
    instance token endpoint (the app host, i.e. the fumage host without ``fumage-``)."""
    match = re.match(r"^(https?://)([^/]+)", fumage_url or "")
    if not match or not client_id or not client_secret:
        return ""
    token_url = "%s%s/auth/token/" % (match.group(1), match.group(2).replace("fumage-", "", 1))
    resp = Http().post(
        token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    resp.raise_for_status()
    return (resp.json() or {}).get("access_token", "")


def _statuses_after(patient_id, pending, keep_red=None):
    """Every consent's status after a recording, for the window. Best-effort: the
    consent may already be written, so a failure here sends none rather than
    reporting a recorded consent as failed."""
    try:
        return consent_statuses(patient_id, pending, keep_red)
    except Exception as exc:  # noqa: BLE001 - never fail a recording over its follow-up
        log.error(
            "ConsentApi: could not read consent statuses for patient %s (%s)"
            % (patient_id, exc.__class__.__name__)
        )
        return []


def _record_date(today):
    """The recording's date from the browser's local day, or the server's day when it
    can't be read."""
    try:
        return date.fromisoformat(today)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).date()


def _decline_date(today, patient_id, definition):
    """Validate a decline's date. Returns ``(date, error)``.

    The date must be a real calendar date, no later than tomorrow (the browser's
    local day can run ahead of the server's UTC day), and no earlier than a
    decision already recorded for this consent: Canvas keeps the latest-dated
    decision, so an earlier one would be ignored while the plugin showed it."""
    try:
        decided_on = date.fromisoformat(today)
    except ValueError:
        return None, "Enter a valid date."
    if (decided_on - datetime.now(timezone.utc).date()).days > 1:
        return None, "The date can't be in the future."
    latest = (
        PatientConsent.objects.filter(
            patient__id=patient_id,
            category__system=definition.system,
            category__code=definition.code,
        )
        .order_by("-effective_date")
        .values_list("effective_date", flat=True)
        .first()
    )
    if latest and decided_on < latest:
        return None, (
            "A later decision is already recorded for this consent (%s). "
            "Use that date or later." % latest.isoformat()
        )
    return decided_on, None


def _decline_coding_error(definition, reason):
    """An error message when the consent or the reason can't be matched to exactly
    one coding in Canvas (the effect looks a coding up by code, or by name when
    the code is blank), else ``None``."""
    def matches(model, system, code, display):
        if not code and not display:
            return 0
        lookup = {"system": system, "code": code} if code else {"system": system, "display": display}
        return model.objects.filter(**lookup).count()

    if matches(PatientConsentCoding, definition.system, definition.code, definition.display) != 1:
        return (
            "This consent's coding couldn't be matched in admin settings. "
            "Ask your administrator to check it in Consent Settings."
        )
    if reason and matches(
        PatientConsentRejectionCoding, reason["system"], reason["code"], reason["display"]
    ) != 1:
        return (
            "This reason couldn't be matched under Patient consent rejection codings "
            "in admin settings. Ask your administrator to check it."
        )
    return None


class ConsentApi(StaffSessionAuthMixin, SimpleAPI):
    PREFIX = "/consent"

    def _capture_context(self, body, decline=False):
        """Validate what a recording needs, shared by ``collect`` and ``decline``.

        Returns ``(context, error_response)``: a dict with the resolved definition,
        patient, staff, who consented, method, capacity statement and local date and
        time, or ``None`` and a ready-to-return error response. A ``decline`` needs
        no method, no capacity attestation, and no FHIR credentials."""
        patient_id = body.get("patient_id")

        # Authoritative identity of the collector: the logged-in staff session.
        staff_id = self.request.headers.get("canvas-logged-in-user-id", "")

        code = _clean_text(body.get("consent_code"), limit=120)
        system_hint = _clean_text(body.get("consent_system"), limit=200)
        client_id = self.secrets.get("CANVAS_FHIR_CLIENT_ID", "")
        client_secret = self.secrets.get("CANVAS_FHIR_CLIENT_SECRET", "")

        if not patient_id:
            return None, [_error("No patient was identified for this consent.")]
        if not code:
            return None, [_error("No consent was selected.")]

        definition = definition_by_code(code, system_hint)
        if definition is None:
            return None, [
                _error(
                    "That consent isn't configured. Please refresh, or ask your "
                    "administrator to set it up in Consent Settings."
                )
            ]

        # A decline is saved by the RecordPatientConsent effect, not the FHIR API.
        if not decline and (not client_id or not client_secret):
            return None, [
                _error(
                    "This plugin isn't fully configured yet — the Canvas FHIR "
                    "credentials are missing. Please contact your administrator."
                )
            ]

        patient = _resolve_patient(patient_id)
        if patient is None:
            return None, [_error("We couldn't find this patient's record.")]
        patient_name, patient_dob = patient

        staff_name = _resolve_staff(staff_id)

        # Who is giving consent: the patient or an authorized representative.
        consented_by, who_error = _consented_by(body)
        if who_error:
            return None, [_error(who_error)]
        is_representative = (body.get("consent_by") or "patient").strip().lower() == "representative"

        # Method — required when the consent uses it. Validated against the
        # consent's own configured options (falling back to the default set).
        method = ""
        if definition.method_enabled and not decline:
            allowed = normalize_method_options(definition.method_options) or list(METHOD_OPTIONS)
            method = _clean_method(body.get("method"), allowed)
            if not method:
                return None, [_error("Please select how the consent was obtained.")]

        # Capacity statement, filled from the definition's templates.
        capacity_statement = ""
        if definition.capacity_enabled:
            if is_representative:
                capacity_statement = render_capacity(
                    definition.capacity_representative_template,
                    representative_name=_representative_name(body),
                )
            else:
                capacity_statement = render_capacity(
                    definition.capacity_patient_template,
                    patient_name=patient_name,
                )

        # When capacity applies, the provider must have affirmed the attestation in the
        # modal (the Yes/No question). Keyed on the capacity toggle — the modal shows the
        # attestation whenever capacity is enabled — so recording is blocked unless it is
        # confirmed, regardless of the recorded statement's wording.
        if decline:
            capacity_statement = ""  # nothing was consented to, so no capacity attestation
        elif definition.capacity_enabled and not body.get("capacity_confirmed"):
            return None, [_error("Consent cannot be recorded unless capacity is confirmed.")]

        # Use the end user's LOCAL calendar date (sent by the browser) so the
        # consent date reflects the user's day, not UTC. Fall back to server UTC.
        local_date = (body.get("local_date") or "").strip()
        if _DATE_RE.match(local_date):
            today = local_date
        else:
            today = datetime.now(timezone.utc).date().isoformat()

        # Local wall-clock time plus the browser's timezone label (e.g. "PDT"),
        # so the footer timestamp is unambiguous.
        local_time = _clean_time(body.get("local_time"))
        local_tz = _clean_tz(body.get("local_tz"))
        time_display = ("%s %s" % (local_time, local_tz)).strip() if local_time else ""

        return {
            "patient_id": patient_id,
            "staff_id": staff_id,
            "staff_name": staff_name,
            "client_id": client_id,
            "client_secret": client_secret,
            "definition": definition,
            "patient_name": patient_name,
            "patient_dob": patient_dob,
            "consented_by": consented_by,
            "is_representative": is_representative,
            "signer_name": _representative_name(body) if is_representative else patient_name,
            "representative_relationship": _clean_text(
                body.get("representative_relationship"), limit=60
            ),
            "method": method,
            "capacity_statement": capacity_statement,
            "today": today,
            "time_display": time_display,
        }, None

    def _create_fhir_consent(self, ctx, payload):
        """Create the FHIR Consent. Returns an error response list, or ``None`` on
        success."""
        try:
            client = CanvasFhir(ctx["client_id"], ctx["client_secret"])
            client.create("Consent", payload)
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            patient_id = ctx["patient_id"]
            # Canvas returns 201 with an empty body on a successful Consent
            # create, which makes the client's JSON parse raise a ValueError even
            # though the write succeeded. Treat 2xx (or an empty-body parse error
            # with no HTTP response) as success.
            if status is not None and status < 400:
                log.info(
                    "ConsentApi: consent created (HTTP %s, empty body) for "
                    "patient %s" % (status, patient_id)
                )
            elif status is None and isinstance(exc, ValueError):
                log.info(
                    "ConsentApi: consent created (empty response body) for "
                    "patient %s" % patient_id
                )
            else:
                # Status, error type and body length only: an error body can echo
                # request content, which would put patient details in the log.
                body = getattr(response, "text", "") or ""
                log.error(
                    "ConsentApi: FHIR Consent create failed (HTTP %s, %s, %d-character "
                    "response) for patient %s" % (status, exc.__class__.__name__, len(body), patient_id)
                )
                return [
                    _error(
                        "We couldn't save the consent. If this keeps happening, "
                        "please contact your administrator."
                    )
                ]
        return None

    @staticmethod
    def _reload_effects(patient_id):
        """Recolor the chart-header "Consents" button live: recording this consent may
        clear the patient's last required consent, so the red button should turn
        neutral gray without a page reload. Best-effort — the consent is already
        recorded, so a reload failure must not fail the capture."""
        effects: list[Effect] = []
        try:
            effects.append(ReloadPatientActionButtonsEffect(id=str(patient_id)).apply())
        except Exception as exc:  # noqa: BLE001 - never fail an already-recorded consent
            log.warning(
                "ConsentApi: button reload skipped for patient %s: %s" % (patient_id, exc)
            )
        return effects

    def _device_signature(self, raw, ctx):
        """Validate a "Sign on this device" signature against the consent and the
        practice settings. Returns ``(signature, error)``: the cleaned signature dict
        (image, how it was signed, names and flags) or ``None`` and a message.

        Enforced here, not only in the browser: the consent must allow it, the method
        must be Written, the kind of signature must be accepted, a printed or typed
        name is required when the settings ask for it, and a name that doesn't match
        the person giving consent can't be recorded until staff choose what to do."""
        definition = ctx["definition"]
        if not isinstance(raw, dict):
            return None, "The signature couldn't be read. Please sign again."
        if not getattr(definition, "allow_device_signature", False):
            return None, "Signing on this device is turned off for this consent."
        if ctx["method"] != "Written":
            return None, "Signing on this device is available for Written consents."

        settings = practice_settings()
        signed_with = _clean_text(raw.get("signed_with"), limit=10)
        if signed_with not in SIGNED_WITH:
            return None, "The signature couldn't be read. Please sign again."
        if signed_with not in accepted_signed_with(settings):
            return None, "This kind of signature isn't accepted. Please sign again."

        jpeg, width, height, components, image_error = clean_signature_jpeg(raw.get("image"))
        if image_error:
            return None, image_error

        typed = signed_with == "typed"
        entered = _clean_text(raw.get("entered_name"))
        if typed and not entered:
            return None, "Type the signer's full name before recording."
        if not typed and settings["ask_printed_name"] and not entered:
            return None, "Enter the printed name before recording."
        if not typed and not settings["ask_printed_name"]:
            entered = ""  # not asked: the name from "Who is giving consent?" prints
        # Accented Latin letters print as their plain letter; other scripts can't print.
        bad = unprintable_chars(fold_for_pdf(entered))
        if bad:
            return None, (
                "The %s name has characters the PDF can't print (%s). Enter it in Latin "
                "letters." % ("typed" if typed else "printed", " ".join(bad))
            )

        name_kept = bool(raw.get("name_kept"))
        if entered and not same_name(entered, ctx["signer_name"]) and not name_kept:
            return None, "Choose an option for the name that doesn't match before recording."

        reused = bool(raw.get("reused"))
        if reused and not settings["reuse_signature"]:
            return None, "Reusing a signature is turned off. Please sign again."

        # When the signer selected Accept and Sign (sent by the browser), not when
        # staff recorded it; the effective date may differ, so the date is sent too.
        signed_date = (raw.get("signed_date") or "").strip()
        if not _DATE_RE.match(signed_date):
            signed_date = ctx["today"]
        signed_time = _clean_time(raw.get("signed_time"))
        signed_tz = _clean_tz(raw.get("signed_tz"))
        signed_at = " ".join(x for x in (signed_date, signed_time, signed_tz) if x)

        return {
            "jpeg": jpeg,
            "width": width,
            "height": height,
            "components": components,
            "signed_with": signed_with,
            "entered": entered,
            "typed": typed,
            "name_kept": name_kept,
            "reused": reused,
            "reconfirmed": bool(raw.get("reconfirmed")),
            "signed_at": signed_at,
        }, None

    @staticmethod
    def _pdf_signature(sig, ctx):
        """The Signature section for the PDF (see ``pdf._build_pages``)."""
        if ctx["is_representative"]:
            relationship = ctx["representative_relationship"] or "Representative"
            role = "%s of %s" % (relationship, ctx["patient_name"])
            heading = "Signature of representative"
        else:
            role = "Patient"
            heading = "Signature of patient"
        signer = ctx["signer_name"]
        entered = sig["entered"]
        show_entered = bool(entered) and (
            sig["name_kept"] or " ".join(entered.lower().split()) != " ".join(signer.lower().split())
        )
        notes = ["Signed in person on staff device."]
        if sig["reused"]:
            notes.append(
                "Signer applied the signature from an earlier consent in this session "
                "and accepted this consent separately."
            )
        if sig["reconfirmed"]:
            notes.append("Confirmed under the corrected name.")
        if sig["name_kept"]:
            notes.append('Printed name "%s" kept as is by staff.' % entered)
        return {
            "jpeg": sig["jpeg"],
            "width": sig["width"],
            "height": sig["height"],
            "components": sig["components"],
            "heading": heading,
            "signer": "%s (%s)" % (signer, role),
            "entered_label": "Typed as" if sig["typed"] else "Printed name",
            "entered": entered if show_entered else "",
            "signed_at": sig["signed_at"],
            "notes": notes,
        }

    @api.post("/collect")
    def collect(self) -> list[Response | Effect]:
        body = self.request.json() or {}
        ctx, error_response = self._capture_context(body)
        if error_response:
            return error_response
        definition = ctx["definition"]
        patient_id = ctx["patient_id"]
        method = ctx["method"]
        today = ctx["today"]

        # "Sign on this device": a Written consent signed in the picker. The method
        # stays Written; the plugin generates the PDF with the signature on it.
        device = None
        if body.get("signature"):
            device, sig_error = self._device_signature(body.get("signature"), ctx)
            if sig_error:
                return [_error(sig_error)]

        # Refuse first if the consent changed while it was open, so a changed form
        # reports "changed while it was open" rather than "Please answer".
        asks_questions = bool(method_generates_pdf(method) or device)
        title = definition.display or definition.code
        paragraphs = parse_statement(definition.verbiage)
        statement_text, statement_sha256 = statement_fingerprint(paragraphs)
        stale = _stale_statement(
            body,
            statement_sha256,
            definition.code,
            patient_id,
            questions=(definition.questions or []) if asks_questions else None,
        )
        if stale:
            return stale
        unprintable = _unprintable_record(
            statement_text,
            (definition.questions or []) if asks_questions else [],
            ctx["capacity_statement"],
        )
        if unprintable:
            return unprintable

        # Evaluate the consent's questions — but only for methods that generate a PDF.
        # "Written" consents don't surface the questions in the modal (the signed
        # document is the record), so they aren't asked or evaluated here either. A
        # required-but-missing answer or an unaffirmed affirmation blocks recording;
        # the responses are printed on the generated PDF (verbal/electronic).
        responses: list = []
        # A consent signed on the device is a generated form, so its questions are
        # asked, checked, and printed like any other generated PDF.
        if asks_questions:
            answers = body.get("answers") or {}
            answers_ok, answers_error, responses = evaluate_answers(
                definition.questions or [], answers
            )
            if not answers_ok:
                log.info(
                    "ConsentApi: consent %s not recorded for patient %s (%s)"
                    % (definition.code, patient_id, answers_error)
                )
                return [_error(answers_error)]

        # "Written" consents are signed on paper / an external document: the provider
        # uploads or camera-captures it in the picker, which assembles the pages into a
        # single PDF. We attach that document instead of generating one. Every other
        # method (and no method), and a Written consent signed on the device, gets an
        # auto-generated PDF.
        if method_generates_pdf(method) or device:
            pdf_b64 = generate_consent_pdf_base64(
                title=title,
                patient_name=ctx["patient_name"],
                patient_dob=ctx["patient_dob"],
                staff_name=ctx["staff_name"],
                date=today,
                statement_paragraphs=paragraphs,
                time=ctx["time_display"],
                consented_by=ctx["consented_by"],
                method="Written, signed on this device" if device else method,
                capacity_statement=ctx["capacity_statement"],
                responses=responses,
                signature=self._pdf_signature(device, ctx) if device else None,
            )
        else:
            pdf_b64, doc_error = _clean_document_pdf(body.get("document_pdf"))
            if doc_error:
                return [_error(doc_error)]

        # Page count of the attached PDF, for the "PDF · N pages" detail. Best-effort:
        # 0 when it can't be read (a compressed PDF hides its page objects).
        try:
            doc_pages = pdf_page_count(base64.b64decode(pdf_b64)) if pdf_b64 else 0
        except Exception:  # noqa: BLE001 - never fail capture over a page count
            doc_pages = 0

        payload = build_consent_payload(
            system=definition.system,
            code=definition.code,
            display=definition.display,
            patient_id=patient_id,
            pdf_base64=pdf_b64,
            today=today,
        )
        fhir_error = self._create_fhir_consent(ctx, payload)
        if fhir_error:
            return fhir_error

        log.info(
            "ConsentApi: recorded consent %s for patient %s, collected by %s"
            % (definition.code, patient_id, ctx["staff_name"])
        )

        # Persist the capture detail (who obtained it, method, who consented,
        # capacity) so it can be shown under "On File" — Canvas has no settable
        # obtainer field on a FHIR Consent. Must not fail the capture: the consent
        # is already recorded.
        extra = {
            "status": "accepted",
            "statement_text": statement_text,
            "statement_sha256": statement_sha256,
            "signed_on_device": bool(device),
            "signed_with": device["signed_with"] if device else "",
            "reused_signature": bool(device and device["reused"]),
            "printed_name": device["entered"] if device else "",
            "name_kept": bool(device and device["name_kept"]),
            "reconfirmed": bool(device and device["reconfirmed"]),
        }
        _store_capture_detail(
            patient_id=patient_id,
            system=definition.system,
            code=definition.code,
            effective_date=today,
            obtained_by_id=str(ctx["staff_id"] or ""),
            obtained_by_name=ctx["staff_name"],
            method=method,
            consented_by=ctx["consented_by"],
            capacity_statement=ctx["capacity_statement"],
            pages=doc_pages,
            extra=extra,
        )

        expiration_date = expiration_date_for(definition.system, definition.code, today)
        return [
            JSONResponse(
                {
                    "ok": True,
                    "preview": {
                        "code": definition.code,
                        "title": title,
                        "patient_name": ctx["patient_name"],
                        "patient_dob": ctx["patient_dob"],
                        "consented_by": ctx["consented_by"],
                        "method": method,
                        "collected_by": ctx["staff_name"],
                        "capacity_statement": ctx["capacity_statement"],
                        "date": today,
                        "expiration_date": expiration_date,
                        "time": ctx["time_display"],
                        "pdf": bool(pdf_b64),
                        "pages": doc_pages,
                        "signature": signature_label(
                            bool(device), device["signed_with"] if device else ""
                        ),
                    },
                    # Every consent's status after this one, which can settle an
                    # equivalent.
                    "consents": _statuses_after(
                        patient_id,
                        pending_decision(
                            definition, _record_date(today), expiration_date=expiration_date
                        ),
                    ),
                },
                status_code=HTTPStatus.OK,
            )
        ] + self._reload_effects(patient_id)

    @api.post("/decline")
    def decline(self) -> list[Response | Effect]:
        """Record that the patient declined a consent, or isn't eligible for it: a
        rejected consent with its rejection coding and a generated PDF stating the
        outcome. It clears the red button and the chart banner unless the consent is
        required and the reason is one the practice keeps red.

        Recorded with Canvas's RecordPatientConsent effect, which, unlike the FHIR
        API, stores the rejection reason on the consent. ``reason_system`` /
        ``reason_code`` must name one of the reasons staff can choose (or the
        Ineligible coding, when the consent allows it); they're required whenever
        any reason is available."""
        body = self.request.json() or {}
        ctx, error_response = self._capture_context(body, decline=True)
        if error_response:
            return error_response
        definition = ctx["definition"]
        patient_id = ctx["patient_id"]
        today = ctx["today"]
        title = definition.display or definition.code

        # The reason: one of the practice's reasons, or Ineligible when this consent
        # offers it. A reason is required only when the practice has reasons to
        # choose from; Ineligible alone never makes a plain decline need one.
        options = decline_options()
        allowed = allowed_decline_reasons(definition, options)
        key = reason_key(
            _clean_text(body.get("reason_system"), limit=200),
            _clean_text(body.get("reason_code"), limit=120),
            _clean_text(body.get("reason_display"), limit=200),
        )
        reason = next(
            (r for r in allowed if reason_key(r["system"], r["code"], r["display"]) == key), None
        )
        sent_reason = any(key)
        if reason is None and (sent_reason or options["reasons"]):
            return [_error("Select a reason.")]

        decided_on, date_error = _decline_date(today, patient_id, definition)
        if date_error:
            return [_error(date_error)]

        # Canvas applies the effect after this response, so a coding it can't match
        # would fail out of sight. Check both codings match exactly one record now.
        coding_error = _decline_coding_error(definition, reason)
        if coding_error:
            return [_error(coding_error)]

        ineligible = reason is not None and is_ineligible_display(reason["display"])
        # Read before the decline is written, with the decline counted as the newest:
        # every consent's status (a decline can reopen or settle an equivalent), and
        # whether this one stays due, by the button's rule.
        keep_red = keep_red_from_codings(options["codings"])
        expiration_date = expiration_date_for(definition.system, definition.code, today)
        statuses = _statuses_after(
            patient_id,
            pending_decision(
                definition, decided_on, declined=True, reason=reason,
                expiration_date=expiration_date,
            ),
            keep_red,
        )
        mine = next(
            (st for st in statuses
             if st.get("code") == definition.code
             and (st.get("system") or "") == (definition.system or "")),
            None,
        )
        keeps_due = (
            bool(mine.get("keeps_due")) if mine is not None
            else decline_keeps_due(patient_id, definition, reason, decided_on, keep_red)
        )
        outcome = "Ineligible" if ineligible else "Declined"
        # Nobody declined an Ineligible consent: no party and no capacity statement.
        consented_by = "" if ineligible else ctx["consented_by"]
        capacity_statement = "" if ineligible else ctx["capacity_statement"]

        paragraphs = parse_statement(definition.verbiage)
        statement_text, statement_sha256 = statement_fingerprint(paragraphs)
        stale = _stale_statement(body, statement_sha256, definition.code, patient_id)
        if stale:
            return stale
        unprintable = _unprintable_record(statement_text, [], capacity_statement)
        if unprintable:
            return unprintable

        # No method on a declined record: nothing was signed, and "Written" would
        # suggest a signed form exists.
        pdf_b64 = generate_consent_pdf_base64(
            title=title,
            patient_name=ctx["patient_name"],
            patient_dob=ctx["patient_dob"],
            staff_name=ctx["staff_name"],
            date=today,
            statement_paragraphs=paragraphs,
            time=ctx["time_display"],
            consented_by=consented_by,
            method="",
            capacity_statement=capacity_statement,
            outcome=outcome,
            reason=reason["display"] if reason else "",
        )
        pages = pdf_page_count(base64.b64decode(pdf_b64))
        record = RecordPatientConsent(
            patient_id=patient_id,
            consent=ConsentCodingReference(
                system=definition.system, code=definition.code, display=definition.display or ""
            ),
            state=PatientConsentStatus.REJECTED,
            effective_date=decided_on,
            rejection_reason=(
                ConsentCodingReference(
                    system=reason["system"], code=reason["code"], display=reason["display"]
                )
                if reason
                else None
            ),
            document=ConsentDocument(
                filename=_attachment_filename(definition.display, definition.code, today),
                content=pdf_b64,
            ),
        ).apply()

        log.info(
            "ConsentApi: recorded %s consent %s for patient %s, collected by %s"
            % (outcome.lower(), definition.code, patient_id, ctx["staff_name"])
        )
        _store_capture_detail(
            patient_id=patient_id,
            system=definition.system,
            code=definition.code,
            effective_date=today,
            obtained_by_id=str(ctx["staff_id"] or ""),
            obtained_by_name=ctx["staff_name"],
            method="",
            consented_by=consented_by,
            capacity_statement=capacity_statement,
            pages=pages,
            # A decline replaces any same-day recording of this consent, so it
            # clears the signature detail rather than leaving it on a declined row.
            extra={
                "status": "declined",
                "statement_text": statement_text,
                "statement_sha256": statement_sha256,
                "signed_on_device": False,
                "signed_with": "",
                "reused_signature": False,
                "printed_name": "",
                "name_kept": False,
                "reconfirmed": False,
                "reason_system": reason["system"] if reason else "",
                "reason_code": reason["code"] if reason else "",
                "reason_display": reason["display"] if reason else "",
            },
        )
        # The consent is written when Canvas applies the effect, so it comes before
        # the button reload.
        return [
            JSONResponse(
                {
                    "ok": True,
                    "preview": {
                        "code": definition.code,
                        "title": title,
                        "consented_by": consented_by,
                        "method": "",
                        "collected_by": ctx["staff_name"],
                        "date": today,
                        "expiration_date": expiration_date,
                        "declined": True,
                        "pages": pages,
                        "pdf": True,
                        "reason": reason["display"] if reason else "",
                        "ineligible": ineligible,
                        # Still due: the button stays red and the banner stays on.
                        # The same rule as the button, across equivalent consents.
                        "keeps_due": keeps_due,
                    },
                    # Every consent's status after this decline, which can settle or
                    # reopen an equivalent.
                    "consents": statuses,
                },
                status_code=HTTPStatus.OK,
            ),
            record,
        ] + self._reload_effects(patient_id)

    @api.get("/document")
    def document(self) -> list[Response | Effect]:
        """Return the PDF attached to a patient's most recent accepted consent for a
        coding, so the picker's completed cards can open it. Located via the ORM
        (most recent by effective date), then read from FHIR for its
        ``sourceAttachment`` (base64 PDF) — returned as JSON for the browser to view."""
        params = self.request.query_params
        patient_id = _clean_text(params.get("patient_id"), limit=100)
        record_id = _clean_text(params.get("consent_id"), limit=100)
        code = _clean_text(params.get("code"), limit=120)
        system = _clean_text(params.get("system"), limit=200)
        if not patient_id or not (record_id or code):
            return [_error("Missing consent reference.")]

        if record_id:
            # A specific recorded consent (an On File history row). Confirm it
            # belongs to this patient before serving it (guards against loading
            # another patient's consent by id).
            consent_id = (
                PatientConsent.objects.filter(
                    id=record_id, patient__id=patient_id, state__in=RECORDED_STATES
                )
                .values_list("id", flat=True)
                .first()
            )
        else:
            # No specific record: fall back to the most recent for this coding.
            query = PatientConsent.objects.filter(
                patient__id=patient_id, category__code=code, state__in=RECORDED_STATES
            )
            if system:
                query = query.filter(category__system=system)
            consent_id = (
                query.order_by("-effective_date", "-created").values_list("id", flat=True).first()
            )
        if not consent_id:
            return [_error("No recorded consent was found for this patient.")]

        client_id = self.secrets.get("CANVAS_FHIR_CLIENT_ID", "")
        client_secret = self.secrets.get("CANVAS_FHIR_CLIENT_SECRET", "")
        if not client_id or not client_secret:
            return [_error("This plugin isn't fully configured yet — contact your administrator.")]

        try:
            client = CanvasFhir(client_id, client_secret)
            # Use the client's own read(): it acquires/caches the OAuth token and
            # resolves the FHIR base URL. (A raw Http().get with client._get_headers()
            # runs before the token is fetched, so it 401s.)
            resource = client.read("Consent", consent_id) or {}
        except Exception as exc:  # noqa: BLE001 - surface a friendly message, log detail
            log.error("ConsentApi: failed to read Consent %s: %s" % (consent_id, exc))
            return [_error("We couldn't load the consent document.")]

        attachment = resource.get("sourceAttachment") or {}
        pdf_b64 = attachment.get("data") or ""
        source_url = attachment.get("url") or ""
        if not pdf_b64 and source_url:
            # Canvas returns the stored file behind a URL rather than inline base64.
            # When it's a FHIR Binary reference, read it via the public client (which
            # handles auth) — the sandbox blocks the client's private _get_headers(),
            # so we can't hand-roll an authenticated raw request.
            # A Binary reference is read by id via the SDK client, which always talks
            # to this instance — safe regardless of the URL's host.
            match = re.search(r"/Binary/([^/?#]+)", source_url)
            customer = (getattr(self, "environment", None) or {}).get("CUSTOMER_IDENTIFIER", "")
            try:
                if match:
                    binary = client.read("Binary", match.group(1)) or {}
                    pdf_b64 = binary.get("data") or ""
                if not pdf_b64 and _is_trusted_fhir_host(source_url, customer):
                    # A Canvas-hosted attachment URL on THIS instance — needs the OAuth
                    # bearer. Only fetched (and only tokened) for a trusted host, so a
                    # tampered Consent can't redirect our credentials elsewhere.
                    token = _fhir_access_token(source_url, client_id, client_secret)
                    headers = {"Authorization": "Bearer %s" % token} if token else {}
                    binresp = Http().get(source_url, headers=headers)
                    binresp.raise_for_status()
                    pdf_b64 = base64.b64encode(binresp.content).decode()
                elif not pdf_b64 and source_url:
                    log.warning(
                        "ConsentApi: refusing off-instance attachment URL for Consent %s (host=%s)"
                        % (consent_id, _url_host(source_url))
                    )
            except Exception as exc:  # noqa: BLE001
                log.error("ConsentApi: failed to fetch Consent %s document: %s" % (consent_id, exc))
        if not pdf_b64:
            # Log the actual shape (minus the data blob) so we can see where Canvas put the document.
            shape = {k: ("<%d chars>" % len(v or "") if k == "data" else v) for k, v in attachment.items()}
            log.warning(
                "ConsentApi: Consent %s returned no document. resource keys=%s; sourceAttachment=%s"
                % (consent_id, sorted(resource.keys()), shape)
            )
            return [_error("This consent doesn't have an attached document.")]
        return [
            JSONResponse(
                {"ok": True, "pdf_base64": pdf_b64, "filename": attachment.get("title") or "consent.pdf"},
                status_code=HTTPStatus.OK,
            )
        ]

    def _error(self, message):
        # Retained for backwards compatibility with earlier call sites/tests.
        return _error(message)


# --------------------------------------------------------------------------- #
# Admin CRUD over ConsentDefinition (Consent Settings UI).
# --------------------------------------------------------------------------- #

# Boolean workflow flags an admin may toggle through the API.
_BOOL_FIELDS = (
    "method_enabled",
    "obtained_by_enabled",
    "capacity_enabled",
    "required",
    "active",
    "allow_device_signature",
    "allow_ineligible",
)


# Human labels for the coding's expiration rule enum (shown read-only).
_EXPIRATION_LABELS = {
    "never": "Never",
    "in_one_year": "Expires one year after acceptance",
    "end_of_year": "Expires at end of year",
}


def _validated_satisfied_by(raw, system, code):
    """Clean and validate the equivalent-codings list submitted for a consent.

    Keeps only entries that (a) name a Patient Consent Coding that actually exists in
    Canvas admin and (b) are not the consent's own ``(system, code)`` — a consent
    can't be its own equivalent. Identity is the full pair (codes may be empty).
    ``display`` is re-derived authoritatively from the coding so the stored label
    stays current. Returns a cleaned ``[{system, code, display}]`` list."""
    entries = normalize_satisfied_by(raw)
    if not entries:
        return []
    coding_display = {
        (c.system or "", c.code or ""): (c.display or c.code or "")
        for c in PatientConsentCoding.objects.all()
    }
    own = (system, code)
    out = []
    for entry in entries:
        pair = (entry["system"], entry["code"])
        if pair == own or pair not in coding_display:
            continue
        out.append({"system": pair[0], "code": pair[1], "display": coding_display[pair]})
    return out


def _unprintable_error(body):
    """A message when consent text that prints on the PDF has characters the PDF
    can't print (it would show "?"), or ``None``. The PDF is the signed record, so
    it must read exactly like the screen."""
    checks = [("The consent text", body.get("verbiage") or "")]
    checks.append(("The patient capacity statement", body.get("capacity_patient_template") or ""))
    checks.append(
        ("The representative capacity statement", body.get("capacity_representative_template") or "")
    )
    for question in normalize_questions(body.get("questions")):
        checks.append(("A question", question.get("prompt") or ""))
    for label, text in checks:
        bad = unprintable_chars(text)
        if bad:
            return "%s has characters the PDF can't print: %s. Replace them, then save again." % (
                label,
                " ".join(bad),
            )
    return None


def serialize_definition(defn):
    """Serialize a ConsentDefinition for the admin UI."""
    return {
        "dbid": defn.dbid,
        "code": defn.code,
        "system": defn.system,
        "display": defn.display,
        "verbiage": defn.verbiage,
        "method_enabled": bool(defn.method_enabled),
        "obtained_by_enabled": bool(defn.obtained_by_enabled),
        "capacity_enabled": bool(defn.capacity_enabled),
        "method_options": normalize_method_options(defn.method_options),
        "capacity_patient_template": defn.capacity_patient_template,
        "capacity_representative_template": defn.capacity_representative_template,
        "questions": defn.questions or [],
        "satisfied_by": defn.satisfied_by or [],
        "required": bool(defn.required),
        "allow_device_signature": bool(getattr(defn, "allow_device_signature", False)),
        "allow_ineligible": bool(getattr(defn, "allow_ineligible", False)),
        "active": bool(defn.active),
        "sort_order": defn.sort_order,
    }


def serialize_coding(coding, configured=False):
    """Serialize a Patient Consent Coding (read-only identity + metadata)."""
    rule = coding.expiration_rule
    rule = getattr(rule, "value", rule)  # enum -> its string value if needed
    return {
        "code": coding.code,
        "system": coding.system,
        "display": coding.display or coding.code,
        "user_selected": bool(getattr(coding, "user_selected", False)),
        "expiration_rule": rule or "",
        "expiration_label": _EXPIRATION_LABELS.get(rule, rule or ""),
        "is_mandatory": bool(getattr(coding, "is_mandatory", False)),
        "is_proof_required": bool(getattr(coding, "is_proof_required", False)),
        "show_in_patient_portal": bool(getattr(coding, "show_in_patient_portal", False)),
        "summary": getattr(coding, "summary", "") or "",
        "configured": configured,
    }


def render_admin_page(_default_system=""):
    """Render the Consent Settings page HTML.

    Inlines the already-configured consent workflows. The available Patient
    Consent Codings are fetched by the page from
    ``/admin/codings`` (so this read stays on the SimpleAPI handler). Served by the
    URL-accessible ``/admin/settings`` page endpoint.
    """
    definitions = ConsentDefinition.objects.all().order_by("sort_order", "display")
    return render_to_string(
        "templates/admin.html",
        {
            "consents_json": json.dumps([serialize_definition(d) for d in definitions]),
            "method_options_json": json.dumps(list(METHOD_OPTIONS)),
            "default_capacity_patient": DEFAULT_CAPACITY_PATIENT,
            "default_capacity_representative": DEFAULT_CAPACITY_REPRESENTATIVE,
            "practice_json": json.dumps(practice_settings()),
            "decline_json": json.dumps(decline_options()["codings"]),
        },
    )


def render_banners_page():
    """Render the admin-only "Refresh consent banners" page."""
    return render_to_string("templates/banners.html", {})


def _banner_plan():
    """Return ``(needy, bannered)``: the set of active patients that should have a
    banner (missing a required consent) and the set that currently carry ours."""
    needy = patients_missing_required()
    bannered = set(
        BannerAlert.objects.filter(key=BANNER_KEY, status="active")
        .values_list("patient__id", flat=True)
        .iterator(chunk_size=1000)  # stream: could be many bannered patients
    )
    return needy, bannered


_NOT_AUTHORIZED_HTML = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
    "<title>Consent Settings</title></head>"
    "<body style=\"margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',"
    "Roboto,Helvetica,Arial,sans-serif;color:#1f2933;display:flex;align-items:center;"
    "justify-content:center;min-height:100vh;background:#fff;\">"
    "<div style='text-align:center;max-width:420px;padding:24px;'>"
    "<h1 style='font-size:20px;margin:0 0 8px;'>You don&rsquo;t have access</h1>"
    "<p style='color:#6b7280;font-size:14px;margin:0;'>Consent Settings is limited to "
    "authorized users. Ask your administrator to add your staff ID to the plugin&rsquo;s "
    "CONSENT_ADMIN_USERS list.</p>"
    "<p style='color:#6b7280;font-size:14px;margin:12px 0 0;'>Your staff ID: "
    "<code style='color:#1f2933;user-select:all;'>%s</code></p></div></body></html>"
)


def _not_authorized(staff_id):
    """The "You don't have access" page, showing the staff member's own id."""
    shown = normalize_staff_id(staff_id)
    shown = re.sub(r"[^0-9a-z]", "", shown) or "unknown"
    return HTMLResponse(_NOT_AUTHORIZED_HTML % shown, status_code=HTTPStatus.FORBIDDEN)


class ConsentAdminApi(StaffSessionAuthMixin, SimpleAPI):
    PREFIX = "/admin"

    def _is_admin(self) -> bool:
        """Whether the logged-in staff may use Consent Settings (CONSENT_ADMIN_USERS)."""
        staff_id = self.request.headers.get("canvas-logged-in-user-id", "")
        return is_consent_admin(staff_id, self.secrets.get("CONSENT_ADMIN_USERS", ""))

    def _banners_enabled(self) -> bool:
        """Whether the banner feature is on (CONSENT_BANNERS_ENABLED, default on).
        When off, the backfill treats *no* patient as needing a banner, so a refresh
        removes every banner the plugin placed and adds none."""
        return banners_enabled(self.secrets.get("CONSENT_BANNERS_ENABLED", ""))

    @api.get("/settings")
    def settings_page(self) -> list[Response | Effect]:
        """Serve the Consent Settings page at a stable URL
        (``/plugin-io/api/consent_capture/admin/settings``) so authorized staff can
        open it from the chart wrench or the plugin's admin description."""
        if not self._is_admin():
            return [_not_authorized(self.request.headers.get("canvas-logged-in-user-id", ""))]
        html = render_admin_page(self.secrets.get("CONSENT_SYSTEM", ""))
        return [HTMLResponse(html, status_code=HTTPStatus.OK)]

    @api.get("/icon.svg")
    def settings_icon(self) -> list[Response | Effect]:
        """The Consent Settings app drawer icon."""
        return [
            Response(
                render_to_string("assets/settings-icon.svg").encode(),
                status_code=HTTPStatus.OK,
                content_type="image/svg+xml",
                headers={"Cache-Control": "max-age=86400"},
            )
        ]

    @api.get("/banners")
    def banners_page(self) -> list[Response | Effect]:
        """Serve the admin-only banner backfill page. Same access as Settings."""
        if not self._is_admin():
            return [_not_authorized(self.request.headers.get("canvas-logged-in-user-id", ""))]
        return [HTMLResponse(render_banners_page(), status_code=HTTPStatus.OK)]

    @api.post("/banners/preview")
    def banners_preview(self) -> list[Response | Effect]:
        """Dry run: report how many banners would be added/removed, no changes."""
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        needy, bannered = _banner_plan()
        if not self._banners_enabled():
            needy = set()  # feature off: nobody should carry a banner
        return [
            JSONResponse(
                {
                    "ok": True,
                    "add": len(needy - bannered),
                    "remove": len(bannered - needy),
                    "total": len(needy),
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/banners/refresh")
    def banners_refresh(self) -> list[Response | Effect]:
        """Reconcile chart banners across all active patients: add the banner to
        every patient missing a required consent (one keyed effect for all of them)
        and remove it from anyone who no longer needs it."""
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        staff_id = self.request.headers.get("canvas-logged-in-user-id", "")
        needy, bannered = _banner_plan()
        if not self._banners_enabled():
            needy = set()  # feature off: remove every banner, add none
        new_adds = needy - bannered
        stale = bannered - needy

        # One keyed AddBannerAlert per patient (the documented, reliable form;
        # patient_filter with id__in did not apply). Re-applying to already-bannered
        # patients is idempotent and refreshes their copy/placement.
        effects = [add_banner_effect(patient_id) for patient_id in sorted(needy)]
        effects += [remove_banner_effect(patient_id) for patient_id in sorted(stale)]

        log.info(
            "ConsentAdminApi: banner refresh by %s added %d, removed %d"
            % (staff_id or "unknown", len(new_adds), len(stale))
        )
        return [
            JSONResponse(
                {"ok": True, "added": len(new_adds), "removed": len(stale)},
                status_code=HTTPStatus.OK,
            )
        ] + effects

    @api.get("/consents")
    def list_consents(self) -> list[Response | Effect]:
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        definitions = ConsentDefinition.objects.all().order_by("sort_order", "display")
        return [
            JSONResponse(
                {"ok": True, "consents": [serialize_definition(d) for d in definitions]},
                status_code=HTTPStatus.OK,
            )
        ]

    @api.get("/codings")
    def list_codings(self) -> list[Response | Effect]:
        """List every Patient Consent Coding in Canvas, flagged with whether the plugin
        already has a workflow configured for each.

        The full catalog is returned — the ``user_selected`` FHIR flag isn't a reliable
        discriminator here (Canvas sets it on any coding an admin adds, so it tends to
        be True for everything), so both the settings sidebar and the equivalent-consents
        picker draw from the complete set."""
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        configured = {
            (d.system, d.code)
            for d in ConsentDefinition.objects.all()
        }
        codings = list(PatientConsentCoding.objects.all().order_by("display"))
        return [
            JSONResponse(
                {
                    "ok": True,
                    "codings": [
                        serialize_coding(c, (c.system, c.code) in configured)
                        for c in codings
                    ],
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/consents")
    def upsert_consent(self) -> list[Response | Effect]:
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        body = self.request.json() or {}

        code = _clean_text(body.get("code"), limit=120)
        system = _clean_text(body.get("system"), limit=200)
        if not code or not system:
            return [_error("Choose a consent coding to configure.")]

        # The plugin only configures pre-existing codings — never invents one.
        coding = PatientConsentCoding.objects.filter(system=system, code=code).first()
        if coding is None:
            return [
                _error(
                    "That consent coding isn't configured in Canvas admin. "
                    "Choose an available coding."
                )
            ]

        unprintable = _unprintable_error(body)
        if unprintable:
            return [_error(unprintable)]

        values = {
            "code": code,
            "system": system,
            "display": coding.display or code,  # identity comes from the coding
            "verbiage": body.get("verbiage") or "",
            "capacity_patient_template": body.get("capacity_patient_template") or "",
            "capacity_representative_template": body.get(
                "capacity_representative_template"
            )
            or "",
            "method_options": normalize_method_options(body.get("method_options")),
            "questions": normalize_questions(body.get("questions")),
            "satisfied_by": _validated_satisfied_by(body.get("satisfied_by"), system, code),
        }
        for field in _BOOL_FIELDS:
            if field in body:
                values[field] = bool(body.get(field))
        raw_sort_order = body.get("sort_order")
        if raw_sort_order is not None:
            try:
                values["sort_order"] = int(raw_sort_order)
            except (TypeError, ValueError):
                pass

        # One workflow per coding: match on system+code (or an explicit dbid).
        defn = None
        dbid = body.get("dbid")
        if dbid:
            defn = ConsentDefinition.objects.filter(dbid=dbid).first()
            if defn is None:
                return [_error("That consent configuration no longer exists.")]
        else:
            defn = ConsentDefinition.objects.filter(system=system, code=code).first()

        if defn is None:
            defn = ConsentDefinition.objects.create(**values)
        else:
            # Use a queryset .update() rather than setattr/save: the plugin
            # sandbox guards attribute assignment on model instances
            # (``__guarded_setattr__``), so per-field setattr raises.
            ConsentDefinition.objects.filter(dbid=defn.dbid).update(**values)
            defn = ConsentDefinition.objects.filter(dbid=defn.dbid).first()

        log.info("ConsentAdminApi: saved consent workflow %s (%s)" % (code, defn.dbid))
        return [
            JSONResponse(
                {"ok": True, "consent": serialize_definition(defn)},
                status_code=HTTPStatus.OK,
            )
        ]

    @api.get("/practice-settings")
    def get_practice_settings(self) -> list[Response | Effect]:
        """The practice's "Sign on this device" settings (Practice settings tab)."""
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        return [
            JSONResponse(
                {
                    "ok": True,
                    "settings": practice_settings(),
                    "decline_reasons": decline_options()["codings"],
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/practice-settings")
    def update_practice_settings(self) -> list[Response | Effect]:
        """Save the Practice settings tab. At least one accepted signature stays on."""
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        body = self.request.json() or {}
        values, error = clean_practice_settings(body)
        if error:
            return [_error(error)]
        saved = save_practice_settings(values)
        reasons = clean_decline_reasons(body.get("decline_reasons"))
        if reasons is not None:
            save_decline_reasons(reasons)
        keep_red = clean_keep_red_reasons(body.get("keep_red_reasons"))
        if keep_red is not None:
            save_keep_red_reasons(keep_red)
        staff_id = self.request.headers.get("canvas-logged-in-user-id", "")
        log.info(
            "ConsentAdminApi: practice settings saved by staff %s: %s, decline reasons %s,"
            " keep red %s" % (staff_id or "unknown", saved, reasons, keep_red)
        )
        return [
            JSONResponse(
                {"ok": True, "settings": saved, "decline_reasons": decline_options()["codings"]},
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/consents/delete")
    def delete_consent(self) -> list[Response | Effect]:
        if not self._is_admin():
            return [_error("You don't have access to Consent Settings.")]
        body = self.request.json() or {}
        dbid = body.get("dbid")
        if not dbid:
            return [_error("No consent was specified.")]
        deleted, _ = ConsentDefinition.objects.filter(dbid=dbid).delete()
        if not deleted:
            return [_error("That consent no longer exists.")]
        log.info("ConsentAdminApi: deleted consent definition %s" % dbid)
        return [JSONResponse({"ok": True}, status_code=HTTPStatus.OK)]

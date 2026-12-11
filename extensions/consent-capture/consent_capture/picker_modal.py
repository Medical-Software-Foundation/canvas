"""Build the patient-facing consent picker modal.

Opened by ``ConsentButton``, the "Consents" chart-header button that is always
shown for a patient (red when a required consent is due, gray otherwise).

Kept out of ``service.py`` (which stays data-only) because this layer renders a
template and builds an Effect.
"""

import json

from canvas_sdk.effects.launch_modal import LaunchModalEffect
from canvas_sdk.templates import render_to_string
from canvas_sdk.v1.data import Patient

from logger import log

from consent_capture.constants import METHOD_OPTIONS, NO_STATEMENT_NOTE
from consent_capture.pdf import latin_letters_without_plain_form
from consent_capture.service import (
    consent_records,
    decline_options,
    is_consent_admin,
    keep_red_from_codings,
    picker_items,
    practice_settings,
)

# The Consent Settings page URL (served by ConsentAdminApi); opened from the wrench.
SETTINGS_URL = "/plugin-io/api/consent_capture/admin/settings"


def _patient_name_dob(patient_id):
    """Return ``(name, dob_iso)`` for the patient, or empty strings."""
    if not patient_id:
        return "", ""
    row = (
        Patient.objects.filter(id=patient_id)
        .values_list("first_name", "last_name", "suffix", "birth_date")
        .first()
    )
    if not row:
        return "", ""
    # Includes the suffix: the signing screen's name check compares it.
    name = " ".join(n for n in (row[0], row[1], row[2]) if n)
    dob = row[3].isoformat() if row[3] else ""
    return name, dob


def build_picker_modal(patient_id, staff_id, secrets):
    """Render the consent picker and return an (un-applied) ``LaunchModalEffect``.

    The caller applies it (the button returns ``[effect.apply()]``; the app returns
    ``effect.apply()``). ``is_admin`` gates the in-modal Settings gear for the
    logged-in staff; ``secrets`` supplies the ``CONSENT_ADMIN_USERS`` allow-list.
    """
    decline = decline_options()
    # The kept-red reasons come with the decline reasons, so they're read once.
    items = picker_items(patient_id, keep_red=keep_red_from_codings(decline["codings"]))
    records = consent_records(patient_id)
    patient_name, patient_dob = _patient_name_dob(patient_id)
    admin_users = (secrets or {}).get("CONSENT_ADMIN_USERS", "")
    is_admin = is_consent_admin(staff_id, admin_users)

    log.info(
        "consent picker opened for patient %s by staff %s (%d consents, %d records)"
        % (patient_id, staff_id, len(items), len(records))
    )

    html = render_to_string(
        "templates/picker.html",
        {
            "patient_id": patient_id,
            "patient_name": patient_name,
            "patient_dob": patient_dob,
            "consents_json": json.dumps(items),
            "records_json": json.dumps(records),
            "method_options_json": json.dumps(list(METHOD_OPTIONS)),
            "practice_json": json.dumps(practice_settings()),
            # Reasons for declining, and the Ineligible coding when it's offered.
            "decline_json": json.dumps({k: v for k, v in decline.items() if k != "codings"}),
            # Letters the PDF can't print even folded; the signing screen checks names
            # against the same list the server uses.
            "no_fold": latin_letters_without_plain_form(),
            "no_statement_note": NO_STATEMENT_NOTE,
            "is_admin": is_admin,
            "settings_url": SETTINGS_URL,
        },
    )
    # Not dismissible: a tap outside the window or Escape never closes it, so the signer
    # can't close it by accident while holding the device. Staff close it with its X.
    return LaunchModalEffect(
        target=LaunchModalEffect.TargetType.DEFAULT_MODAL,
        content=html,
        title="Consents",
        dismissible=False,
    )

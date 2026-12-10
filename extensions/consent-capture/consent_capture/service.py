"""Shared helpers for reading consent definitions and their on-file status.

Used by both the chart button (to build the picker) and the capture endpoint (to
resolve a definition authoritatively by code). Kept free of handler/UI concerns
so it is straightforward to unit-test.
"""

import re
from datetime import date, datetime, timezone

from canvas_sdk.v1.data import (
    Patient,
    PatientConsent,
    PatientConsentCoding,
    PatientConsentRejectionCoding,
)

from logger import log

from consent_capture.constants import (
    ACCEPTED_STATES,
    DECLINED_STATES,
    METHOD_OPTIONS,
    RECORDED_STATES,
    normalize_method_options,
    parse_statement,
)
from consent_capture.models import (
    ConsentCaptureDetail,
    ConsentDefinition,
    ConsentPracticeSettings,
)
from consent_capture.signing import SIGNED_WITH_LABELS, questions_fingerprint, statement_fingerprint


def expiration_date_for(system, code, effective_iso):
    """The expiration date Canvas sets on a consent recorded on ``effective_iso``,
    from the coding's expiration rule, as ISO ``YYYY-MM-DD``, or "" when it never
    expires. Mirrors Canvas: one year later (Feb 29 moves to Feb 28), or the end of
    the effective date's year. Lets the done screen show the date before the
    Consents window reloads."""
    rule = (
        PatientConsentCoding.objects.filter(system=system, code=code)
        .values_list("expiration_rule", flat=True)
        .first()
    )
    rule = getattr(rule, "value", rule)
    try:
        effective = date.fromisoformat(effective_iso)
    except (TypeError, ValueError):
        return ""
    if rule == "in_one_year":
        try:
            return effective.replace(year=effective.year + 1).isoformat()
        except ValueError:  # Feb 29 with no Feb 29 next year
            return effective.replace(year=effective.year + 1, day=28).isoformat()
    if rule == "end_of_year":
        return date(effective.year, 12, 31).isoformat()
    return ""


def active_definitions():
    """Return active consent definitions ordered for display."""
    return list(
        ConsentDefinition.objects.filter(active=True).order_by("sort_order", "display")
    )


def inactive_definitions():
    """Return inactive consent definitions ordered for display. These can't be
    recorded; any consent already on file for one still appears under "On File"
    because that history is built from records, not definitions (see
    ``consent_records``)."""
    return list(
        ConsentDefinition.objects.filter(active=False).order_by("sort_order", "display")
    )


def definition_by_code(code, system=""):
    """Return the active ConsentDefinition matching ``code`` (and ``system`` when
    given), or ``None``. System is matched when provided so two codings that
    share a code across systems stay distinct.

    ``code`` may be empty: some codings carry their identity entirely in ``system``
    (no code configured in Canvas admin), so resolve on ``system`` alone in that
    case. Returns ``None`` only when neither a code nor a system is supplied."""
    code = code or ""
    system = system or ""
    if not code and not system:
        return None
    filters = {"active": True}
    if code:
        filters["code"] = code
    if system:
        filters["system"] = system
    return ConsentDefinition.objects.filter(**filters).order_by("sort_order").first()


def _iso_date(value):
    """Format a date/datetime as an ISO ``YYYY-MM-DD`` string (or '')."""
    if not value:
        return ""
    date = getattr(value, "date", None)
    return (date() if callable(date) else value).isoformat()


def _expiry_active(expired_date, now):
    """Whether ``expired_date`` is still in the future relative to ``now`` (an aware
    UTC datetime), i.e. the consent has not expired.

    Canvas may store the expiry as a plain ``date`` or as a ``datetime`` (naive or
    aware), so normalize before comparing — a bare ``date > datetime`` comparison
    raises ``TypeError``. ``None`` means it never expires (always active)."""
    if expired_date is None:
        return True
    if isinstance(expired_date, datetime):
        if expired_date.tzinfo is None:
            expired_date = expired_date.replace(tzinfo=timezone.utc)
        return expired_date > now
    return expired_date > now.date()


def accepted_status(patient_id, codes):
    """Map each of ``codes`` that has an accepted consent on file to a dict:
    ``{"status", "effective_date", "expired_date"}``. ``status`` is ``"active"``
    (``expired_date`` unset — never expires — or still in the future) or ``"expired"``
    (``expired_date`` has passed). Codes with no accepted consent are absent from the
    map. One query for all codes (avoids an N+1 across definitions).

    The most recent consent per code (by ``effective_date``, then by when it was
    recorded, so a same-day accept and decline resolve to the later one) is authoritative — it
    reflects the current state after any renewal, and supplies the dates shown on the
    completed cards. Canvas sets ``expired_date`` from the coding's expiration rule."""
    if not patient_id or not codes:
        return {}
    now = datetime.now(timezone.utc)
    out = {}
    rows = (
        PatientConsent.objects.filter(
            patient__id=patient_id,
            category__code__in=list(codes),
            state__in=ACCEPTED_STATES,
        )
        .values_list("category__code", "effective_date", "expired_date")
        .order_by("-effective_date", "-created")
    )
    for code, effective_date, expired_date in rows:
        if code in out:
            continue  # keep the most recent (rows are newest-first)
        active = _expiry_active(expired_date, now)
        out[code] = {
            "status": "active" if active else "expired",
            "effective_date": _iso_date(effective_date),
            "expired_date": _iso_date(expired_date),
        }
    return out


def accepted_codes(patient_id, codes):
    """Return the set of ``codes`` with an active (accepted and not expired) consent
    on file for the patient."""
    return {
        code for code, info in accepted_status(patient_id, codes).items()
        if info["status"] == "active"
    }


def _satisfying_pairs(defn):
    """The set of ``(system, code)`` pairs that count as this consent being on file:
    the definition's own coding plus every entry in its ``satisfied_by`` list (its
    configured equivalents). Codes may be empty, so identity is the full pair. Used
    so a patient who completed an equivalent consent isn't prompted again."""
    pairs = set()
    system = getattr(defn, "system", "") or ""
    code = getattr(defn, "code", "") or ""
    if system or code:
        pairs.add((system, code))
    for entry in (getattr(defn, "satisfied_by", None) or []):
        if not isinstance(entry, dict):
            continue
        s = str(entry.get("system") or "").strip()
        c = str(entry.get("code") or "").strip()
        if s or c:
            pairs.add((s, c))
    return pairs


def _record_status(state, expired_date, now):
    """"active" | "declined" | "expired" for one recorded consent. A lapsed record is
    "expired" whether it was accepted or declined, so it is asked again."""
    if not _expiry_active(expired_date, now):
        return "expired"
    return "declined" if state in DECLINED_STATES else "active"


def accepted_status_pairs(patient_id, pairs):
    """Like ``accepted_status`` but keyed by the full ``(system, code)`` pair rather
    than the bare code, so it works when codings share (or lack) a code — some
    codings carry identity only in ``system``. Matches by pair, most-recent-per-pair
    wins, one query. Returns ``{(system, code): {status, effective_date,
    expired_date}}`` for each requested pair that has a recorded consent on file.
    ``status`` is "active" (accepted), "declined" (the patient declined), or
    "expired" (either one, lapsed).

    The pair set is filtered in Python (a patient has few consents) so an empty code
    doesn't collide across codings the way a ``category__code__in`` filter would."""
    if not patient_id or not pairs:
        return {}
    want = set(pairs)
    now = datetime.now(timezone.utc)
    out = {}
    rows = (
        PatientConsent.objects.filter(
            patient__id=patient_id,
            state__in=RECORDED_STATES,
        )
        .values_list(
            "category__system",
            "category__code",
            "effective_date",
            "expired_date",
            "state",
            "rejection_reason__display",
            "rejection_reason__system",
            "rejection_reason__code",
            "created",
        )
        .order_by("-effective_date", "-created")
    )
    for (
        system, code, effective_date, expired_date, state, rejection,
        rejection_system, rejection_code, created,
    ) in rows:
        pair = (system or "", code or "")
        if pair not in want or pair in out:
            continue  # keep the most recent (rows are newest-first)
        status = _record_status(state, expired_date, now)
        out[pair] = {
            "status": status,
            "effective_date": _iso_date(effective_date),
            "expired_date": _iso_date(expired_date),
            # A decline's reason, so the list tags an Ineligible one as Ineligible.
            "reason": (rejection or "") if status == "declined" else "",
            # The reason's full identity, matched against the practice's
            # "Keep the Consents button red" reasons.
            "reason_key": (
                reason_key(rejection_system, rejection_code, rejection)
                if status == "declined"
                else None
            ),
            # Which decision is newer, across equivalent codings.
            "order": _decision_order(effective_date, created),
        }
    return out


def _decision_order(effective_date, created):
    """Sort key for "which recorded decision is newer": the consent's date, then
    when it was recorded. Canvas orders a coding's records the same way."""

    def iso(value):
        return value.isoformat() if value else ""

    return (iso(effective_date), iso(created))


def _kept_red(info, keep_red):
    """Whether ``info`` is a decline for a reason the practice keeps red (never
    Ineligible)."""
    return bool(
        info.get("status") == "declined"
        and not is_ineligible_display(info.get("reason", ""))
        and info.get("reason_key") in keep_red
    )


def _combined_status(freshness_by_pair, pairs, keep_red=frozenset()):
    """On-file status across an equivalence set: an active consent on any pair
    wins; otherwise the newest decline (by ``order``), so a later decline for a
    reason the practice keeps red reopens an earlier settled one and the other way
    round, as the banner backfill counts it; otherwise an expired one; otherwise
    not on file. Returns an info dict shaped like ``accepted_status_pairs`` values,
    or ``{}`` when none of the pairs is on file."""
    # sorted: the same pick every time on a tie
    infos = [freshness_by_pair[p] for p in sorted(pairs) if freshness_by_pair.get(p)]
    for info in infos:
        if info.get("status") == "active":
            return info
    declined = [i for i in infos if i.get("status") == "declined"]
    if declined:
        # Newest wins; on a tie (same date and time), the decline that settles it.
        return max(
            declined,
            key=lambda i: (tuple(i.get("order") or ("", "")), not _kept_red(i, keep_red)),
        )
    expired = [i for i in infos if i.get("status") == "expired"]
    return expired[0] if expired else {}


def decline_keeps_due(patient_id, definition, reason, decided_on, keep_red=None):
    """Whether a decline about to be recorded leaves ``definition`` still due, by the
    same rule as the red button: computed across its equivalence set with this
    decline counted as the newest record on its own coding (the decline date check
    refuses any earlier date). False unless the consent is required and ``reason``
    is one the practice keeps red."""
    if not getattr(definition, "required", False) or not reason or not reason.get("keep_red"):
        return False
    pairs = _satisfying_pairs(definition)
    freshness = accepted_status_pairs(patient_id, pairs)
    pending = pending_decision(definition, decided_on, declined=True, reason=reason)
    freshness.update(pending)
    if keep_red is None:
        keep_red = keep_red_reason_keys()
    return _kept_red(_combined_status(freshness, pairs | set(pending), keep_red), keep_red)


def consent_records(patient_id):
    """Every recorded (accepted or declined) consent *record* for the patient — one entry per
    recording, NOT deduped by coding — so the hub's "On File" section can show the
    patient's full consent history, including repeats of the same consent with
    different date ranges. Regardless of coding, so consents recorded outside the
    picker (or on codings the plugin doesn't manage) are surfaced read-only too.

    Each entry carries the record's own ``id`` (the FHIR Consent id, used to open
    that exact document), coding identity, dates, ``status`` ("active" or "declined"
    when unexpired, else "expired"), and the plugin-captured detail (who obtained it,
    method, who consented, capacity statement, how a device signature was made)
    joined from ``ConsentCaptureDetail``. Newest first."""
    if not patient_id:
        return []
    now = datetime.now(timezone.utc)
    details = _capture_details(patient_id)
    rows = (
        PatientConsent.objects.filter(
            patient__id=patient_id,
            state__in=RECORDED_STATES,
        )
        .values_list(
            "id",
            "category__code",
            "category__system",
            "category__display",
            "effective_date",
            "expired_date",
            "state",
            "rejection_reason__display",
        )
        .order_by("-effective_date", "-created")
    )
    out = []
    for record_id, code, system, display, effective_date, expired_date, state, rejection in rows:
        # Identity is the (system, code) pair; some codings carry it in system alone
        # (empty code), so only skip records with neither.
        if not code and not system:
            continue
        status = _record_status(state, expired_date, now)
        eff_iso = _iso_date(effective_date)
        detail = details.get((system or "", code or "", eff_iso), {})
        # Use the plugin's saved detail only when it describes this decision: a
        # same-day change made elsewhere (a decline on the Profile tab after an
        # acceptance here) must not show the earlier decision's method or party.
        if detail and detail.get("declined") != (state in DECLINED_STATES):
            detail = {}
        out.append(
            {
                "id": str(record_id),
                "code": code or "",
                "system": system or "",
                "display": display or code or system,
                "status": status,
                "on_file": status == "active",
                "effective_date": eff_iso,
                "expiration_date": _iso_date(expired_date),
                "obtained_by": detail.get("obtained_by", ""),
                "method": detail.get("method", ""),
                "consented_by": detail.get("consented_by", ""),
                "capacity_statement": detail.get("capacity_statement", ""),
                "pages": detail.get("pages", 0),
                "signature": detail.get("signature", ""),
                # The decline reason, from Canvas (also set for declines recorded on
                # the profile tab) or else the plugin's own record.
                "reason": (rejection or detail.get("reason", "")) if state in DECLINED_STATES else "",
                "ineligible": state in DECLINED_STATES
                and is_ineligible_display(rejection or detail.get("reason", "")),
            }
        )
    return out


def _capture_details(patient_id):
    """Map ``(system, code, effective_date)`` -> the plugin-stored capture detail for
    the patient (who obtained it, method, who consented, capacity statement). One
    query; used to enrich the read-only On File history. Empty when none stored (e.g.
    consents recorded outside this plugin)."""
    if not patient_id:
        return {}
    rows = ConsentCaptureDetail.objects.filter(patient_id=patient_id).values_list(
        "system",
        "code",
        "effective_date",
        "obtained_by_name",
        "method",
        "consented_by",
        "capacity_statement",
        "pages",
        "signed_on_device",
        "signed_with",
        "reason_display",
        "status",
    )
    out = {}
    for (
        system, code, eff, obtained_by, method, consented_by, capacity, pages,
        signed_on_device, signed_with, reason, status,
    ) in rows:
        out[(system or "", code or "", eff or "")] = {
            "obtained_by": obtained_by or "",
            "method": method or "",
            "consented_by": consented_by or "",
            "capacity_statement": capacity or "",
            "pages": int(pages or 0),
            "signature": signature_label(signed_on_device, signed_with),
            "reason": reason or "",
            # Rows written before status existed read as None and mean accepted.
            "declined": status == "declined",
        }
    return out


def signature_label(signed_on_device, signed_with):
    """How a device signature reads in the plugin's screens ("Signed on this device
    (finger or stylus)"), or '' when the consent wasn't signed on the device."""
    if not signed_on_device:
        return ""
    return SIGNED_WITH_LABELS.get(signed_with or "", "Signed on this device")


def _picker_item(d, info, is_active, keep_red=frozenset(), equivalent_on_file=False):
    """Build one picker payload dict for a definition + its most-recent on-file
    ``info``. Drives the hub's action rows (Required / Optional) and the red chart
    button; the read-only "On File" history is built separately from
    ``consent_records``. ``keep_red`` is the set of ``reason_key`` tuples whose
    declines stay due (see ``keep_red_reason_keys``)."""
    state = info.get("status")
    # "on_file" (active) | "declined" (the patient declined) | "expired" (lapsed) |
    # "needed" (never recorded)
    status = {"active": "on_file", "declined": "declined", "expired": "expired"}.get(
        state, "needed"
    )
    ineligible = status == "declined" and is_ineligible_display(info.get("reason", ""))
    paragraphs = parse_statement(d.verbiage)
    return {
        "code": d.code,
        "system": d.system,
        "display": d.display or d.code,
        "paragraphs": paragraphs,
        # Sent back when recording, so the server can refuse a consent whose text
        # changed after the signer was shown it.
        "statement_sha256": statement_fingerprint(paragraphs)[1],
        "questions_sha256": questions_fingerprint(d.questions or []),
        "method_enabled": bool(d.method_enabled),
        "obtained_by_enabled": bool(d.obtained_by_enabled),
        "capacity_enabled": bool(d.capacity_enabled),
        "method_options": normalize_method_options(d.method_options) or list(METHOD_OPTIONS),
        "questions": d.questions or [],
        "required": bool(d.required),
        "allow_device_signature": bool(getattr(d, "allow_device_signature", False)),
        "allow_ineligible": bool(getattr(d, "allow_ineligible", False)),
        "active": is_active,
        "on_file": status == "on_file",
        "status": status,
        "effective_date": info.get("effective_date", ""),
        "expiration_date": info.get("expired_date", ""),
        "reason": info.get("reason", "") if status == "declined" else "",
        "ineligible": ineligible,
        # A decline whose reason the practice keeps red: still due, so it counts
        # in the Required number and keeps the button red and the banner on.
        "keeps_due": bool(d.required and _kept_red(info, keep_red)),
        # An equivalent consent is accepted, so a decline of this one still leaves it
        # settled: the decline step says the button clears.
        "equivalent_on_file": bool(equivalent_on_file),
    }


def picker_items(patient_id, keep_red=None, pending=None):
    """Build the *action* payload the picker renders: one dict per active
    (recordable) definition, with its most-recent on-file status. This drives the
    Required / Optional sections and the red chart button (``needs_any``).

    On-file status is computed across each definition's *equivalence set* (its own
    coding plus any configured ``satisfied_by`` codings), by the full
    ``(system, code)`` pair — so a definition with an empty code is still evaluated,
    and a patient who has an equivalent consent on file is treated as done. All
    definitions' pairs are resolved in one query.

    The read-only "On File" history is built separately (see ``consent_records``),
    so recorded consents — including repeats and consents on codings the plugin
    doesn't manage — are listed there rather than here.

    ``keep_red`` is the kept-red reason set when the caller already has it.
    ``pending`` is ``pending_decision()`` for a consent recorded in this request."""
    active = active_definitions()
    all_pairs = set()
    for d in active:
        all_pairs |= _satisfying_pairs(d)
    freshness = accepted_status_pairs(patient_id, all_pairs)
    if pending:
        freshness.update(pending)
    if keep_red is None:
        keep_red = keep_red_reason_keys()
    items = []
    for d in active:
        pairs = _satisfying_pairs(d)
        own = _own_pair(d)
        equivalent_on_file = any(
            (freshness.get(p) or {}).get("status") == "active" for p in pairs if p != own
        )
        items.append(
            _picker_item(
                d, _combined_status(freshness, pairs, keep_red), True, keep_red,
                equivalent_on_file,
            )
        )
    return items


def _own_pair(definition):
    return (getattr(definition, "system", "") or "", getattr(definition, "code", "") or "")


def pending_decision(definition, decided_on, declined=False, reason=None):
    """``{pair: info}`` for a consent recorded in this request but not yet readable
    (Canvas applies the decline effect after the response), shaped like
    ``accepted_status_pairs`` values and counted as the newest record on its own
    coding. ``reason`` is a decline's rejection coding, when it has one."""
    order = (decided_on.isoformat(), "\uffff")  # recorded now: newest that day
    if not declined:
        info = {"status": "active", "reason": "", "reason_key": None, "order": order}
    else:
        info = {
            "status": "declined",
            "reason": reason["display"] if reason else "",
            "reason_key": (
                reason_key(reason["system"], reason["code"], reason["display"]) if reason else None
            ),
            "order": order,
        }
    return {_own_pair(definition): info}


# The fields of a picker item that change when a consent is recorded.
STATUS_FIELDS = (
    "code", "system", "status", "on_file", "reason", "ineligible", "keeps_due",
    "equivalent_on_file", "effective_date", "expiration_date",
)


def consent_statuses(patient_id, pending=None, keep_red=None):
    """Every active consent's status after a recording, so the window updates the
    consents an equivalent settles or reopens, not only the one just recorded."""
    return [
        {k: item.get(k) for k in STATUS_FIELDS}
        for item in picker_items(patient_id, keep_red=keep_red, pending=pending)
    ]


def keep_red_from_codings(codings):
    """The kept-red ``reason_key`` set from ``decline_options()["codings"]``, so a
    caller that already has them doesn't read the settings again."""
    return {_coding_key(c) for c in codings if c.get("keep_red")}


def is_required_and_due(item):
    """Whether a picker item is a required consent that is still due: never
    recorded, expired, or declined for a reason the practice keeps red ("Keep the
    Consents button red" on the Practice settings tab). Any other decline has been
    asked and answered, so it isn't due. The one rule behind the red chart button
    and the chart banner."""
    if not item.get("required") or item.get("on_file"):
        return False
    if item.get("status") == "declined":
        return bool(item.get("keeps_due"))
    return True


def has_incomplete_required(patient_id):
    """Whether the patient has at least one required consent still due (see
    ``is_required_and_due``). Drives the red chart button's visibility and the
    profile banner alert, so both mean the same thing."""
    return any(is_required_and_due(item) for item in picker_items(patient_id))


def is_eligible_patient(patient_id):
    """Whether the patient exists, is active, and is not deceased. The banner and
    the red chart button never surface on inactive or deceased patients.

    ``deceased`` is unset (None) for living patients, so exclude only where it is
    explicitly True rather than filtering ``deceased=False`` (which would drop the
    unset ones)."""
    if not patient_id:
        return False
    return (
        Patient.objects.filter(id=patient_id, active=True)
        .exclude(deceased=True)
        .exists()
    )


def _latest_decisions_for_pair(system, code, now, keep_red=frozenset()):
    """``{patient_id: (kind, order)}`` for each patient whose most-recent recorded
    consent (accepted or declined) for the ``(system, code)`` pair is still active
    (unexpired). ``kind`` is "active" (accepted), "settled" (declined for a reason
    that settles it), or "kept" (declined for a reason in ``keep_red``, the
    practice's "Keep the Consents button red" reasons, never Ineligible); ``order``
    is ``_decision_order``. One query; most-recent-per-patient wins. Matches on the
    full pair (tolerating an empty code) so equivalents that lack a code are still
    counted and empty codes don't collide across codings."""
    rows = (
        PatientConsent.objects.filter(
            category__system=system, category__code=code, state__in=RECORDED_STATES
        )
        .values_list(
            "patient__id",
            "effective_date",
            "expired_date",
            "state",
            "rejection_reason__system",
            "rejection_reason__code",
            "rejection_reason__display",
            "created",
        )
        .order_by("patient__id", "-effective_date", "-created")
        .iterator(chunk_size=1000)  # stream: this can be a large table
    )
    out, seen = {}, set()
    for (
        patient_id, effective_date, expired_date, state,
        rejection_system, rejection_code, rejection, created,
    ) in rows:
        if patient_id in seen:
            continue  # rows are newest-first per patient; keep the first (latest)
        seen.add(patient_id)
        if not _expiry_active(expired_date, now):
            continue
        if state not in DECLINED_STATES:
            kind = "active"
        elif not is_ineligible_display(rejection or "") and (
            reason_key(rejection_system, rejection_code, rejection) in keep_red
        ):
            kind = "kept"  # declined for a kept-red reason: still due
        else:
            kind = "settled"
        out[patient_id] = (kind, _decision_order(effective_date, created))
    return out


def _settles(decisions):
    """Whether a patient's latest decisions across one consent's equivalence set
    settle it, by the rule in ``_combined_status``: any acceptance does; otherwise
    the newest decline decides (on a tie, the one that settles it)."""
    if any(kind == "active" for kind, _order in decisions):
        return True
    newest = max(decisions, key=lambda d: (d[1], d[0] == "settled"))
    return newest[0] == "settled"


def patients_missing_required():
    """Set of active, non-deceased patient ids that are missing at least one
    required consent still due (never recorded, expired, or declined for a reason
    the practice keeps red). Used by the admin banner backfill, which then removes
    the banner from anyone no longer in this set (including patients who became
    inactive or deceased).

    A required consent counts as satisfied when *any* coding in its equivalence set
    (its own coding or a configured ``satisfied_by`` equivalent) is accepted, or
    when the newest decline across the set is for a reason the practice doesn't
    keep red, so this stays consistent with the per-patient rule in
    ``is_required_and_due``.

    Bulk computed for scale: one query for the kept-red reasons (two once any is
    checked), one for eligible patients, plus one per distinct
    ``(system, code)`` pair across the required consents (usually a handful, cached
    and reused across definitions that share an equivalent), rather than evaluating
    each patient. Empty when no required consents are configured."""
    required_defs = [
        d for d in active_definitions() if d.required and _satisfying_pairs(d)
    ]
    if not required_defs:
        return set()
    active_ids = set(
        Patient.objects.filter(active=True)
        .exclude(deceased=True)
        .values_list("id", flat=True)
        .iterator(chunk_size=1000)  # stream: Patient can be a large table
    )
    if not active_ids:
        return set()
    now = datetime.now(timezone.utc)
    keep_red = keep_red_reason_keys()
    # One query per distinct pair, reused across definitions that share an equivalent.
    decisions_by_pair = {}

    def decisions(pair):
        if pair not in decisions_by_pair:
            decisions_by_pair[pair] = _latest_decisions_for_pair(
                pair[0], pair[1], now, keep_red
            )
        return decisions_by_pair[pair]

    # "Satisfied" patients have, for *every* required consent, decisions across that
    # consent's equivalence pairs that settle it (see ``_settles``).
    satisfied = None
    for d in required_defs:
        by_patient = {}
        for pair in _satisfying_pairs(d):
            for patient_id, decision in decisions(pair).items():
                by_patient.setdefault(patient_id, []).append(decision)
        have = {pid for pid, found in by_patient.items() if _settles(found)}
        satisfied = have if satisfied is None else (satisfied & have)
        if not satisfied:
            break
    return active_ids - (satisfied or set())


def normalize_staff_id(value):
    """A staff id in the form the allow-list compares: lower case, no spaces or
    dashes (Canvas staff keys are 32 hex characters; a dashed copy also matches)."""
    return re.sub(r"[\s-]", "", str(value or "")).lower()


def _admin_ids(raw):
    """Parse the CONSENT_ADMIN_USERS plugin variable into a set of staff ids. Entries
    are separated by commas, semicolons, or newlines."""
    if not raw:
        return set()
    ids = (normalize_staff_id(part) for part in re.split(r"[,;\n]+", str(raw)))
    return {staff_id for staff_id in ids if staff_id}


def is_consent_admin(staff_id, allowed_raw):
    """Whether the logged-in staff may open Consent Settings.

    Matched on the staff id only: CONSENT_ADMIN_USERS lists the staff ids of the
    people who manage consents. Names aren't used, so a staff member who shares a
    name with an admin, or whose name is "Root" or "Canvas Support", gets no access.

    Fails closed: an empty/unset allow-list denies everyone (a missing config must
    never open the admin surface). The "You don't have access" page shows the staff
    member's id so they can send it to whoever sets the variable."""
    staff_key = normalize_staff_id(staff_id)
    if not staff_key:
        return False
    allowed = _admin_ids(allowed_raw)
    if not allowed:
        log.warning(
            "CONSENT_ADMIN_USERS is not configured; denying Consent Settings access "
            "to staff %s" % staff_id
        )
        return False
    return staff_key in allowed


# --------------------------------------------------------------------------- #
# Practice settings ("Sign on this device", Practice settings tab)
# --------------------------------------------------------------------------- #

PRACTICE_SETTINGS_KEY = "practice"

# Used until the practice first saves the Practice settings tab, and for any field a
# row written by an older version doesn't carry (it reads as None).
PRACTICE_DEFAULTS = {
    "reuse_signature": False,
    "accept_finger": True,
    "accept_mouse": True,
    "accept_typed": False,
    "ask_printed_name": False,
}


def practice_settings():
    """The practice's signing settings as a dict of booleans (defaults when unset)."""
    row = (
        ConsentPracticeSettings.objects.filter(key=PRACTICE_SETTINGS_KEY)
        .values(*PRACTICE_DEFAULTS.keys())
        .first()
    )
    out = dict(PRACTICE_DEFAULTS)
    for field, value in (row or {}).items():
        if value is not None:
            out[field] = bool(value)
    return out


def clean_practice_settings(raw):
    """Validate a submitted settings dict. Returns ``(values, error)``: booleans for
    every field, or an error when no accepted signature is left on."""
    raw = raw if isinstance(raw, dict) else {}
    # Only a real JSON true turns a setting on; a missing field keeps its default.
    # (A string such as "false" must never read as on.)
    values = {
        field: (raw[field] is True) if field in raw else default
        for field, default in PRACTICE_DEFAULTS.items()
    }
    if not (values["accept_finger"] or values["accept_mouse"] or values["accept_typed"]):
        return None, "Select at least one accepted signature."
    return values, None


def save_practice_settings(values):
    """Upsert the single practice settings row. Uses the queryset upsert pattern
    because per-field ``setattr`` is guarded in the plugin sandbox."""
    updated = ConsentPracticeSettings.objects.filter(key=PRACTICE_SETTINGS_KEY).update(
        **values
    )
    if not updated:
        ConsentPracticeSettings.objects.create(key=PRACTICE_SETTINGS_KEY, **values)
    return practice_settings()


# --------------------------------------------------------------------------- #
# Decline reasons (Practice settings tab) and Ineligible
# --------------------------------------------------------------------------- #

# Canvas creates this rejection coding for declines made in the patient portal.
# Staff don't choose it, so it's left out until a practice chooses otherwise.
PORTAL_REJECTION_CODE = "REJECT_VIA_PORTAL"


def is_ineligible_display(display):
    """Whether a rejection coding's name means the patient is ineligible. The
    plugin finds the Ineligible coding by its name, ignoring capitals and spaces."""
    return (display or "").strip().lower() == "ineligible"


def rejection_codings():
    """The rejection codings Canvas shows ("Toggle displaying rejection reason in
    the UI" on), as ``[{system, code, display}]`` sorted by name."""
    rows = (
        PatientConsentRejectionCoding.objects.filter(user_selected=True)
        .values_list("system", "code", "display")
        .order_by("display")
    )
    # A coding with neither a code nor a name can't be referenced when recording,
    # so it isn't offered.
    return [
        {"system": system or "", "code": code or "", "display": display or code}
        for system, code, display in rows
        if code or display
    ]


def reason_key(system, code, display):
    """How a rejection coding is told apart: system and code, plus the name when the
    code is blank (some instances add codings without a code, so two can share the
    same system and empty code)."""
    system, code = system or "", code or ""
    return (system, code, "" if code else (display or "").strip())


def _coding_key(c):
    return reason_key(c.get("system"), c.get("code"), c.get("display"))


def _saved_decline_reasons():
    """The saved choice as a set of ``reason_key`` tuples, or ``None`` until the
    practice saves it."""
    row = (
        ConsentPracticeSettings.objects.filter(key=PRACTICE_SETTINGS_KEY)
        .values_list("decline_reasons_set", "decline_reasons")
        .first()
    )
    if not row or not row[0]:
        return None
    return {_coding_key(item) for item in (row[1] or []) if isinstance(item, dict)}


def decline_options():
    """What staff can choose when declining.

    Returns ``{codings, reasons, ineligible}``: every displayed rejection coding
    with whether it's chosen and whether it's the Ineligible one (for Consent
    Settings); the chosen reasons other than Ineligible (the Reason list); and the
    Ineligible coding when it exists and is chosen, else ``None``. Every coding
    carries ``keep_red`` ("Keep the Consents button red")."""
    saved = _saved_decline_reasons()
    displayed = rejection_codings()
    keep_red = keep_red_reason_keys(displayed)
    # ``keep_red``: whether a decline for this reason keeps the button red. Never
    # Ineligible.
    codings = [
        dict(c, keep_red=not is_ineligible_display(c["display"]) and _coding_key(c) in keep_red)
        for c in displayed
    ]

    def chosen(c):
        if saved is None:
            return c["code"] != PORTAL_REJECTION_CODE
        return _coding_key(c) in saved

    ineligible = next((c for c in codings if is_ineligible_display(c["display"])), None)
    return {
        "codings": [
            dict(c, chosen=chosen(c), ineligible=c is ineligible) for c in codings
        ],
        "reasons": [c for c in codings if chosen(c) and c is not ineligible],
        "ineligible": ineligible if ineligible is not None and chosen(ineligible) else None,
    }


def allowed_decline_reasons(definition, options):
    """The rejection codings a decline of ``definition`` may be recorded with:
    the chosen reasons, plus Ineligible when the consent allows it."""
    allowed = list(options["reasons"])
    if options["ineligible"] and getattr(definition, "allow_ineligible", False):
        allowed.append(options["ineligible"])
    return allowed


def clean_decline_reasons(raw):
    """Validate a submitted ``[{system, code, display}]`` list against the displayed
    rejection codings. Returns the cleaned list, or ``None`` when ``raw`` isn't a
    list (the setting is left as it is)."""
    if not isinstance(raw, list):
        return None
    known = {_coding_key(c): c for c in rejection_codings()}
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = reason_key(str(item.get("system") or ""), str(item.get("code") or ""), str(item.get("display") or ""))
        if key in known and key not in seen:
            seen.add(key)
            c = known[key]
            out.append({"system": c["system"], "code": c["code"], "display": c["display"]})
    return out


def save_decline_reasons(reasons):
    """Store the chosen decline reasons on the practice settings row."""
    values = {"decline_reasons_set": True, "decline_reasons": reasons}
    updated = ConsentPracticeSettings.objects.filter(key=PRACTICE_SETTINGS_KEY).update(
        **values
    )
    if not updated:
        ConsentPracticeSettings.objects.create(key=PRACTICE_SETTINGS_KEY, **values)


def keep_red_reason_keys(displayed=None):
    """The practice's "Keep the Consents button red" reasons as a set of
    ``reason_key`` tuples. Empty until the practice checks one.

    Only reasons Canvas still displays count: a reason hidden in admin settings has
    no checkbox left to clear it, so it stops keeping the button red. ``displayed``
    is ``rejection_codings()`` when the caller already has it."""
    row = (
        ConsentPracticeSettings.objects.filter(key=PRACTICE_SETTINGS_KEY)
        .values_list("keep_red_reasons", flat=True)
        .first()
    )
    saved = {_coding_key(item) for item in (row or []) if isinstance(item, dict)}
    if not saved:
        return set()  # the default: nothing kept red, no second query
    if displayed is None:
        displayed = rejection_codings()
    return saved & {_coding_key(c) for c in displayed}


def clean_keep_red_reasons(raw):
    """Validate a submitted ``[{system, code, display}]`` list for "Keep the
    Consents button red": known rejection codings only, never Ineligible. Returns
    the cleaned list, or ``None`` when ``raw`` isn't a list (left as it is)."""
    cleaned = clean_decline_reasons(raw)
    if cleaned is None:
        return None
    return [c for c in cleaned if not is_ineligible_display(c["display"])]


def save_keep_red_reasons(reasons):
    """Store the "Keep the Consents button red" reasons on the practice settings row."""
    values = {"keep_red_reasons": reasons}
    updated = ConsentPracticeSettings.objects.filter(key=PRACTICE_SETTINGS_KEY).update(
        **values
    )
    if not updated:
        ConsentPracticeSettings.objects.create(key=PRACTICE_SETTINGS_KEY, **values)

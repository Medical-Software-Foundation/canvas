"""REST API for querying provider availability and managing rules."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from http import HTTPStatus
from typing import Any, Callable

from logger import log

from canvas_sdk.effects import Effect
from canvas_sdk.effects.simple_api import HTMLResponse, JSONResponse, Response
from canvas_sdk.handlers.simple_api import SimpleAPI, StaffSessionAuthMixin, api
from canvas_sdk.templates import render_to_string

from provider_availability.engine.facilities import (
    check_block_facility,
    check_round,
    facility_patient_counts,
    facility_suggestions,
    get_active_facilities,
    get_provider_facilities,
    set_provider_facilities,
)
from provider_availability.engine.round_limits import refresh_provider as refresh_round_limits
from provider_availability.engine.round_limits import refresh_providers as refresh_round_limits_for
from provider_availability.engine.calculator import (
    bookable_rules,
    calculate_available_slots,
    get_available_slots_for_provider,
)
from provider_availability.engine.csv_import import generate_template_csv
from provider_availability.engine.event_sync import (
    build_block_event_effects,
    build_blocks_event_effects,
    build_delete_block_effects,
    build_delete_blocks_effects,
    build_delete_effects,
    build_delete_recurring_block_effects,
    build_provider_lead_time_effects,
    build_recurring_block_sync_effects,
    build_recurring_blocks_resync_effects,
    delete_provider_lead_time_events,
    lead_time_rules,
    sync_provider_availability,
)
from provider_availability.engine.lookups import (
    get_active_locations,
    get_active_providers,
    get_scheduleable_visit_types,
    get_staff_directory,
)
from provider_availability.engine.access import (
    CANVAS_SUPPORT_KEY,
    admin_ids,
    effective_default_access,
    role_names,
    roles_with_active_staff,
    secret_admin_ids,
)
from provider_availability.engine.features import CHOICES, affected_items, apply_feature_change
from provider_availability.engine.settings import (
    ACCESS_LEVELS,
    delete_group,
    get_access_config,
    get_features,
    is_feature_on,
    get_rule_defaults,
    rounds_drawn,
    save_group,
    set_admins,
    set_default_access,
    set_rule_defaults,
)
from provider_availability.api._auth import _canonical_id
from provider_availability.api._auth import current_staff_id as _signed_in_staff_id
from provider_availability.engine.storage import clear_my_view, get_my_view, set_my_view
from provider_availability.engine.expired import expired_summary, list_expired, remove_expired, snooze_expired
from provider_availability.engine.roles import (
    get_available_roles,
    get_effective_schedulable_roles,
    is_provider_type_fallback_active,
    get_schedulable_provider_ids,
    get_schedulable_staff,
)
from provider_availability.engine.models import (
    AdminBlock,
    DateOverride,
    ProviderAvailabilityRule,
    RecurringBlock,
    is_uuid,
)
from provider_availability.engine.overlap import check_override_overlap, check_rule_overlap
from provider_availability.engine.storage import (
    clear_provider_timezone,
    delete_block,
    delete_blocks,
    delete_recurring_block,
    delete_rule_by_id,
    delete_rules_for_provider,
    get_all_blocks,
    get_all_rules,
    get_all_recurring_blocks,
    get_block_by_id,
    get_blocks_by_group,
    get_blocks_for_provider,
    get_all_provider_timezones,
    get_practice_timezone,
    get_provider_timezone,
    get_recurring_block_by_id,
    get_recurring_blocks_by_group,
    get_recurring_blocks_for_provider,
    get_rule_by_id,
    get_rules_by_group,
    get_rules_for_provider,
    get_schedulable_roles,
    save_block,
    save_blocks,
    save_recurring_block,
    save_rule,
    set_practice_timezone,
    set_provider_timezone,
    set_schedulable_roles,
    set_seen_schedulable_ids,
)
from provider_availability.engine.access import Access
from provider_availability.engine.tz_utils import COMMON_TIMEZONES
from provider_availability.engine.provider_resolver import (
    get_provider_displays,
    resolve_provider_id,
    search_providers,
)
from provider_availability.templates.admin_ui import render_admin_page

ACCESS_DENIED_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Access Denied</title>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;600&display=swap" rel="stylesheet">
<style>
body { font-family: 'DM Sans', sans-serif; display: flex; align-items: center;
  justify-content: center; min-height: 100vh; margin: 0; background: #EFF5F7; color: #2c4155; }
.card { background: #fff; border-radius: 14px; padding: 48px; text-align: center;
  box-shadow: 0 4px 16px rgba(13,32,60,0.10); max-width: 420px; }
h1 { font-size: 22px; color: #7C5CFC; margin-bottom: 8px; }
p { font-size: 15px; color: #5e7a8a; }
</style>
</head>
<body>
<div class="card">
  <h1>Access Denied</h1>
  <p>You are not authorized to access the Provider Availability admin panel.
  Contact your administrator to request access.</p>
</div>
</body>
</html>"""


def _enrich_rules(rules: list[ProviderAvailabilityRule]) -> list[dict]:
    """Convert rules to dicts and attach provider_name / provider_npi."""
    if not rules:
        return []
    provider_ids = list({r.provider_id for r in rules})
    displays = get_provider_displays(provider_ids)

    # Build location/visit-type name lookups
    try:
        locations = {loc["id"]: loc["name"] for loc in get_active_locations()}
    except Exception:
        locations = {}
    try:
        visit_types = {vt["id"]: vt["name"] for vt in get_scheduleable_visit_types()}
    except Exception:
        visit_types = {}

    enriched: list[dict] = []
    for r in rules:
        d = r.to_dict()
        info = displays.get(r.provider_id, {})
        d["provider_name"] = info.get("name", "")
        d["provider_npi"] = info.get("npi_number", "")
        d["location_names"] = [locations.get(lid, lid) for lid in r.location_ids]
        d["visit_type_names"] = [visit_types.get(vt, vt) for vt in r.visit_types]
        enriched.append(d)
    return enriched


_VALID_RECURRENCE_FREQUENCIES = ("weekly", "daily")


# Saved rules and blocks have UUID ids. The page puts ids in its click handlers, so an
# id sent in any other shape is refused rather than stored.
_NOT_AN_OBJECT = "The request body must be a JSON object"


def _id_error(body: Any) -> list[Response | Effect] | None:
    """A 400 when the payload isn't an object or its id isn't a UUID; None when it's fine or has no id."""
    if not isinstance(body, dict):
        return [JSONResponse({"error": _NOT_AN_OBJECT}, status_code=HTTPStatus.BAD_REQUEST)]
    value = body.get("id")
    if value in (None, ""):
        return None
    if is_uuid(value):
        return None
    return [JSONResponse({"error": "id must be the id of a saved item"}, status_code=HTTPStatus.BAD_REQUEST)]


def _facility_list() -> list[dict[str, Any]]:
    """Every active facility, for the Facility lists."""
    return list(get_active_facilities())


def _validate_recurrence_payload(body: dict) -> str | None:
    """Validate recurrence_frequency / recurrence_interval / time_windows.

    Returns an error message string, or None if the payload is valid.
    Default frequency is "weekly", default interval is 1 — both backward-compat.
    """
    freq = body.get("recurrence_frequency", "weekly")
    if freq not in _VALID_RECURRENCE_FREQUENCIES:
        return f"recurrence_frequency must be one of {_VALID_RECURRENCE_FREQUENCIES}"
    interval = body.get("recurrence_interval", 1)
    try:
        interval = int(interval)
    except (TypeError, ValueError):
        return "recurrence_interval must be an integer"
    if interval < 1:
        return "recurrence_interval must be >= 1"
    body["recurrence_interval"] = interval

    if freq == "daily":
        time_windows = body.get("time_windows") or []
        if not time_windows:
            return "time_windows is required when recurrence_frequency is 'daily'"
        for w in time_windows:
            if w.get("start", "") >= w.get("end", ""):
                return f"Start time must be before end time ({w.get('start')} >= {w.get('end')})"
    # A repeating series is drawn from its start date, so every-2-weeks stays on
    # the same weeks whenever it is redrawn. Without one it restarted from the
    # day it was redrawn. An end date stays optional.
    start = body.get("effective_start")
    if not start:
        return "Start date is required"
    try:
        date.fromisoformat(str(start))
    except ValueError:
        return "Start date must be YYYY-MM-DD"
    return None


def _access(request: object, secrets: dict | None) -> Access:
    return Access.for_staff(_signed_in_staff_id(request), secrets)


def _check_write_access(
    request: object,
    secrets: dict | None = None,
    provider_ids: Any = None,
    admin_only: bool = False,
) -> list[Response] | None:
    """Return an error response list if the caller may not make this change, else None.

    ``provider_ids`` are the providers the change touches; the caller must be
    able to edit every one of them (see engine.access). ``admin_only`` changes,
    and any call that names no provider, need an admin.
    """
    access = _access(request, secrets)
    ids = {str(p) for p in (provider_ids or []) if p}
    if admin_only or not ids:
        allowed = access.is_admin
        message = "Access denied. Only Provider Availability admins can change this."
    else:
        allowed = access.can_edit_all(ids)
        message = "Access denied. You don't have access to edit availability for this provider."
    if allowed:
        return None
    log.info("access denied: staff=%s admin_only=%s providers=%s", access.staff_id, admin_only, sorted(ids))
    return [JSONResponse({"error": message}, status_code=HTTPStatus.FORBIDDEN)]


def _check_view_access(
    request: object, secrets: dict | None, provider_id: str, access: Access | None = None
) -> list[Response] | None:
    """Return an error response list if the caller may not view this provider's schedule, else None."""
    access = access or _access(request, secrets)
    if access.can_view(provider_id):
        return None
    log.info("view denied: staff=%s provider=%s", access.staff_id, provider_id)
    return [JSONResponse(
        {"error": "Access denied. You don't have access to view availability for this provider."},
        status_code=HTTPStatus.FORBIDDEN,
    )]


_DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _override_error(rule: ProviderAvailabilityRule, override: DateOverride) -> str | None:
    """Why this date override can't be saved on this rule, or None. Shared by every route that adds one."""
    if not override.is_closed and not override.time_windows:
        return "At least one time window is required"
    for w in override.time_windows:
        if w.start >= w.end:
            return "Invalid time window: start must be before end"
    weekday_name = _DAY_NAMES[override.date.weekday()]
    # Daily rules keep their hours in time_windows and have no weekly schedule.
    if rule.recurrence_frequency != "daily" and weekday_name not in rule.weekly_schedule:
        return f"No hours scheduled on {weekday_name.title()}s — override not applicable"
    return check_override_overlap(rule, override)


def _admin_warnings(config: dict[str, Any], active_ids: set[str], role_names: dict[str, str]) -> list[str]:
    """Saved admins who no longer count: roles no active staff hold, and deactivated people.

    ``active_ids`` are the active staff, as listed in Settings. Shown so someone replaces
    them before every admin is gone and only Canvas Support can open Settings.
    """
    warnings: list[str] = []
    codes = [str(c) for c in config.get("admin_role_codes", [])]
    held = roles_with_active_staff(codes)
    for code in codes:
        if code not in held:
            warnings.append(f"No active staff hold the admin role {role_names.get(code) or code}.")
    inactive = [str(s) for s in config.get("admin_staff_ids", []) if _canonical_id(str(s)) not in active_ids]
    if inactive:
        displays = get_provider_displays(inactive)
        for sid in inactive:
            name = displays.get(sid, {}).get("name") or "An admin"
            warnings.append(f"{name} is deactivated in Canvas and no longer counts as an admin.")
    return warnings


def _reconcile_availability_to_roles(only: set[str] | None = None) -> list[Effect]:
    """Re-sync providers-with-rules against the current schedulable set.

    ``only`` limits the re-sync to those providers, for when just a few people
    gained or lost bookability; without it every provider with rules is re-synced.

    Schedulable providers get their availability events (re)generated;
    non-schedulable providers get theirs cleared. ``sync_provider_availability``
    is gated on the same set, so it clears (and does not recreate) events for
    providers who are no longer schedulable. Rule definitions are untouched, so
    re-adding a role restores availability automatically.
    """
    schedulable_ids = get_schedulable_provider_ids()
    provider_ids = {r.provider_id for r in get_all_rules()}
    if only is not None:
        provider_ids &= only
    effects: list[Effect] = []
    for pid in provider_ids:
        effects.extend(sync_provider_availability(pid, schedulable_ids=schedulable_ids))
    # The background job compares against this, so a role save is not
    # reconciled a second time on its next tick.
    set_seen_schedulable_ids(sorted(schedulable_ids))
    log.info(
        "reconcile_availability_to_roles: reconciled %d providers (%d schedulable)",
        len(provider_ids), len(schedulable_ids),
    )
    return effects


def _include_viewer(provider_ids: set[str], schedulable_ids: set[str], staff_id: str) -> None:
    """Add the viewer to the overview when they are a schedulable provider.

    The overview otherwise lists only providers with saved rules or blocks, so a
    provider who has set nothing up yet would have no "My availability" row to
    start from. Non-schedulable viewers (an admin, say) get no row at all.
    """
    if staff_id and staff_id in schedulable_ids:
        provider_ids.add(staff_id)


def _mark_viewer(providers: list[dict], staff_id: str) -> list[dict]:
    """Flag the viewer in the provider dropdown list so the page can leave them
    out of the filter: their own section always shows, so filtering it is moot."""
    for p in providers:
        p["is_you"] = bool(staff_id) and str(p.get("id")) == staff_id
    return providers


def _sort_providers_you_first(providers: list[dict], staff_id: str) -> list[dict]:
    """Alphabetical by name, with the viewer's own row pinned to the top.

    Pinning is deliberately independent of any saved view: a provider must not
    be able to hide their own availability by saving a view that omits them,
    which is the confusing outcome the pin exists to prevent. ``is_you`` is set
    on every row so the UI can show the viewer's row in its own section.
    """
    for p in providers:
        p["is_you"] = bool(staff_id) and p.get("provider_id") == staff_id

    def sort_key(p: dict) -> tuple[int, str]:
        name = p["provider_name"].lower() if p["provider_name"] else "zzz"
        return (0 if p["is_you"] else 1, name)

    return sorted(providers, key=sort_key)


def _build_overview(
    access: Access,
    schedulable_ids: set[str],
    locations: list[dict],
    visit_types: list[dict],
    practice_tz: str,
) -> list[dict]:
    """Rules, blocks and recurring blocks grouped by provider, for the Availability tab.

    Only currently-schedulable providers the caller can view are included; a
    de-scheduled provider's saved rules are kept but not shown. Each provider
    carries ``can_edit`` so the page shows edit controls only where they work.
    The viewer's own row comes first.
    """
    rules = get_all_rules()
    blocks = get_all_blocks()
    recurring_blocks = get_all_recurring_blocks()
    viewer = access.staff_id

    provider_ids = (
        {r.provider_id for r in rules}
        | {b.provider_id for b in blocks}
        | {rb.provider_id for rb in recurring_blocks}
    ) & schedulable_ids
    _include_viewer(provider_ids, schedulable_ids, viewer)
    provider_ids = {pid for pid in provider_ids if access.can_view(pid)}

    displays = get_provider_displays(list(provider_ids)) if provider_ids else {}
    loc_map = {loc["id"]: loc["name"] for loc in locations}
    vt_map = {vt["id"]: vt["name"] for vt in visit_types}
    provider_tzs = get_all_provider_timezones() if is_feature_on("provider_timezones") else {}

    overview: dict[str, dict] = {}
    for pid in provider_ids:
        info = displays.get(pid, {})
        overview[pid] = {
            "provider_id": pid,
            "provider_name": info.get("name", ""),
            "provider_timezone": provider_tzs.get(pid) or practice_tz,
            "provider_timezone_explicit": pid in provider_tzs,
            "can_edit": access.can_edit(pid),
            "rules": [],
            "blocks": [],
            "recurring_blocks": [],
        }
    for r in rules:
        if r.provider_id in overview:
            d = r.to_dict()
            d["location_names"] = [loc_map.get(lid, lid) for lid in r.location_ids]
            d["visit_type_names"] = [vt_map.get(vt, vt) for vt in r.visit_types]
            overview[r.provider_id]["rules"].append(d)
    for b in blocks:
        if b.provider_id in overview:
            overview[b.provider_id]["blocks"].append(b.to_dict())
    for rb in recurring_blocks:
        if rb.provider_id in overview:
            overview[rb.provider_id]["recurring_blocks"].append(rb.to_dict())
    return _sort_providers_you_first(list(overview.values()), viewer)


class _FormRequest:
    """What a route reads from its request, rebuilt from a form-action post.

    A plain class: @dataclass fails to load in the sandbox in a module using
    `from __future__ import annotations`.
    """

    headers: Any = None
    path_params: dict = {}
    query_params: dict = {}
    body: dict = {}

    def json(self) -> dict:
        return self.body


def _form_request(headers: Any, path_params: dict, body: dict, query_params: dict) -> _FormRequest:
    request = _FormRequest()
    request.headers = headers
    request.path_params = path_params
    request.body = body
    request.query_params = query_params
    return request


def _set_request(handler: Any, request: Any) -> None:
    """Replace the handler's request (a cached property, so plain assignment sets it)."""
    handler.request = request


def _match_path(pattern: str, path: str) -> dict | None:
    """Path parameters if ``path`` fits ``pattern`` ("rules/<provider_id>"), else None."""
    want, got = pattern.split("/"), path.split("/")
    if len(want) != len(got):
        return None
    params: dict[str, str] = {}
    for w, g in zip(want, got):
        if w.startswith("<") and w.endswith(">"):
            if not g:
                return None
            params[w[1:-1]] = g
        elif w != g:
            return None
    return params


class AvailabilityAPI(StaffSessionAuthMixin, SimpleAPI):
    """API endpoints for availability queries and rule management."""

    PREFIX = "/api"

    # ── Dropdown endpoints ─────────────────────────────────────────────

    @api.get("/providers/list")
    def list_providers(self) -> list[Response | Effect]:
        """Return all active providers for dropdown population."""
        log.info("list_providers endpoint called")
        try:
            providers = _mark_viewer(get_active_providers(), _signed_in_staff_id(self.request))
            log.info("list_providers returning %d providers", len(providers))
        except Exception:
            log.exception("list_providers failed")
            providers = []
        # The pickers offer only providers this viewer can edit, as on the first page load.
        access = _access(self.request, self.secrets)
        for p in providers:
            p["can_edit"] = access.can_edit(str(p["id"]))
        return [JSONResponse({"providers": providers, "count": len(providers)})]

    @api.get("/locations")
    def list_locations(self) -> list[Response | Effect]:
        """Return all active practice locations for dropdown population."""
        log.info("list_locations endpoint called")
        try:
            locations = get_active_locations()
            log.info("list_locations returning %d locations", len(locations))
        except Exception:
            log.exception("list_locations failed")
            locations = []
        return [JSONResponse({"locations": locations, "count": len(locations)})]

    @api.get("/facility-patient-counts")
    def get_facility_patient_counts(self) -> list[Response | Effect]:
        """How many patients each active facility has, for a facility block's details.

        Asked for by the page only when a facility block is on screen. Answered while
        facility blocks are on, for staff who can view other providers' availability;
        anyone else gets no counts and the details leave the line out.
        """
        if not is_feature_on("facility_blocks") or not _access(self.request, self.secrets).can_view_others():
            return [JSONResponse({"counts": {}})]
        return [JSONResponse({"counts": facility_patient_counts()})]

    @api.get("/visit-types")
    def list_visit_types(self) -> list[Response | Effect]:
        """Return scheduleable visit types for dropdown population."""
        log.info("list_visit_types endpoint called")
        try:
            visit_types = get_scheduleable_visit_types()
            log.info("list_visit_types returning %d types", len(visit_types))
        except Exception:
            log.exception("list_visit_types failed")
            visit_types = []
        return [JSONResponse({"visit_types": visit_types, "count": len(visit_types)})]

    # ── Provider search ────────────────────────────────────────────────

    @api.get("/providers/search")
    def search_providers_endpoint(self) -> list[Response | Effect]:
        """Search for providers by name or NPI prefix."""
        params = self.request.query_params
        query = params.get("q", "").strip()
        if not query:
            return [
                JSONResponse(
                    {"error": "q query parameter is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        active_only = params.get("active_only", "true").lower() != "false"
        results = search_providers(query, active_only=active_only)
        return [JSONResponse({"providers": results, "count": len(results)})]

    # ── Overview endpoint ──────────────────────────────────────────────

    @api.get("/overview")
    def get_overview(self) -> list[Response | Effect]:
        """Return all rules + blocks + recurring blocks grouped by provider."""
        schedulable_ids = {str(st.id) for st in get_schedulable_staff()}
        try:
            locations = get_active_locations()
        except Exception:
            locations = []
        try:
            visit_types = get_scheduleable_visit_types()
        except Exception:
            visit_types = []
        sorted_providers = _build_overview(
            _access(self.request, self.secrets), schedulable_ids, locations, visit_types, get_practice_timezone()
        )
        return [JSONResponse({"providers": sorted_providers})]

    # ── Availability queries ───────────────────────────────────────────

    @api.get("/available-slots")
    def get_available_slots(self) -> list[Response | Effect]:
        """Get available time slots for a provider."""
        params = self.request.query_params
        raw_provider_id = params.get("provider_id", "")
        provider_npi = params.get("provider_npi", "")
        start_str = params.get("start_date", "")
        end_str = params.get("end_date", "")

        if not start_str or not end_str:
            return [
                JSONResponse(
                    {"error": "start_date and end_date are required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        try:
            provider_id = resolve_provider_id(raw_provider_id, provider_npi)
        except ValueError as exc:
            return [
                JSONResponse(
                    {"error": str(exc)},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        try:
            start_date = date.fromisoformat(start_str)
            end_date = date.fromisoformat(end_str)
        except ValueError:
            return [JSONResponse({"error": "start_date and end_date must be YYYY-MM-DD"}, status_code=HTTPStatus.BAD_REQUEST)]

        denied = _check_view_access(self.request, self.secrets, provider_id)
        if denied:
            return denied

        location_id = params.get("location_id", "")
        visit_type = params.get("visit_type", "")

        # A provider no longer in a schedulable role is not bookable.
        if provider_id not in get_schedulable_provider_ids():
            log.info("available-slots: provider=%s not schedulable, returning no slots", provider_id)
            return [JSONResponse({"slots": [], "count": 0})]

        rules = get_rules_for_provider(provider_id)
        log.info(
            "available-slots: provider=%s, dates=%s to %s, rules=%d",
            provider_id, start_str, end_str, len(rules),
        )
        if not rules:
            return [JSONResponse({"slots": [], "count": 0})]

        slots = get_available_slots_for_provider(
            rules, start_date, end_date, location_id, visit_type
        )
        log.info("available-slots: returning %d slots", len(slots))

        return [
            JSONResponse(
                {
                    "slots": [s.to_dict() for s in slots],
                    "count": len(slots),
                    "provider_id": provider_id,
                    "start_date": start_str,
                    "end_date": end_str,
                }
            )
        ]

    @api.get("/available-providers")
    def get_available_providers(self) -> list[Response | Effect]:
        """Get providers available during a time range."""
        params = self.request.query_params
        start_str = params.get("start_date", "")
        end_str = params.get("end_date", "")

        if not start_str or not end_str:
            return [
                JSONResponse(
                    {"error": "start_date and end_date are required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        try:
            start_date = date.fromisoformat(start_str)
            end_date = date.fromisoformat(end_str)
        except ValueError:
            return [JSONResponse({"error": "start_date and end_date must be YYYY-MM-DD"}, status_code=HTTPStatus.BAD_REQUEST)]
        location_id = params.get("location_id", "")
        visit_type = params.get("visit_type", "")

        schedulable_ids = get_schedulable_provider_ids()
        access = _access(self.request, self.secrets)
        all_rules = bookable_rules(
            [r for r in get_all_rules() if r.provider_id in schedulable_ids and access.can_view(r.provider_id)]
        )

        # Group by provider
        providers_with_slots: dict[str, int] = {}
        for rule in all_rules:
            # De-scheduled providers are not bookable.
            if rule.provider_id not in schedulable_ids:
                continue
            if location_id:
                if rule.location_ids and location_id not in rule.location_ids:
                    continue
            if visit_type:
                if rule.visit_types and visit_type not in rule.visit_types:
                    continue

            slots = calculate_available_slots(rule, start_date, end_date)
            if slots:
                pid = rule.provider_id
                providers_with_slots[pid] = providers_with_slots.get(pid, 0) + len(slots)

        providers = [
            {"provider_id": pid, "available_slot_count": count}
            for pid, count in providers_with_slots.items()
        ]

        return [
            JSONResponse(
                {
                    "providers": providers,
                    "count": len(providers),
                    "start_date": start_str,
                    "end_date": end_str,
                }
            )
        ]

    # ── Rule CRUD ──────────────────────────────────────────────────────

    @api.get("/rules")
    def list_rules(self) -> list[Response | Effect]:
        """List all rules, optionally filtered by provider or location."""
        params = self.request.query_params
        raw_provider_id = params.get("provider_id", "")
        provider_npi = params.get("provider_npi", "")
        location_id = params.get("location_id", "")

        provider_id = ""
        if raw_provider_id or provider_npi:
            try:
                provider_id = resolve_provider_id(raw_provider_id, provider_npi)
            except ValueError as exc:
                return [
                    JSONResponse(
                        {"error": str(exc)},
                        status_code=HTTPStatus.BAD_REQUEST,
                    )
                ]

        access = _access(self.request, self.secrets)
        if provider_id:
            denied = _check_view_access(self.request, self.secrets, provider_id, access)
            if denied:
                return denied
            rules = get_rules_for_provider(provider_id)
        else:
            rules = [r for r in get_all_rules() if access.can_view(r.provider_id)]

        if location_id:
            rules = [r for r in rules if not r.location_ids or location_id in r.location_ids]

        log.info("list_rules: returning %d rules", len(rules))
        return [
            JSONResponse(
                {
                    "rules": _enrich_rules(rules),
                    "count": len(rules),
                }
            )
        ]

    @api.get("/rules/<provider_id>")
    def get_provider_rules(self) -> list[Response | Effect]:
        """Get all rules for a specific provider."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_view_access(self.request, self.secrets, provider_id)
        if denied:
            return denied
        rules = get_rules_for_provider(provider_id)

        return [
            JSONResponse(
                {
                    "rules": _enrich_rules(rules),
                    "count": len(rules),
                    "provider_id": provider_id,
                }
            )
        ]

    @api.post("/rules")
    def create_or_update_rule(self) -> list[Response | Effect]:
        """Create or update a rule for a provider."""
        body = self.request.json()
        bad_id = _id_error(body)
        if bad_id:
            return bad_id

        raw_provider_id = body.get("provider_id", "")
        provider_npi = body.get("provider_npi", "")

        if not raw_provider_id and not provider_npi:
            return [
                JSONResponse(
                    {"error": "provider_id or provider_npi is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        try:
            provider_id = resolve_provider_id(raw_provider_id, provider_npi)
        except ValueError as exc:
            return [
                JSONResponse(
                    {"error": str(exc)},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied

        body["provider_id"] = provider_id
        body.pop("provider_npi", None)
        body["updated_at"] = datetime.now(UTC).isoformat()
        if not is_feature_on("overrides"):
            # Overrides are off: a save can't add or change them, only keep what was there.
            if not body.get("id") and body.get("date_overrides"):
                return [JSONResponse(
                    {"error": "Date overrides are turned off in Settings."}, status_code=HTTPStatus.BAD_REQUEST
                )]
            prior = get_rule_by_id(provider_id, str(body.get("id", ""))) if body.get("id") else None
            body["date_overrides"] = [o.to_dict() for o in prior.date_overrides] if prior else []

        # Accept both old single-value and new list formats
        if "location_ids" not in body and "location_id" in body:
            loc = body.pop("location_id", "")
            body["location_ids"] = [loc] if loc else []
        if "visit_types" not in body and "visit_type" in body:
            vt = body.pop("visit_type", "")
            body["visit_types"] = [vt] if vt else []

        # Validate start < end for each time window
        for day, windows in body.get("weekly_schedule", {}).items():
            for w in windows:
                if w.get("start", "") >= w.get("end", ""):
                    return [
                        JSONResponse(
                            {"error": f"Start time must be before end time ({day}: {w.get('start')} >= {w.get('end')})"},
                            status_code=HTTPStatus.BAD_REQUEST,
                        )
                    ]

        rec_err = _validate_recurrence_payload(body)
        if rec_err:
            return [JSONResponse({"error": rec_err}, status_code=HTTPStatus.BAD_REQUEST)]

        prior_round = get_rule_by_id(provider_id, str(body.get("id", ""))) if body.get("id") else None
        round_err = check_round(
            body,
            is_feature_on("facility_rounds"),
            prior_round.facility_id if prior_round else "",
            prior_round.facility_name if prior_round else "",
        )
        if round_err:
            return [JSONResponse({"error": round_err}, status_code=HTTPStatus.BAD_REQUEST)]

        rule = ProviderAvailabilityRule.from_dict(body)

        # Check for overlapping availability
        overlap_msg = check_rule_overlap(rule, exclude_rule_id=rule.id if body.get("id") else "")
        if overlap_msg:
            return [
                JSONResponse(
                    {"error": overlap_msg},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        if not body.get("id"):
            # A new rule can carry its date overrides, so the editor saves both in one
            # request. They get the same checks as an override added later.
            for override in rule.date_overrides:
                override_err = _override_error(rule, override)
                if override_err:
                    return [JSONResponse(
                        {"error": f"Override {override.date.isoformat()}: {override_err}"},
                        status_code=HTTPStatus.BAD_REQUEST,
                    )]

        save_rule(rule)

        sync_effects = sync_provider_availability(provider_id)
        if rule.date_overrides:
            # Recurring blocks skip override dates, so they are redrawn too.
            sync_effects.extend(build_recurring_blocks_resync_effects(
                [rb for rb in get_all_recurring_blocks() if rb.provider_id == provider_id and rb.is_active]
            ))
        if rule.is_active and rule.booking_interval.min_lead_hours > 0:
            sync_effects.extend(build_provider_lead_time_effects(provider_id, get_rules_for_provider(provider_id)))
        if rule.is_round or (prior_round is not None and prior_round.is_round):
            # The round's hours or visit limit may have changed: recount its booked occurrences.
            sync_effects.extend(refresh_round_limits(provider_id))

        return [
            *sync_effects,
            JSONResponse(
                {"message": "Rule saved", "rule": rule.to_dict()},
                status_code=HTTPStatus.CREATED,
            ),
        ]

    @api.put("/rules")
    def update_rule_group(self) -> list[Response | Effect]:
        """Update a rule, optionally applying to all group members."""
        body = self.request.json()
        bad_id = _id_error(body)
        if bad_id:
            return bad_id
        apply_to_group = body.pop("apply_to_group", False)
        rule_id = body.get("id", "")
        provider_id = body.get("provider_id", "")

        if not rule_id or not provider_id:
            return [
                JSONResponse(
                    {"error": "id and provider_id are required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # Read the batch once: the access check needs every provider in it, and the update below reuses it.
        batch_rules = get_rules_by_group(body["group_id"]) if apply_to_group and body.get("group_id") else []
        denied = _check_write_access(self.request, self.secrets, {provider_id} | {gr.provider_id for gr in batch_rules})
        if denied:
            return denied

        body["updated_at"] = datetime.now(UTC).isoformat()

        # Preserve date_overrides and timezone from existing rule when not in payload
        existing = get_rule_by_id(provider_id, rule_id)
        if not existing and not is_feature_on("overrides"):
            body["date_overrides"] = []
        if existing:
            if "date_overrides" not in body or not is_feature_on("overrides"):
                body["date_overrides"] = [o.to_dict() for o in existing.date_overrides]
            if "timezone" not in body or body["timezone"] is None:
                body["timezone"] = existing.timezone

        rec_err = _validate_recurrence_payload(body)
        if rec_err:
            return [JSONResponse({"error": rec_err}, status_code=HTTPStatus.BAD_REQUEST)]

        round_err = check_round(
            body,
            is_feature_on("facility_rounds"),
            existing.facility_id if existing else "",
            existing.facility_name if existing else "",
        )
        if round_err:
            return [JSONResponse({"error": round_err}, status_code=HTTPStatus.BAD_REQUEST)]

        rule = ProviderAvailabilityRule.from_dict(body)

        # Check for overlapping availability (exclude the rule being edited)
        overlap_msg = check_rule_overlap(rule, exclude_rule_id=rule.id)
        if overlap_msg:
            return [
                JSONResponse(
                    {"error": overlap_msg},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        save_rule(rule)

        updated_count = 1
        # Collect all provider IDs that need re-sync
        providers_to_sync = {rule.provider_id}

        if apply_to_group and rule.group_id:
            group_rules = batch_rules if rule.group_id == body.get("group_id") else get_rules_by_group(rule.group_id)
            for gr in group_rules:
                if gr.id == rule.id:
                    continue
                # Apply same schedule/settings to group member
                gr.weekly_schedule = rule.weekly_schedule
                gr.buffer_minutes = rule.buffer_minutes
                gr.booking_interval = rule.booking_interval
                gr.is_active = rule.is_active
                gr.effective_start = rule.effective_start
                gr.effective_end = rule.effective_end
                gr.location_ids = rule.location_ids
                gr.visit_types = rule.visit_types
                gr.reason = rule.reason
                gr.updated_at = rule.updated_at
                gr.recurrence_frequency = rule.recurrence_frequency
                gr.recurrence_interval = rule.recurrence_interval
                gr.time_windows = list(rule.time_windows)
                gr.facility_id = rule.facility_id
                gr.facility_name = rule.facility_name
                gr.max_visits = rule.max_visits
                save_rule(gr)
                providers_to_sync.add(gr.provider_id)
                updated_count += 1

        rounds_changed = rule.is_round or bool(existing and existing.is_round)
        all_effects: list[Effect] = []
        for pid in providers_to_sync:
            all_effects.extend(sync_provider_availability(pid))
            if rounds_changed:
                all_effects.extend(refresh_round_limits(pid))
            lead_rules = lead_time_rules(get_rules_for_provider(pid))
            if lead_rules:
                all_effects.extend(build_provider_lead_time_effects(pid, lead_rules))
            else:
                all_effects.extend(delete_provider_lead_time_events(pid))

        return [
            *all_effects,
            JSONResponse(
                {"message": f"Updated {updated_count} rule(s)", "rule": rule.to_dict()},
            ),
        ]

    @api.delete("/rules/<provider_id>/<rule_id>")
    def delete_rule(self) -> list[Response | Effect]:
        """Delete a specific rule by provider ID and rule UUID."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        rule_id = self.request.path_params["rule_id"]

        doomed = get_rule_by_id(provider_id, rule_id)
        delete_rule_by_id(provider_id, rule_id)
        event_effects = sync_provider_availability(provider_id)
        if doomed is not None and doomed.is_round:
            # The round's "Round full" blocks go with it.
            event_effects.extend(refresh_round_limits(provider_id))

        # Refresh lead time blocks for remaining rules, or clean up orphans
        lead_rules = lead_time_rules(get_rules_for_provider(provider_id))
        if lead_rules:
            event_effects.extend(build_provider_lead_time_effects(provider_id, lead_rules))
        else:
            event_effects.extend(delete_provider_lead_time_events(provider_id))

        return [
            *event_effects,
            JSONResponse(
                {
                    "message": "Rule deleted",
                    "provider_id": provider_id,
                    "rule_id": rule_id,
                }
            ),
        ]

    @api.delete("/rules/<provider_id>")
    def delete_provider_rules(self) -> list[Response | Effect]:
        """Delete all rules for a provider."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied

        had_rounds = any(r.is_round for r in get_rules_for_provider(provider_id))
        event_effects = build_delete_effects(provider_id)

        count = delete_rules_for_provider(provider_id)
        if had_rounds:
            # The rounds are gone, so this removes their "Round full" blocks.
            event_effects.extend(refresh_round_limits(provider_id))

        return [
            *event_effects,
            JSONResponse(
                {
                    "message": f"Deleted {count} rules for provider {provider_id}",
                    "deleted_count": count,
                }
            ),
        ]

    # ── Date Override CRUD ─────────────────────────────────────────────

    @api.get("/rules/<provider_id>/<rule_id>/overrides")
    def list_overrides(self) -> list[Response | Effect]:
        """List date overrides for a rule."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_view_access(self.request, self.secrets, provider_id)
        if denied:
            return denied
        rule_id = self.request.path_params["rule_id"]
        rule = get_rule_by_id(provider_id, rule_id)
        if not rule:
            return [JSONResponse({"error": "Rule not found"}, status_code=HTTPStatus.NOT_FOUND)]
        return [JSONResponse({"overrides": [o.to_dict() for o in rule.date_overrides]})]

    @api.post("/rules/<provider_id>/<rule_id>/overrides")
    def add_override(self) -> list[Response | Effect]:
        """Add or replace a date override on a rule."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        if not is_feature_on("overrides"):
            return [JSONResponse({"error": "Date overrides are turned off in Settings."}, status_code=HTTPStatus.BAD_REQUEST)]
        rule_id = self.request.path_params["rule_id"]
        rule = get_rule_by_id(provider_id, rule_id)
        if not rule:
            return [JSONResponse({"error": "Rule not found"}, status_code=HTTPStatus.NOT_FOUND)]
        body, bad = self._object_body()
        if bad:
            return bad
        # This route takes open hours only; a closed date has its own control.
        if not body.get("time_windows"):
            return [JSONResponse(
                {"error": "At least one time window is required"},
                status_code=HTTPStatus.BAD_REQUEST,
            )]
        try:
            override = DateOverride.from_dict(body)
        except (KeyError, TypeError, ValueError):
            return [JSONResponse({"error": "Invalid time window"}, status_code=HTTPStatus.BAD_REQUEST)]
        override_err = _override_error(rule, override)
        if override_err:
            return [JSONResponse({"error": override_err}, status_code=HTTPStatus.BAD_REQUEST)]
        # Replace existing override for the same date
        rule.date_overrides = [o for o in rule.date_overrides if o.date != override.date]
        rule.date_overrides.append(override)
        save_rule(rule)
        effects = sync_provider_availability(provider_id)
        if rule.is_round:
            # The round's hours on that date moved, so its "Round full" blocks are recounted.
            effects.extend(refresh_round_limits(provider_id))
        # Refresh lead time blocks (they now respect override windows)
        effects.extend(build_provider_lead_time_effects(provider_id, get_rules_for_provider(provider_id)))
        # Re-sync recurring blocks so they skip override dates
        effects.extend(build_recurring_blocks_resync_effects(
            [rb for rb in get_all_recurring_blocks() if rb.provider_id == provider_id and rb.is_active]
        ))
        return [*effects, JSONResponse({"message": "Override saved"})]

    @api.delete("/rules/<provider_id>/<rule_id>/overrides/<override_date>")
    def remove_override(self) -> list[Response | Effect]:
        """Remove a date override from a rule."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        rule_id = self.request.path_params["rule_id"]
        rule = get_rule_by_id(provider_id, rule_id)
        if not rule:
            return [JSONResponse({"error": "Rule not found"}, status_code=HTTPStatus.NOT_FOUND)]
        try:
            override_date = date.fromisoformat(self.request.path_params["override_date"])
        except ValueError:
            return [JSONResponse({"error": "The override date must be YYYY-MM-DD"}, status_code=HTTPStatus.BAD_REQUEST)]
        rule.date_overrides = [o for o in rule.date_overrides if o.date != override_date]
        save_rule(rule)
        effects = sync_provider_availability(provider_id)
        if rule.is_round:
            effects.extend(refresh_round_limits(provider_id))
        # Refresh lead time blocks (override removed, revert to weekly schedule)
        effects.extend(build_provider_lead_time_effects(provider_id, get_rules_for_provider(provider_id)))
        # Re-sync recurring blocks so they restore events for removed override date
        effects.extend(build_recurring_blocks_resync_effects(
            [rb for rb in get_all_recurring_blocks() if rb.provider_id == provider_id and rb.is_active]
        ))
        return [*effects, JSONResponse({"message": "Override removed"})]

    # ── Admin Block CRUD ───────────────────────────────────────────────

    @api.get("/blocks/<provider_id>")
    def list_blocks(self) -> list[Response | Effect]:
        """List admin blocks for a provider."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_view_access(self.request, self.secrets, provider_id)
        if denied:
            return denied
        blocks = get_blocks_for_provider(provider_id)
        return [
            JSONResponse(
                {
                    "blocks": [b.to_dict() for b in blocks],
                    "count": len(blocks),
                    "provider_id": provider_id,
                }
            )
        ]

    @api.post("/blocks")
    def create_block(self) -> list[Response | Effect]:
        """Create one or more admin blocks.

        Accepted payload shapes:
        - Single timed block:  { provider_id, start, end, ... }
        - Dates sharing times: { provider_id, dates: [...], all_day, start, end, ... }
        - Dates with their own times: { provider_id, entries: [{date, all_day, start, end}], ... }
          → one AdminBlock per date, sharing a group_id when there are several.

        With dates or entries, ``provider_ids`` saves the same blocks for several
        providers in this one request, and ``replace_blocks`` ([{provider_id, id}])
        names saved blocks it replaces. Every check runs and every calendar change
        is built before any saved block is touched, so a refused save, or an error
        while building the calendar changes, leaves everything as it was. The saves
        themselves are separate writes to the plugin cache, which has no all-or-none
        write, so a cache error partway through them can still leave a partial save.
        """
        body = self.request.json()
        bad_id = _id_error(body)
        if bad_id:
            return bad_id

        provider_id = body.get("provider_id", "")
        if not provider_id:
            return [
                JSONResponse(
                    {"error": "provider_id is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        many = body.get("provider_ids")
        if many is not None and (
            not isinstance(many, list) or not many or not all(is_uuid(p) for p in [provider_id, *many])
            or not (body.get("entries") or body.get("dates"))
        ):
            return [JSONResponse({"error": "provider_ids must be a list of providers, with dates or entries"}, status_code=HTTPStatus.BAD_REQUEST)]
        # One entry per provider, matching dashed and undashed forms of the same id.
        by_canonical: dict[str, str] = {}
        for pid in [provider_id, *(many or [])]:
            by_canonical.setdefault(_canonical_id(pid), pid)
        providers: list[str] = list(by_canonical.values())
        denied = _check_write_access(self.request, self.secrets, providers)
        if denied:
            return denied
        if len(providers) > 1 and body.get("replace_recurring_block_id"):
            return [JSONResponse({"error": "A recurring block is replaced for one provider at a time"}, status_code=HTTPStatus.BAD_REQUEST)]
        # Saved blocks this save replaces (an edited multi-date group), found under any of
        # the providers. They are removed only after every check passes, and a facility
        # they carry counts as already saved.
        # replace_blocks names each block's provider, so each is one lookup (under the id
        # as sent, then the form used in this save). replace_block_ids, the older shape,
        # gives ids only, so each is looked for under every provider in the save.
        replaced: list[AdminBlock] = []
        wanted: list[tuple[list[str], str]] = [(providers, str(bid)) for bid in body.get("replace_block_ids") or []]
        for item in body.get("replace_blocks") or []:
            sent = str(item.get("provider_id", "")) if isinstance(item, dict) else ""
            if sent and _canonical_id(sent) in by_canonical:
                wanted.append((list(dict.fromkeys([sent, by_canonical[_canonical_id(sent)]])), str(item.get("id", ""))))
        for candidates, bid in wanted:
            found = next((b for b in (get_block_by_id(pid, bid) for pid in candidates) if b), None)
            if found and found.id not in {b.id for b in replaced}:
                replaced.append(found)
        replaced_rb = (
            get_recurring_block_by_id(provider_id, body["replace_recurring_block_id"])
            if body.get("replace_recurring_block_id") else None
        )
        own = next((b for b in [*replaced, replaced_rb] if b is not None and b.facility_id), None)
        facility_err = check_block_facility(
            body, is_feature_on("facility_blocks"), own.facility_id if own else "", own.facility_name if own else ""
        )
        if facility_err:
            return [JSONResponse({"error": facility_err}, status_code=HTTPStatus.BAD_REQUEST)]

        all_day = bool(body.get("all_day", False))
        dates_payload = body.get("dates") or []
        entries_payload = body.get("entries") or []
        reason = body.get("reason", "")
        location_ids = body.get("location_ids", [])
        existing_group_id = body.get("group_id")

        # Multi-date path. ``entries`` gives each date its own times, so an edited group
        # saves in one request: either every block saves or none does. ``dates`` shares
        # one set of times (or all day) across the dates.
        if entries_payload or dates_payload:
            slots: list[tuple[str, bool, str, str]] = []
            if entries_payload:
                if not isinstance(entries_payload, list) or not all(isinstance(e, dict) for e in entries_payload):
                    return [JSONResponse({"error": "entries must be a list of dates with times"}, status_code=HTTPStatus.BAD_REQUEST)]
                for e in entries_payload:
                    slots.append((str(e.get("date", "")), bool(e.get("all_day")), str(e.get("start") or ""), str(e.get("end") or "")))
            else:
                slots = [(str(d), all_day, str(body.get("start", "") or ""), str(body.get("end", "") or "")) for d in dates_payload]

            spans: list[tuple[datetime, datetime, bool]] = []
            for day_str, slot_all_day, start_str, end_str in slots:
                try:
                    d = date.fromisoformat(day_str)
                except ValueError:
                    return [
                        JSONResponse(
                            {"error": "dates must be a list of YYYY-MM-DD strings"},
                            status_code=HTTPStatus.BAD_REQUEST,
                        )
                    ]
                if slot_all_day:
                    # 00:00:00 -> 23:59:59 on the same day. Ending at next-day
                    # midnight makes the calendar event spill into the next day.
                    start_dt = datetime.combine(d, time.min)
                    end_dt = datetime.combine(d, time(23, 59, 59))
                else:
                    if not start_str or not end_str:
                        return [
                            JSONResponse(
                                {"error": "start and end are required when all_day=false"},
                                status_code=HTTPStatus.BAD_REQUEST,
                            )
                        ]
                    # parse start/end as time-of-day applied to this date
                    try:
                        start_dt = datetime.fromisoformat(f"{d.isoformat()}T{start_str[-8:] if 'T' in start_str else start_str}")
                        end_dt = datetime.fromisoformat(f"{d.isoformat()}T{end_str[-8:] if 'T' in end_str else end_str}")
                    except ValueError:
                        return [JSONResponse({"error": "start and end must be times like 09:00"}, status_code=HTTPStatus.BAD_REQUEST)]
                if start_dt >= end_dt:
                    return [
                        JSONResponse(
                            {"error": f"Start must be before end for date {d.isoformat()}"},
                            status_code=HTTPStatus.BAD_REQUEST,
                        )
                    ]
                if (start_dt, end_dt, slot_all_day) not in spans:
                    spans.append((start_dt, end_dt, slot_all_day))
            spans.sort()

            # Use a shared group_id when fanning out to several dates or providers so
            # the frontend can manage them as a unit.
            group_id = existing_group_id
            if (len(spans) > 1 or len(providers) > 1) and not group_id:
                import uuid as _uuid
                group_id = str(_uuid.uuid4())

            # Build every calendar change first. Nothing saved is touched until all of it
            # succeeds, so an error here leaves the old blocks and their events in place.
            lookups: dict[Any, Any] = {}
            event_effects: list[Effect] = build_delete_blocks_effects(replaced, lookups=lookups)
            if replaced_rb:
                event_effects.extend(build_delete_recurring_block_effects(provider_id, replaced_rb))
            created_blocks = [
                AdminBlock(
                    provider_id=pid,
                    start=start_dt,
                    end=end_dt,
                    reason=reason,
                    location_ids=location_ids,
                    group_id=group_id,
                    all_day=slot_all_day,
                    facility_id=body["facility_id"],
                    facility_name=body["facility_name"],
                )
                for pid in providers
                for start_dt, end_dt, slot_all_day in spans
            ]
            for block in created_blocks:
                event_effects.extend(build_block_event_effects(block, lookups))

            delete_blocks(replaced)
            if replaced_rb:
                delete_recurring_block(provider_id, replaced_rb.id)
            save_blocks(created_blocks)

            return [
                *event_effects,
                JSONResponse(
                    {
                        "message": f"Created {len(created_blocks)} block(s)",
                        "blocks": [b.to_dict() for b in created_blocks],
                        "group_id": group_id,
                    },
                    status_code=HTTPStatus.CREATED,
                ),
            ]

        # Legacy single-block path
        start_str = body.get("start", "")
        end_str = body.get("end", "")

        if not start_str or not end_str:
            return [
                JSONResponse(
                    {"error": "provider_id, start, and end are required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        try:
            start_dt = datetime.fromisoformat(start_str)
            end_dt = datetime.fromisoformat(end_str)
        except ValueError:
            return [JSONResponse({"error": "start and end must be dates and times like 2026-07-04T09:00:00"}, status_code=HTTPStatus.BAD_REQUEST)]

        if start_dt >= end_dt:
            return [
                JSONResponse(
                    {"error": "Start time must be before end time"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        block = AdminBlock(
            provider_id=provider_id,
            start=start_dt,
            end=end_dt,
            reason=reason,
            location_ids=location_ids,
            group_id=existing_group_id,
            all_day=all_day,
            facility_id=body["facility_id"],
            facility_name=body["facility_name"],
        )
        # Replaced blocks go first: their events are matched by time, and a new block
        # already saved at the same time would be redrawn alongside its own events.
        # Each replaced block is removed under the provider id it was found under.
        event_effects = build_delete_blocks_effects(replaced)
        delete_blocks(replaced)
        save_block(block)

        # If converting from a recurring block, delete old events BEFORE creating
        # the new single event — avoids same-time collision on the calendar.
        replace_rb_id = body.get("replace_recurring_block_id")
        if replace_rb_id:
            if replaced_rb:
                event_effects.extend(build_delete_recurring_block_effects(provider_id, replaced_rb))
            delete_recurring_block(provider_id, replace_rb_id)

        event_effects.extend(build_block_event_effects(block))

        return [
            *event_effects,
            JSONResponse(
                {"message": "Block created", "block": block.to_dict()},
                status_code=HTTPStatus.CREATED,
            ),
        ]

    @api.put("/blocks")
    def update_block(self) -> list[Response | Effect]:
        """Update an existing admin block."""
        body = self.request.json()
        bad_id = _id_error(body)
        if bad_id:
            return bad_id
        block_id = body.get("id", "")
        provider_id = body.get("provider_id", "")
        start_str = body.get("start", "")
        end_str = body.get("end", "")

        if not block_id or not provider_id or not start_str or not end_str:
            return [
                JSONResponse(
                    {"error": "id, provider_id, start, and end are required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        batch_blocks = get_blocks_by_group(body["group_id"]) if body.get("apply_to_group") and body.get("group_id") else []
        denied = _check_write_access(self.request, self.secrets, {provider_id} | {b.provider_id for b in batch_blocks})
        if denied:
            return denied

        try:
            start_dt = datetime.fromisoformat(start_str)
            end_dt = datetime.fromisoformat(end_str)
        except ValueError:
            return [JSONResponse({"error": "start and end must be dates and times like 2026-07-04T09:00:00"}, status_code=HTTPStatus.BAD_REQUEST)]

        if start_dt >= end_dt:
            return [
                JSONResponse(
                    {"error": "Start time must be before end time"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # Delete old calendar event
        old_block = get_block_by_id(provider_id, block_id)
        facility_err = check_block_facility(
            body,
            is_feature_on("facility_blocks"),
            old_block.facility_id if old_block else "",
            old_block.facility_name if old_block else "",
        )
        if facility_err:
            return [JSONResponse({"error": facility_err}, status_code=HTTPStatus.BAD_REQUEST)]
        delete_effects: list[Effect] = []
        if old_block:
            delete_effects = build_delete_block_effects(provider_id, old_block)

        block = AdminBlock(
            id=block_id,
            provider_id=provider_id,
            start=start_dt,
            end=end_dt,
            reason=body.get("reason", ""),
            location_ids=body.get("location_ids", []),
            group_id=body.get("group_id"),
            all_day=bool(body.get("all_day", False)),
            facility_id=body["facility_id"],
            facility_name=body["facility_name"],
        )
        save_block(block)

        create_effects = build_block_event_effects(block)

        all_effects = delete_effects + create_effects

        updated_count = 1
        apply_to_group = body.get("apply_to_group", False)
        if apply_to_group and block.group_id:
            group_blocks = batch_blocks if block.group_id == body.get("group_id") else get_blocks_by_group(block.group_id)
            for gb in group_blocks:
                if gb.id == block.id:
                    continue
                old_effects = build_delete_block_effects(
                    gb.provider_id, gb, skip_ids={g.id for g in group_blocks}
                )
                all_effects.extend(old_effects)
                gb.start = block.start
                gb.end = block.end
                gb.reason = block.reason
                was_facility = bool(gb.facility_id)
                gb.facility_id = block.facility_id
                gb.facility_name = block.facility_name
                # A facility block covers every location. Turning one back into time
                # off takes the edited block's locations, not "all" left over from it.
                if block.facility_id:
                    gb.location_ids = []
                elif was_facility:
                    gb.location_ids = list(block.location_ids)
                save_block(gb)
                all_effects.extend(build_block_event_effects(gb))
                updated_count += 1

        return [
            *all_effects,
            JSONResponse(
                {"message": f"Updated {updated_count} block(s)", "block": block.to_dict()},
            ),
        ]

    @api.delete("/blocks/<provider_id>/<block_id>")
    def delete_block_endpoint(self) -> list[Response | Effect]:
        """Delete a specific admin block.

        Pass ?apply_to_group=true to also delete every other AdminBlock that
        shares the same group_id (multi-date holiday batches).
        """
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        block_id = self.request.path_params["block_id"]

        query = getattr(self.request, "query_params", {}) or {}
        apply_to_group_raw = query.get("apply_to_group", "")
        apply_to_group = str(apply_to_group_raw).lower() in ("true", "1", "yes")

        # Look up the block before deleting so we can target the right calendar event
        blocks = get_blocks_for_provider(provider_id)
        target_block = next((b for b in blocks if b.id == block_id), None)
        if target_block is None:
            # Without the block there is nothing to match its events by, and deleting
            # with no block removes every block event on the provider's calendars.
            return [JSONResponse({"error": "Block not found"}, status_code=HTTPStatus.NOT_FOUND)]
        group_blocks = (
            get_blocks_by_group(target_block.group_id)
            if apply_to_group and target_block and target_block.group_id else []
        )
        if group_blocks:
            denied = _check_write_access(self.request, self.secrets, {provider_id} | {gb.provider_id for gb in group_blocks})
            if denied:
                return denied

        # One pass for the block and its group: lookups are shared and each event is deleted once.
        others = [gb for gb in group_blocks if gb.id != block_id]
        event_effects = build_delete_blocks_effects([target_block, *others])
        delete_blocks([target_block, *others])
        deleted_count = 1 + len(others)

        message = "Block deleted" if deleted_count == 1 else f"Deleted {deleted_count} block(s)"
        return [
            *event_effects,
            JSONResponse(
                {
                    "message": message,
                    "provider_id": provider_id,
                    "block_id": block_id,
                    "deleted_count": deleted_count,
                }
            ),
        ]

    # ── Recurring Block CRUD ──────────────────────────────────────────

    @api.get("/recurring-blocks/<provider_id>")
    def list_recurring_blocks(self) -> list[Response | Effect]:
        """List recurring blocks for a provider."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_view_access(self.request, self.secrets, provider_id)
        if denied:
            return denied
        blocks = get_recurring_blocks_for_provider(provider_id)
        return [
            JSONResponse(
                {
                    "blocks": [b.to_dict() for b in blocks],
                    "count": len(blocks),
                    "provider_id": provider_id,
                }
            )
        ]

    @api.post("/recurring-blocks")
    def create_recurring_block(self) -> list[Response | Effect]:
        """Create a new recurring weekly block."""
        body = self.request.json()
        bad_id = _id_error(body)
        if bad_id:
            return bad_id

        provider_id = body.get("provider_id", "")
        weekly_schedule = body.get("weekly_schedule", {})
        is_daily = body.get("recurrence_frequency", "weekly") == "daily"

        if not provider_id:
            return [
                JSONResponse(
                    {"error": "provider_id is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        # A facility block is never a hold, so its facility is checked first.
        replaced_block = get_block_by_id(provider_id, body["replace_block_id"]) if body.get("replace_block_id") else None
        facility_err = check_block_facility(
            body,
            is_feature_on("facility_blocks"),
            replaced_block.facility_id if replaced_block else "",
            replaced_block.facility_name if replaced_block else "",
        )
        if facility_err:
            return [JSONResponse({"error": facility_err}, status_code=HTTPStatus.BAD_REQUEST)]
        if body.get("hold_type", "none") not in ("none", "", None) and not is_feature_on("holds"):
            return [JSONResponse({"error": "Holds are turned off in Settings."}, status_code=HTTPStatus.BAD_REQUEST)]

        if not is_daily and not weekly_schedule:
            return [
                JSONResponse(
                    {"error": "weekly_schedule is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # Validate start < end for each time window
        for day, windows in weekly_schedule.items():
            for w in windows:
                if w.get("start", "") >= w.get("end", ""):
                    return [
                        JSONResponse(
                            {"error": f"Start time must be before end time ({day}: {w.get('start')} >= {w.get('end')})"},
                            status_code=HTTPStatus.BAD_REQUEST,
                        )
                    ]

        rec_err = _validate_recurrence_payload(body)
        if rec_err:
            return [JSONResponse({"error": rec_err}, status_code=HTTPStatus.BAD_REQUEST)]

        block = RecurringBlock.from_dict(body)
        save_recurring_block(block)

        event_effects: list[Effect] = []

        # If converting from a single block, delete old events BEFORE creating
        # new recurring ones — otherwise the old event collides with the new
        # recurring event on the same day/time and Canvas cancels that occurrence.
        replace_b_id = body.get("replace_block_id")
        if replace_b_id:
            if replaced_block:
                event_effects.extend(build_delete_block_effects(provider_id, replaced_block))
            delete_block(provider_id, replace_b_id)

        event_effects.extend(build_recurring_block_sync_effects(block))

        return [
            *event_effects,
            JSONResponse(
                {"message": "Recurring block created", "block": block.to_dict()},
                status_code=HTTPStatus.CREATED,
            ),
        ]

    @api.put("/recurring-blocks")
    def update_recurring_block(self) -> list[Response | Effect]:
        """Update an existing recurring block."""
        body = self.request.json()
        bad_id = _id_error(body)
        if bad_id:
            return bad_id
        block_id = body.get("id", "")
        provider_id = body.get("provider_id", "")
        if not block_id or not provider_id:
            return [
                JSONResponse(
                    {"error": "id and provider_id are required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        batch_blocks = get_recurring_blocks_by_group(body["group_id"]) if body.get("apply_to_group") and body.get("group_id") else []
        denied = _check_write_access(self.request, self.secrets, {provider_id} | {b.provider_id for b in batch_blocks})
        if denied:
            return denied

        weekly_schedule = body.get("weekly_schedule", {})
        is_daily = body.get("recurrence_frequency", "weekly") == "daily"
        if not is_daily and not weekly_schedule:
            return [
                JSONResponse(
                    {"error": "weekly_schedule is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        rec_err = _validate_recurrence_payload(body)
        if rec_err:
            return [JSONResponse({"error": rec_err}, status_code=HTTPStatus.BAD_REQUEST)]

        before = get_recurring_block_by_id(provider_id, block_id)
        facility_err = check_block_facility(
            body,
            is_feature_on("facility_blocks"),
            before.facility_id if before else "",
            before.facility_name if before else "",
        )
        if facility_err:
            return [JSONResponse({"error": facility_err}, status_code=HTTPStatus.BAD_REQUEST)]
        # Checked after the facility: a facility block is never a hold. A hold kept when
        # holds were switched off can still be edited, as long as its hold setting stays the same.
        hold_type = body.get("hold_type", "none")
        new_hold = hold_type not in ("none", "", None) and (before is None or hold_type != before.hold_type)
        holds_on = is_feature_on("holds")
        if new_hold and not holds_on:
            return [JSONResponse({"error": "Holds are turned off in Settings."}, status_code=HTTPStatus.BAD_REQUEST)]
        block = RecurringBlock.from_dict(body)
        save_recurring_block(block)
        changed = [block]
        previous = [before] if before else []

        updated_count = 1
        apply_to_group = body.get("apply_to_group", False)
        if apply_to_group and block.group_id:
            group_blocks = batch_blocks if block.group_id == body.get("group_id") else get_recurring_blocks_by_group(block.group_id)
            for gb in group_blocks:
                if gb.id == block.id:
                    continue
                previous.append(RecurringBlock.from_dict(gb.to_dict()))
                gb.weekly_schedule = block.weekly_schedule
                gb.reason = block.reason
                was_facility = bool(gb.facility_id)
                gb.facility_id = block.facility_id
                gb.facility_name = block.facility_name
                if block.facility_id:
                    gb.location_ids = []
                    gb.hold_type = "none"
                elif was_facility:
                    # Leaving a facility: take the edited block's locations and hold setting,
                    # which the facility block had cleared. With holds off that would be a
                    # new hold, so it gets none.
                    gb.location_ids = list(block.location_ids)
                    gb.hold_type = block.hold_type if holds_on else "none"
                gb.effective_start = block.effective_start
                gb.effective_end = block.effective_end
                gb.is_active = block.is_active
                gb.recurrence_frequency = block.recurrence_frequency
                gb.recurrence_interval = block.recurrence_interval
                gb.time_windows = list(block.time_windows)
                save_recurring_block(gb)
                changed.append(gb)
                updated_count += 1
        # One pass for the whole group: blocks sharing a reason or holds share events.
        all_effects: list[Effect] = build_recurring_blocks_resync_effects(changed, previous)

        return [
            *all_effects,
            JSONResponse(
                {"message": f"Updated {updated_count} recurring block(s)", "block": block.to_dict()},
            ),
        ]

    @api.delete("/recurring-blocks/<provider_id>/<block_id>")
    def delete_recurring_block_endpoint(self) -> list[Response | Effect]:
        """Delete a specific recurring block."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        block_id = self.request.path_params["block_id"]

        # Try to look up the block for stored event ID deletion
        existing_block = get_recurring_block_by_id(provider_id, block_id)
        event_effects = build_delete_recurring_block_effects(provider_id, existing_block)
        delete_recurring_block(provider_id, block_id)

        return [
            *event_effects,
            JSONResponse(
                {"message": "Recurring block deleted", "provider_id": provider_id, "block_id": block_id}
            ),
        ]

    # ── Timezone endpoints ────────────────────────────────────────────

    @api.get("/timezone")
    def get_timezone(self) -> list[Response | Effect]:
        """Return the current practice timezone and available options."""
        return [
            JSONResponse({
                "timezone": get_practice_timezone(),
                "available": COMMON_TIMEZONES,
            })
        ]

    @api.put("/timezone")
    def set_timezone(self) -> list[Response | Effect]:
        """Set the practice timezone and redraw the calendars of providers who use it.

        With ``apply_to_all`` true, every provider's own timezone is cleared too, so
        all of them use the practice timezone. One-off block events are deleted under
        each provider's old timezone and drawn again under the new one, as in
        set_provider_tz, because their times are wall-clock times.
        """
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        tz_name = body.get("timezone", "")
        if not tz_name or tz_name not in COMMON_TIMEZONES:
            return [
                JSONResponse(
                    {"error": f"Invalid timezone. Choose from: {', '.join(COMMON_TIMEZONES)}"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        apply_to_all = body.get("apply_to_all") is True

        own = get_all_provider_timezones()
        cleared = sorted(own) if apply_to_all else []
        all_blocks = get_all_blocks()
        all_recurring = get_all_recurring_blocks()
        all_rules = get_all_rules()
        scheduled = {r.provider_id for r in all_rules} | {b.provider_id for b in all_blocks} | {
            rb.provider_id for rb in all_recurring
        }
        # Providers on their own timezone keep it, unless it's being cleared or
        # provider timezones are switched off (then everyone follows the practice).
        follows_practice = apply_to_all or not is_feature_on("provider_timezones")
        moving = {pid for pid in scheduled if follows_practice or pid not in own}
        if tz_name == get_practice_timezone():
            # Same practice timezone: only providers whose own timezone is cleared move.
            moving = {pid for pid in moving if pid in cleared and own[pid] != tz_name}

        provider_blocks = [b for b in all_blocks if b.provider_id in moving]
        # Deleted under the old timezone, so this lookup cache must not be reused after the change.
        effects: list[Effect] = build_delete_blocks_effects(provider_blocks, keep_others=False)

        set_practice_timezone(tz_name)
        for pid in cleared:
            clear_provider_timezone(pid)
        for pid in sorted(moving):
            effects.extend(sync_provider_availability(pid))
        effects.extend(build_recurring_blocks_resync_effects([rb for rb in all_recurring if rb.provider_id in moving]))
        effects.extend(build_blocks_event_effects(provider_blocks))
        effects.extend(refresh_round_limits_for(moving, all_rules))

        log.info(
            "set_timezone: practice %s, %d own timezones cleared, %d providers redrawn, %d effects",
            tz_name, len(cleared), len(moving), len(effects),
        )
        message = f"Practice timezone set to {tz_name}"
        if apply_to_all:
            message += ". All providers use it."
        return [*effects, JSONResponse({
            "message": message,
            "timezone": tz_name,
            "cleared": len(cleared),
            "redrawn": len(moving),
        })]

    # ── Schedulable roles ─────────────────────────────────────────────

    @api.get("/roles")
    def get_roles(self) -> list[Response | Effect]:
        """Return configured schedulable role codes and the roles in this instance."""
        return [
            JSONResponse({
                "schedulable_roles": get_effective_schedulable_roles(),
                "configured": get_schedulable_roles() is not None,
                "fallback_active": is_provider_type_fallback_active(),
                "available": get_available_roles(),
            })
        ]

    @api.put("/roles")
    def set_roles(self) -> list[Response | Effect]:
        """Replace the set of schedulable role internal codes."""
        body, bad = self._object_body()
        return bad or self._save_roles(body)

    def _save_roles(self, body: dict) -> list[Response | Effect]:
        """Shared by the API route and the form fallback."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        codes = body.get("schedulable_roles")
        if not isinstance(codes, list):
            return [
                JSONResponse(
                    {"error": "schedulable_roles must be a list of role internal codes"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        normalized = [str(c).strip().upper() for c in codes if str(c).strip()]
        if not normalized:
            # An empty set would de-schedule every provider at once, clearing
            # availability instance-wide on one click. Reject rather than store it.
            return [
                JSONResponse(
                    {"error": "At least one schedulable role is required"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        set_schedulable_roles(normalized)
        log.info("set_roles: set %d schedulable roles", len(normalized))

        # Reconcile availability against the new role set so the change takes
        # effect immediately: providers who are no longer schedulable have their
        # availability events cleared (no longer bookable), and providers who
        # became schedulable have theirs (re)generated from their saved rules.
        effects = _reconcile_availability_to_roles()

        return [
            *effects,
            JSONResponse({
                "message": "Schedulable roles updated",
                "schedulable_roles": normalized,
            }),
        ]

    # ── Per-staff saved view ──────────────────────────────────────────

    @api.get("/my-view")
    def get_saved_view(self) -> list[Response | Effect]:
        """Return the provider ids this viewer saved as their default view."""
        return [JSONResponse({"provider_ids": get_my_view(_signed_in_staff_id(self.request))})]

    @api.put("/my-view")
    def save_saved_view(self) -> list[Response | Effect]:
        """Save the viewer's default view.

        The staff id comes from the session, never from the request body, so one
        person cannot overwrite another's saved view. There is no write-access
        check because this changes only what the viewer sees, not any shared
        configuration.
        """
        body, bad = self._object_body()
        return bad or self._save_view(body)

    def _save_view(self, body: dict) -> list[Response | Effect]:
        """Shared by the API route and the form fallback."""
        staff_id = _signed_in_staff_id(self.request)
        if not staff_id:
            return [
                JSONResponse(
                    {"error": "Could not identify the signed-in user"},
                    status_code=HTTPStatus.FORBIDDEN,
                )
            ]

        provider_ids = body.get("provider_ids")
        if not isinstance(provider_ids, list):
            return [
                JSONResponse(
                    {"error": "provider_ids must be a list of provider ids"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        cleaned = [str(pid).strip() for pid in provider_ids if str(pid).strip()]
        if cleaned:
            set_my_view(staff_id, cleaned)
        else:
            # An empty selection means "show everyone", not "show nobody".
            clear_my_view(staff_id)
        log.info("my_view: saved %d providers", len(cleaned))
        return [JSONResponse({"provider_ids": cleaned})]

    # ── Expired items ─────────────────────────────────────────────────

    def _expired_scope(self) -> list[str]:
        """Providers whose expired items this viewer may clear: the bookable providers they can edit."""
        access = _access(self.request, self.secrets)
        return [str(p["id"]) for p in get_active_providers() if access.can_edit(str(p["id"]))]

    def _expired_body_keys(self) -> list[str] | None:
        """The item keys in the request body. None if malformed."""
        body = self.request.json()
        keys = body.get("keys") if isinstance(body, dict) else None
        if not isinstance(keys, list):
            return None
        return [str(k) for k in keys]

    @api.get("/expired-summary")
    def get_expired_summary(self) -> list[Response | Effect]:
        """Items that ended over 30 days ago, for providers the viewer can edit, minus snoozed ones."""
        return [JSONResponse(expired_summary(self._expired_scope()))]

    @api.post("/expired/remove")
    def remove_expired_items(self) -> list[Response | Effect]:
        """Drop the picked items from the plugin's lists. Their past calendar events stay in Canvas."""
        keys = self._expired_body_keys()
        if keys is None:
            return [JSONResponse({"error": "keys must be a list of item keys"}, status_code=HTTPStatus.BAD_REQUEST)]
        removed = remove_expired(keys, self._expired_scope())
        noun = "item" if removed == 1 else "items"
        return [JSONResponse({"removed": removed, "message": f"Removed {removed} expired {noun} from the list"})]

    @api.post("/expired/snooze")
    def snooze_expired_items(self) -> list[Response | Effect]:
        """Hide the picked items for 30 days."""
        keys = self._expired_body_keys()
        if keys is None:
            return [JSONResponse({"error": "keys must be a list of item keys"}, status_code=HTTPStatus.BAD_REQUEST)]
        visible = {i["key"] for i in list_expired(self._expired_scope())}
        until = snooze_expired([k for k in keys if k in visible])
        return [JSONResponse({"until": until.isoformat()})]

    # ── Per-provider timezone ─────────────────────────────────────────

    @api.get("/provider-timezone")
    def get_provider_tz(self) -> list[Response | Effect]:
        """Return a provider's effective timezone."""
        params = self.request.query_params
        provider_id = params.get("provider_id", "")
        if not provider_id:
            return [JSONResponse({"error": "provider_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        denied = _check_view_access(self.request, self.secrets, provider_id)
        if denied:
            return denied
        # With provider timezones off, every provider works in the practice timezone
        # (tz_utils.provider_tz), so a saved one is not reported as theirs.
        explicit = get_provider_timezone(provider_id) if is_feature_on("provider_timezones") else None
        return [JSONResponse({
            "provider_id": provider_id,
            "timezone": explicit or get_practice_timezone(),
            "explicit": explicit is not None,
        })]

    @api.get("/provider-timezones/all")
    def get_all_provider_tzs(self) -> list[Response | Effect]:
        """Return the timezones in use for the providers the caller can view.

        Empty while provider timezones are off: everyone uses the practice timezone,
        and the saved ones come back when the switch is turned on again.
        """
        if not is_feature_on("provider_timezones"):
            return [JSONResponse({"timezones": {}})]
        access = _access(self.request, self.secrets)
        tzs = {pid: tz for pid, tz in get_all_provider_timezones().items() if access.can_view(pid)}
        return [JSONResponse({"timezones": tzs})]

    @api.put("/provider-timezone")
    def set_provider_tz(self) -> list[Response | Effect]:
        """Set a provider's timezone."""
        body, bad = self._object_body()
        if bad:
            return bad
        provider_id = body.get("provider_id", "")
        if not provider_id:
            return [JSONResponse({"error": "provider_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        tz_name = body.get("timezone", "")
        if not is_feature_on("provider_timezones"):
            return [JSONResponse({"error": "Provider timezones are turned off in Settings."}, status_code=HTTPStatus.BAD_REQUEST)]
        if not tz_name or tz_name not in COMMON_TIMEZONES:
            return [JSONResponse(
                {"error": f"Invalid timezone. Choose from: {', '.join(COMMON_TIMEZONES)}"},
                status_code=HTTPStatus.BAD_REQUEST,
            )]
        # One-off blocks store naive wall-clock times that are localized to the
        # provider TZ at sync time, so a TZ change must rebuild them or their
        # events keep the OLD TZ's UTC instant (midnight PT shows as 3 AM ET).
        # Delete the existing events *before* switching the TZ, so the delete's
        # time-range match hits the old-TZ events; then rebuild after the switch.
        provider_blocks = [b for b in get_all_blocks() if b.provider_id == provider_id]
        effects: list[Effect] = build_delete_blocks_effects(provider_blocks, keep_others=False)

        set_provider_timezone(provider_id, tz_name)

        # Re-sync this provider's calendar events with the new timezone
        effects.extend(sync_provider_availability(provider_id))
        effects.extend(build_recurring_blocks_resync_effects(
            [rb for rb in get_all_recurring_blocks() if rb.provider_id == provider_id]
        ))
        effects.extend(build_blocks_event_effects(provider_blocks))
        effects.extend(refresh_round_limits_for([provider_id], get_rules_for_provider(provider_id)))
        log.info("set_provider_tz: provider %s → %s, %d sync effects", provider_id, tz_name, len(effects))
        return [*effects, JSONResponse({
            "message": f"Provider timezone set to {tz_name}",
            "provider_id": provider_id,
            "timezone": tz_name,
        })]

    @api.delete("/provider-timezone/<provider_id>")
    def clear_provider_tz(self) -> list[Response | Effect]:
        """Clear a provider's explicit timezone, reverting to the practice default."""
        provider_id = self.request.path_params["provider_id"]
        denied = _check_write_access(self.request, self.secrets, [provider_id])
        if denied:
            return denied
        # Same as set_provider_tz: one-off blocks are naive wall-clock times, so delete
        # their events while the old TZ is still in effect, then rebuild after the clear.
        provider_blocks = [b for b in get_all_blocks() if b.provider_id == provider_id]
        effects: list[Effect] = build_delete_blocks_effects(provider_blocks, keep_others=False)

        clear_provider_timezone(provider_id)
        # Re-sync so the provider's events move to the practice-default timezone.
        effects.extend(sync_provider_availability(provider_id))
        effects.extend(build_recurring_blocks_resync_effects(
            [rb for rb in get_all_recurring_blocks() if rb.provider_id == provider_id]
        ))
        effects.extend(build_blocks_event_effects(provider_blocks))
        effects.extend(refresh_round_limits_for([provider_id], get_rules_for_provider(provider_id)))
        default_tz = get_practice_timezone()
        log.info("clear_provider_tz: provider %s → default (%s), %d sync effects", provider_id, default_tz, len(effects))
        return [*effects, JSONResponse({
            "message": f"Provider now uses the practice default ({default_tz})",
            "provider_id": provider_id,
            "timezone": default_tz,
            "explicit": False,
        })]

    @api.put("/provider-timezones/bulk")
    def set_provider_tz_bulk(self) -> list[Response | Effect]:
        """Set the same timezone for multiple providers at once."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        if not is_feature_on("provider_timezones"):
            return [JSONResponse({"error": "Provider timezones are turned off in Settings."}, status_code=HTTPStatus.BAD_REQUEST)]
        provider_ids = body.get("provider_ids", [])
        tz_name = body.get("timezone", "")
        if not provider_ids:
            return [JSONResponse({"error": "provider_ids is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if not isinstance(provider_ids, list) or not all(is_uuid(p) for p in provider_ids):
            return self._bad_request("provider_ids must be a list of staff ids")
        # Saved schedules use the undashed form, so dashed ids are converted before any match.
        provider_ids = list(dict.fromkeys(_canonical_id(p) for p in provider_ids))
        if not tz_name or tz_name not in COMMON_TIMEZONES:
            return [JSONResponse(
                {"error": f"Invalid timezone. Choose from: {', '.join(COMMON_TIMEZONES)}"},
                status_code=HTTPStatus.BAD_REQUEST,
            )]
        # Delete existing one-off block events under each provider's OLD tz first
        # (before any set_provider_timezone call), then rebuild after the switch
        # so naive wall-clock block times re-anchor to the new TZ. See set_provider_tz.
        provider_blocks = [b for b in get_all_blocks() if b.provider_id in provider_ids]
        effects: list[Effect] = build_delete_blocks_effects(provider_blocks, keep_others=False)

        for pid in provider_ids:
            set_provider_timezone(pid, tz_name)
            effects.extend(sync_provider_availability(pid))
        effects.extend(build_recurring_blocks_resync_effects(
            [rb for rb in get_all_recurring_blocks() if rb.provider_id in provider_ids]
        ))
        effects.extend(build_blocks_event_effects(provider_blocks))
        effects.extend(refresh_round_limits_for(provider_ids))
        log.info("set_provider_tz_bulk: %d providers → %s, %d sync effects", len(provider_ids), tz_name, len(effects))
        return [*effects, JSONResponse({
            "message": f"Timezone set to {tz_name} for {len(provider_ids)} providers",
            "timezone": tz_name,
            "count": len(provider_ids),
        })]

    # ── Admin UI serving ──────────────────────────────────────────────

    # ── Settings: new rule defaults and access control ────────────────

    def _bad_request(self, message: str) -> list[Response | Effect]:
        return [JSONResponse({"error": message}, status_code=HTTPStatus.BAD_REQUEST)]

    def _object_body(self) -> tuple[dict, list[Response | Effect] | None]:
        """The JSON body, or a 400 when it isn't an object (a list or string would crash body.get)."""
        body = self.request.json()
        if isinstance(body, dict):
            return body, None
        return {}, self._bad_request(_NOT_AN_OBJECT)

    @api.get("/settings")
    def get_settings(self) -> list[Response | Effect]:
        """Everything the Settings tab shows. Admins only, since it lists staff and roles."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        config = get_access_config()
        # Settings admins once; the secret's are added without another query.
        from_settings = admin_ids({}, config)
        admins = from_settings | secret_admin_ids(self.secrets)
        staff = get_staff_directory()
        roles = get_available_roles()
        saved_role_names = role_names(config.get("admin_role_codes", []))
        names = {s["id"]: s["name"] for s in staff}
        facilities = _facility_list()
        # Whose saved facilities to read: the schedulable providers. A failure here is left
        # to raise, so it reaches monitoring instead of quietly showing fewer facilities.
        schedulable_ids = get_schedulable_provider_ids()
        return [JSONResponse({
            "features": get_features(),
            "rule_defaults": get_rule_defaults(),
            "access": {**config, "default_access": effective_default_access(self.secrets, config)},
            "admins": [{"id": a, "name": names.get(a, "")} for a in sorted(admins)],
            "secret_admins": sorted(secret_admin_ids(self.secrets)),
            # Where admin comes from now: Settings, the secret, or only Canvas Support
            # (no admins saved, or none of them active).
            "admins_from": "settings" if from_settings else ("secret" if admins else "canvas_support"),
            "admin_warnings": _admin_warnings(config, {_canonical_id(i) for i in names}, saved_role_names),
            "roles": roles,
            # Names for the saved admin roles, including ones no active staff hold, which
            # the roles list above leaves out.
            "admin_role_names": saved_role_names,
            "staff": staff,
            "locations": get_active_locations(),
            "facilities": facilities,
            "provider_facilities": get_provider_facilities({f["id"] for f in facilities}, schedulable_ids),
        })]

    @api.put("/settings/features")
    def put_feature(self) -> list[Response | Effect]:
        """Turn a Scheduling feature on or off. Turning one off needs a choice (engine.features.CHOICES)."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        feature = str(body.get("feature", ""))
        on = body.get("on")
        if not isinstance(on, bool):
            return self._bad_request("on must be true or false")
        try:
            effects = apply_feature_change(feature, on, str(body.get("choice", "") or ""))
        except ValueError as exc:
            return self._bad_request(str(exc))
        log.info("settings: %s turned %s by %s", feature, "on" if on else "off", _signed_in_staff_id(self.request))
        return [*effects, JSONResponse({"features": get_features(), "changed": len(effects)})]

    @api.get("/settings/affected/<feature>")
    def get_affected(self) -> list[Response | Effect]:
        """What turning a feature off would affect, for the "View affected items" table."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        feature = self.request.path_params["feature"]
        if feature not in CHOICES:
            return self._bad_request(f"Unknown feature: {feature}")
        return [JSONResponse(affected_items(feature))]

    @api.put("/settings/rule-defaults")
    def put_rule_defaults(self) -> list[Response | Effect]:
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        try:
            saved = set_rule_defaults(body)
        except ValueError as exc:
            return self._bad_request(str(exc))
        return [JSONResponse({"rule_defaults": saved})]

    @api.put("/settings/access")
    def put_access(self) -> list[Response | Effect]:
        """Change the admins and/or default access. Any key may be left out.

        ``admin_role_codes`` and ``admin_staff_ids`` are sent together and replace
        the saved admins. A change that would leave out the person saving it is
        refused, so nobody can lock themselves out of Settings; Canvas Support is
        always an admin, so it may save any admins.
        """
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        # Checked before anything is saved, so a bad level doesn't leave the admins half-changed.
        if "default_access" in body and str(body.get("default_access")) not in ACCESS_LEVELS:
            return self._bad_request(f"Default access must be one of: {', '.join(ACCESS_LEVELS)}")
        try:
            if "admin_role_codes" in body or "admin_staff_ids" in body:
                role_codes = body.get("admin_role_codes", [])
                staff_ids = body.get("admin_staff_ids", [])
                if not isinstance(role_codes, list) or not isinstance(staff_ids, list):
                    return self._bad_request("admin_role_codes and admin_staff_ids must be lists")
                known_roles = {r["code"] for r in get_available_roles()}
                if any(str(c).strip().upper() not in known_roles for c in role_codes):
                    return self._bad_request("No active staff hold that role")
                active = {_canonical_id(s["id"]) for s in get_staff_directory()}
                if any(_canonical_id(str(s)) not in active for s in staff_ids):
                    return self._bad_request("Admins must be active Canvas staff")
                # Saved undashed, as Staff ids are, so names and warnings can find them.
                staff_ids = [_canonical_id(str(s)) for s in staff_ids]
                proposed = {**get_access_config(), "admin_role_codes": [str(c) for c in role_codes],
                            "admin_staff_ids": staff_ids, "admins_saved": True}
                saver = _signed_in_staff_id(self.request)
                if saver != CANVAS_SUPPORT_KEY and saver not in admin_ids(self.secrets, proposed):
                    return self._bad_request(
                        "This would remove you from the admins and lock you out of Settings. "
                        "Add yourself, or a role you hold, before saving."
                    )
                set_admins(role_codes, staff_ids)
            if "default_access" in body:
                set_default_access(str(body.get("default_access")))
        except ValueError as exc:
            return self._bad_request(str(exc))
        log.info("settings: access changed by %s: %s", _signed_in_staff_id(self.request), sorted(body.keys()))
        return [JSONResponse({"access": get_access_config()})]

    @api.put("/settings/provider-facilities")
    def put_provider_facilities(self) -> list[Response | Effect]:
        """Replace the facilities one provider rounds at. They're listed first when adding a round."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        provider_id = str(body.get("provider_id", "") or "")
        if provider_id not in get_schedulable_provider_ids():
            return self._bad_request("Choose a provider who can be scheduled")
        try:
            saved = set_provider_facilities(provider_id, body.get("facility_ids"))
        except ValueError as exc:
            return self._bad_request(str(exc))
        log.info("settings: facilities for %s set to %d by %s", provider_id, len(saved), _signed_in_staff_id(self.request))
        return [JSONResponse({"provider_id": provider_id, "facility_ids": saved})]

    @api.get("/settings/facility-suggestions/<provider_id>")
    def get_facility_suggestions(self) -> list[Response | Effect]:
        """Facilities on the charts of a provider's patients, with patient counts."""
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        provider_id = self.request.path_params["provider_id"]
        if provider_id not in get_schedulable_provider_ids():
            return self._bad_request("Choose a provider who can be scheduled")
        return [JSONResponse({"provider_id": provider_id, "suggestions": facility_suggestions(provider_id)})]

    @api.post("/settings/groups")
    def post_group(self) -> list[Response | Effect]:
        return self._save_group("")

    @api.put("/settings/groups/<group_id>")
    def put_group(self) -> list[Response | Effect]:
        return self._save_group(self.request.path_params["group_id"])

    def _save_group(self, group_id: str) -> list[Response | Effect]:
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        body, bad = self._object_body()
        if bad:
            return bad
        active = {_canonical_id(s["id"]) for s in get_staff_directory()}
        schedulers = body.get("schedulers", [])
        providers = body.get("providers", [])
        if not isinstance(schedulers, list) or not isinstance(providers, list):
            return self._bad_request("schedulers and providers must be lists of staff ids")
        # Saved ids are undashed, as put_access saves them; dashed ids are converted first.
        schedulers = [_canonical_id(str(x)) for x in schedulers]
        providers = [_canonical_id(str(x)) for x in providers]
        unknown = [x for x in [*schedulers, *providers] if x not in active]
        if unknown:
            return self._bad_request(f"{len(unknown)} selected staff are not active Canvas staff")
        try:
            group = save_group(str(body.get("name", "")), schedulers, providers, group_id)
        except ValueError as exc:
            return self._bad_request(str(exc))
        log.info("settings: group %s saved by %s", group["id"], _signed_in_staff_id(self.request))
        return [JSONResponse({"group": group, "access": get_access_config()})]

    @api.delete("/settings/groups/<group_id>")
    def remove_group(self) -> list[Response | Effect]:
        denied = _check_write_access(self.request, self.secrets, admin_only=True)
        if denied:
            return denied
        if not delete_group(self.request.path_params["group_id"]):
            return [JSONResponse({"error": "Group not found"}, status_code=HTTPStatus.NOT_FOUND)]
        log.info("settings: group %s deleted by %s", self.request.path_params["group_id"], _signed_in_staff_id(self.request))
        return [JSONResponse({"access": get_access_config()})]

    @api.get("/availability-admin")
    def get_admin_ui(self) -> list[Response | Effect]:
        """Serve the main admin UI page with pre-rendered data.

        Any signed-in staff member can open it; what they see and can change
        follows engine.access.
        """
        if not _signed_in_staff_id(self.request):
            return [HTMLResponse(ACCESS_DENIED_HTML, status_code=HTTPStatus.FORBIDDEN)]

        # Pre-render all initial data so the page doesn't need fetch()
        preloaded = self._build_preloaded_data()
        html = render_admin_page(preloaded)
        return [HTMLResponse(html, status_code=HTTPStatus.OK)]

    def _build_preloaded_data(self) -> dict:
        """Gather all data needed for the initial page render."""
        try:
            providers = _mark_viewer(get_active_providers(), _signed_in_staff_id(self.request))
        except Exception:
            providers = []
        try:
            locations = get_active_locations()
        except Exception:
            locations = []
        try:
            visit_types = get_scheduleable_visit_types()
        except Exception:
            visit_types = []

        tz = get_practice_timezone()

        # Restrict the overview to currently-schedulable providers (the
        # `providers` list above is already the schedulable set). De-scheduled
        # providers drop off the screen; their saved rules are kept.
        access = _access(self.request, self.secrets)
        sorted_overview = _build_overview(
            access, {str(p["id"]) for p in providers}, locations, visit_types, tz
        )
        for p in providers:
            p["can_edit"] = access.can_edit(str(p["id"]))

        return {
            "providers": {"providers": providers, "count": len(providers)},
            "locations": {"locations": locations, "count": len(locations)},
            "visit_types": {"visit_types": visit_types, "count": len(visit_types)},
            "timezone": {"timezone": tz, "available": COMMON_TIMEZONES},
            "overview": {"providers": sorted_overview},
            "my_view": {"provider_ids": get_my_view(_signed_in_staff_id(self.request))},
            "csv_template": generate_template_csv(),
            "access": access.summary(),
            "features": get_features(),
            "rule_defaults": get_rule_defaults(),
            "facilities": self._round_facilities({str(p["id"]) for p in providers}),
        }

    def _round_facilities(self, provider_ids: set[str] | None = None) -> dict[str, Any]:
        """Facilities for the round and facility block forms' Facility lists.

        Sent while rounds are on, or off with saved rounds kept on calendars, so a
        kept round's facility still shows when it is edited, and while facility
        blocks are on. Patient counts come separately (GET /facility-patient-counts).
        """
        if not is_feature_on("facility_blocks") and not is_feature_on("facility_rounds") and not rounds_drawn():
            return {"facilities": [], "by_provider": {}}
        facilities = _facility_list()
        return {
            "facilities": facilities,
            "by_provider": get_provider_facilities({f["id"] for f in facilities}, provider_ids),
        }

    @api.post("/form-action")
    def handle_form_action(self) -> list[Response | Effect]:
        """Handle form-encoded write operations when fetch() is blocked by CSP.

        Accepts form fields: _method, _path, _body (JSON string).
        Dispatches to write handler, then returns admin page with fresh data.
        """
        # Each write handler checks access itself; the page sent back is filtered to what the caller can view.
        if not _signed_in_staff_id(self.request):
            return [HTMLResponse(ACCESS_DENIED_HTML, status_code=HTTPStatus.FORBIDDEN)]
        form = self.request.form_data()
        method = form.get("_method").value.upper() if form.get("_method") else "POST"
        path = form.get("_path").value if form.get("_path") else ""
        body_str = form.get("_body").value if form.get("_body") else "{}"

        try:
            body = json.loads(body_str)
        except json.JSONDecodeError:
            body = {}

        log.info("form-action: method=%s path=%s", method, path)

        write_effects = self._dispatch_write(method, path, body)

        # Return the admin page with fresh pre-rendered data
        preloaded = self._build_preloaded_data()

        # Extract flash message from write result
        flash = ""
        for fx in write_effects:
            if hasattr(fx, "content") and hasattr(fx, "status_code"):
                try:
                    msg_data = json.loads(getattr(fx, "content", b"{}"))
                    if "message" in msg_data:
                        flash = msg_data["message"]
                    elif "error" in msg_data:
                        flash = "Error: " + msg_data["error"]
                except Exception:
                    pass
        if flash:
            preloaded["flash"] = flash

        html = render_admin_page(preloaded)
        non_response_effects = [fx for fx in write_effects if not hasattr(fx, "status_code")]
        return [*non_response_effects, HTMLResponse(html, status_code=HTTPStatus.OK)]

    def _dispatch_write(self, method: str, path: str, body: dict) -> list[Response | Effect]:
        """Route a form-submitted write to the correct handler logic."""
        try:
            return self._do_dispatch(method, path, body)
        except Exception:
            log.exception("form-action dispatch error: %s %s", method, path)
            return [JSONResponse({"error": "Server error"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]

    def _do_dispatch(self, method: str, path: str, body: dict) -> list[Response | Effect]:
        """Run a form-submitted write through the same route the page's fetch() would hit.

        The routes read their body and path from ``self.request``, so for the
        call it is swapped for one carrying the form's JSON body and the path's
        parameters, keeping the signed-in staff member's headers.
        """
        routes: list[tuple[str, str, Callable[[], list[Response | Effect]]]] = [
            ("POST", "rules", self.create_or_update_rule),
            ("PUT", "rules", self.update_rule_group),
            ("DELETE", "rules/<provider_id>/<rule_id>", self.delete_rule),
            ("DELETE", "rules/<provider_id>", self.delete_provider_rules),
            ("POST", "rules/<provider_id>/<rule_id>/overrides", self.add_override),
            ("DELETE", "rules/<provider_id>/<rule_id>/overrides/<override_date>", self.remove_override),
            ("POST", "blocks", self.create_block),
            ("PUT", "blocks", self.update_block),
            ("DELETE", "blocks/<provider_id>/<block_id>", self.delete_block_endpoint),
            ("POST", "recurring-blocks", self.create_recurring_block),
            ("PUT", "recurring-blocks", self.update_recurring_block),
            ("DELETE", "recurring-blocks/<provider_id>/<block_id>", self.delete_recurring_block_endpoint),
            ("PUT", "timezone", self.set_timezone),
            ("PUT", "provider-timezone", self.set_provider_tz),
            ("DELETE", "provider-timezone/<provider_id>", self.clear_provider_tz),
            ("PUT", "provider-timezones/bulk", self.set_provider_tz_bulk),
            ("PUT", "roles", self.set_roles),
            ("PUT", "my-view", self.save_saved_view),
            ("POST", "expired/remove", self.remove_expired_items),
            ("POST", "expired/snooze", self.snooze_expired_items),
        ]
        p, _, query_string = path.strip("/").partition("?")
        query = dict(pair.partition("=")[::2] for pair in query_string.split("&") if pair)
        for route_method, pattern, route in routes:
            params = _match_path(pattern, p) if route_method == method else None
            if params is None:
                continue
            original = self.request
            _set_request(self, _form_request(original.headers, params, body, query))
            try:
                return route()
            finally:
                _set_request(self, original)
        return [JSONResponse({"error": f"Unknown: {method} /{p}"}, status_code=HTTPStatus.BAD_REQUEST)]

    # ── Static assets ────────────────────────────────────────────────

    @api.get("/admin.css")
    def get_admin_css(self) -> list[Response | Effect]:
        """Serve the admin UI stylesheet."""
        return [
            Response(
                render_to_string("static/css/admin.css").encode(),
                status_code=HTTPStatus.OK,
                content_type="text/css",
                headers={"Cache-Control": "no-cache"},
            )
        ]

    @api.get("/admin.js")
    def get_admin_js(self) -> list[Response | Effect]:
        """Serve the admin UI JavaScript."""
        return [
            Response(
                render_to_string("static/js/admin.js").encode(),
                status_code=HTTPStatus.OK,
                content_type="application/javascript",
                headers={"Cache-Control": "no-cache"},
            )
        ]

    @api.get("/theme.css")
    def get_theme_css(self) -> list[Response | Effect]:
        """Serve the theme layered over admin.css (the Dot Phrases admin look)."""
        return [
            Response(
                render_to_string("static/css/theme.css").encode(),
                status_code=HTTPStatus.OK,
                content_type="text/css",
                headers={"Cache-Control": "no-cache"},
            )
        ]

    @api.get("/settings.js")
    def get_settings_js(self) -> list[Response | Effect]:
        """Serve the Settings tab script."""
        return [
            Response(
                render_to_string("static/js/settings.js").encode(),
                status_code=HTTPStatus.OK,
                content_type="application/javascript",
                headers={"Cache-Control": "no-cache"},
            )
        ]

    @api.get("/tokens.css")
    def get_tokens_css(self) -> list[Response | Effect]:
        """Serve the Canvas design system tokens."""
        return [
            Response(
                render_to_string("static/tokens.css").encode(),
                status_code=HTTPStatus.OK,
                content_type="text/css",
            )
        ]

    @api.get("/typography.css")
    def get_typography_css(self) -> list[Response | Effect]:
        """Serve the Canvas design system typography."""
        return [
            Response(
                render_to_string("static/typography.css").encode(),
                status_code=HTTPStatus.OK,
                content_type="text/css",
            )
        ]

    @api.get("/canvas-components.js")
    def get_canvas_components(self) -> list[Response | Effect]:
        """Serve the Canvas design system web components."""
        return [
            Response(
                render_to_string("static/canvas-components.js").encode(),
                status_code=HTTPStatus.OK,
                content_type="application/javascript",
            )
        ]

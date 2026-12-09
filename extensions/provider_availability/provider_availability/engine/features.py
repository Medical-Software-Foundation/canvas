"""Turning a Scheduling feature on or off, and what that does to calendars.

Each switch is read where its events are drawn (engine.settings.is_feature_on),
so turning one off stops new events at once. This module handles what is
already on calendars: the admin picks keep or remove, and it lists the items a
change would affect so they can see them first.

Choices per feature (``choice`` in ``apply_feature_change``):

- buffers: "keep" (each buffer stays until its appointment passes) or "remove"
- lead_time: "keep" (blocks run out on their own, within a day) or "remove"
- holds: "keep" (existing holds keep working, releasing each day as it arrives;
  no new ones) or "remove"
- overrides: "keep" (existing overrides keep applying; no new ones) or "stop"
  (those dates go back to regular hours)
- provider_timezones: no choice; every provider moves to the practice timezone
- facility_rounds: "keep" (saved rounds stay bookable; no new ones) or "remove"
  (saved rounds come off calendars; the rules are kept, so turning the switch
  back on draws them again)
- facility_blocks: "keep" only. Saved facility blocks stay on calendars and can
  still be edited or deleted; no new ones can be added

Turning a feature back on needs no choice: the next sync or background run
draws its events again, and overrides and timezones are re-synced at once.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from canvas_sdk.effects import Effect
from canvas_sdk.effects.calendar import Event as EventEffect
from canvas_sdk.v1.data.appointment import Appointment
from canvas_sdk.v1.data.calendar import Event as EventModel
from django.db.models import Q
from logger import log

from provider_availability.engine.admin_calendar import admin_calendar_ids_by_provider
from provider_availability.engine.event_sync import (
    HOLD_TITLE_PREFIXES,
    LEAD_TIME_TITLE,
    _hold_event_ids,
    build_provider_hold_refresh_effects,
    build_blocks_event_effects,
    build_delete_blocks_effects,
    build_provider_lead_time_effects,
    build_recurring_blocks_resync_effects,
    delete_all_lead_time_events,
    sync_provider_availability,
)
from provider_availability.engine.provider_resolver import get_provider_displays
from provider_availability.engine.roles import get_schedulable_provider_ids
from provider_availability.engine.round_limits import refresh_provider as refresh_round_limits
from provider_availability.engine.round_limits import refresh_providers as refresh_round_limits_for
from provider_availability.engine.settings import FEATURES, set_feature
from provider_availability.engine.storage import (
    get_all_blocks,
    get_all_provider_timezones,
    get_all_recurring_blocks,
    get_all_rules,
    get_blocks_for_provider,
    get_practice_timezone,
    get_recurring_blocks_for_provider,
    get_rules_for_provider,
)
from provider_availability.engine.tz_utils import provider_tz, to_provider_naive

BUFFER_TITLE = "Buffer"  # protocols/appointment_buffer.py draws these
CHOICES = {
    "buffers": ("keep", "remove"),
    "lead_time": ("keep", "remove"),
    "holds": ("keep", "remove"),
    "overrides": ("keep", "stop"),
    "provider_timezones": ("move",),
    "facility_rounds": ("keep", "remove"),
    "facility_blocks": ("keep",),
}
# Rows listed per feature in the affected-items table. The count is exact; the
# list stops here so one request stays small on a large practice.
MAX_ROWS = 500


# ── Who has events ────────────────────────────────────────────────────

def _providers_with_schedules() -> list[str]:
    """Every provider with a saved rule or block, which is everyone the plugin draws for."""
    ids = {r.provider_id for r in get_all_rules()}
    ids |= {b.provider_id for b in get_all_blocks()}
    ids |= {b.provider_id for b in get_all_recurring_blocks()}
    return sorted(ids)


def _calendars_by_owner(provider_ids: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """All these providers' Administrative calendar ids, and which providers own each one."""
    owners: dict[str, list[str]] = {}
    for pid, cal_ids in admin_calendar_ids_by_provider(provider_ids).items():
        for cal_id in cal_ids:
            owners.setdefault(cal_id, []).append(pid)
    return sorted(owners), owners


def _future_events_by_provider(provider_ids: list[str], title_q: Q, now: dt.datetime) -> dict[str, list[EventModel]]:
    """Each provider's future events with these titles, for every provider in three queries."""
    cal_ids, owners = _calendars_by_owner(provider_ids)
    by_provider: dict[str, list[EventModel]] = {}
    if not cal_ids:
        return by_provider
    for evt in EventModel.objects.filter(
        title_q, calendar__id__in=cal_ids, is_cancelled=False, ends_at__gt=now
    ).order_by("starts_at"):
        for pid in owners.get(str(evt.calendar_id), []):
            by_provider.setdefault(pid, []).append(evt)
    return by_provider


def _title_q(feature: str) -> Q:
    if feature == "buffers":
        return Q(title__startswith=BUFFER_TITLE)
    if feature == "lead_time":
        return Q(title=LEAD_TIME_TITLE)
    q = Q()
    for prefix in HOLD_TITLE_PREFIXES:
        q |= Q(title__startswith=prefix)
    return q


# ── Formatting ────────────────────────────────────────────────────────

def _clock(t: dt.datetime | dt.time) -> str:
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def _span(a: dt.datetime, b: dt.datetime) -> str:
    return f"{_clock(a)} – {_clock(b)}"


def _day(d: dt.date) -> str:
    return f"{d:%a} {d:%b} {d.day}"


def _zone(provider_id: str, when: dt.datetime) -> str:
    """Short timezone name ("PDT", "EST") for a time on a provider's calendar.

    ``when`` is aware, or naive in the provider's timezone (as override times are).
    """
    tz = provider_tz(provider_id)
    local = when.astimezone(tz) if when.tzinfo is not None else when.replace(tzinfo=tz)
    return local.strftime("%Z")


def _minutes(a: dt.datetime, b: dt.datetime) -> int:
    return int((b - a).total_seconds() // 60)


# ── Affected items ────────────────────────────────────────────────────

def _appointment_starts(provider_ids: list[str], now: dt.datetime) -> dict[str, set[dt.datetime]]:
    """Each provider's appointment start times from a day back, in one query."""
    starts: dict[str, set[dt.datetime]] = {}
    for pid, start in Appointment.objects.filter(
        provider__id__in=provider_ids, start_time__gte=now - dt.timedelta(days=1), entered_in_error__isnull=True
    ).values_list("provider__id", "start_time"):
        starts.setdefault(str(pid), set()).add(start)
    return starts


def _event_rows(
    feature: str, provider_id: str, events: list[EventModel], appt_starts: set[dt.datetime]
) -> list[list[str]]:
    """``appt_starts`` tells pre-buffers from post-buffers: a pre-buffer ends when its appointment starts."""
    rows: list[list[str]] = []
    for evt in events:
        start = to_provider_naive(evt.starts_at, provider_id)
        end = to_provider_naive(evt.ends_at, provider_id)
        zone = _zone(provider_id, evt.starts_at)
        if feature == "buffers":
            before = evt.ends_at in appt_starts
            appt_time = end if before else start
            rows.append([_day(start.date()), f"{_clock(appt_time)} {zone}", f"{_minutes(start, end)} min {'before' if before else 'after'}"])
        elif feature == "lead_time":
            rows.append([_day(start.date()), f"{_span(start, end)} {zone}"])
        else:
            kind = "Next-day" if "Next" in (evt.title or "") else "Same-day"
            rows.append([_day(start.date()), f"{_span(start, end)} {zone}", kind])
    return rows


def _override_rows(provider_id: str, today: dt.date) -> list[list[str]]:
    rows: list[tuple[dt.date, list[str]]] = []
    for rule in get_rules_for_provider(provider_id):
        for ovr in rule.date_overrides:
            if ovr.date < today:
                continue
            if ovr.is_closed or not ovr.time_windows:
                change = "Closed"
            else:
                zone = _zone(provider_id, dt.datetime.combine(ovr.date, ovr.time_windows[0].start))
                change = ", ".join(f"{_clock(w.start)} – {_clock(w.end)}" for w in ovr.time_windows) + f" {zone}"
            rows.append((ovr.date, [_day(ovr.date), change, ovr.reason or ""]))
    return [r for _, r in sorted(rows, key=lambda pair: pair[0])]


def _round_rows(provider_id: str) -> list[list[str]]:
    """One row per saved facility round: where, when, and the visit limit."""
    rows: list[list[str]] = []
    for rule in get_rules_for_provider(provider_id):
        if not rule.is_round or not rule.is_active:
            continue
        days = ", ".join(d.capitalize()[:3] for d in rule.weekly_schedule) if rule.recurrence_frequency != "daily" else "Daily"
        limit = f"Up to {rule.max_visits}" if rule.max_visits else "No limit"
        rows.append([rule.facility_name or "Facility", days, limit])
    return rows


def _facility_block_rows(provider_id: str, today: dt.date) -> list[list[str]]:
    """One row per facility block still to come: the facility and when."""
    rows: list[list[str]] = []
    for block in get_blocks_for_provider(provider_id):
        if block.facility_id and block.end.date() >= today:
            when = _day(block.start.date()) + ("" if block.all_day else ", " + _span(block.start, block.end))
            rows.append([block.facility_name or "Facility", when])
    for rb in get_recurring_blocks_for_provider(provider_id):
        if rb.facility_id and rb.is_active and (rb.effective_end is None or rb.effective_end >= today):
            days = ", ".join(d.capitalize()[:3] for d in rb.weekly_schedule) if rb.recurrence_frequency != "daily" else "Daily"
            rows.append([rb.facility_name or "Facility", days])
    return rows


def affected_items(feature: str, now: dt.datetime | None = None) -> dict[str, Any]:
    """What turning ``feature`` off would affect, grouped by provider.

    Returns ``{"feature", "total", "columns", "providers": [{"provider_id",
    "name", "count", "rows"}]}``. For provider timezones each provider has one
    row: their timezone and the practice timezone they would move to.
    Raises ValueError for an unknown feature.
    """
    if feature not in FEATURES:
        raise ValueError(f"Unknown feature: {feature}")
    now = now or dt.datetime.now(dt.UTC)
    columns = {
        "buffers": ["Date", "Appointment", "Buffer"],
        "lead_time": ["Date", "Blocked"],
        "holds": ["Date", "Time", "Type"],
        "overrides": ["Date", "Change", "Reason"],
        "provider_timezones": ["Current timezone", "New timezone"],
        "facility_rounds": ["Facility", "Days", "Visits per round"],
        "facility_blocks": ["Facility", "When"],
    }[feature]

    by_provider: dict[str, list[list[str]]] = {}
    if feature == "provider_timezones":
        practice = get_practice_timezone()
        # Only providers the plugin shows; a stored timezone can outlive a provider's schedulable role.
        listed = get_schedulable_provider_ids()
        for pid, tz_name in get_all_provider_timezones().items():
            if tz_name and tz_name != practice and pid in listed:
                by_provider[pid] = [[tz_name, practice]]
    else:
        scheduled = _providers_with_schedules()
        events_by_provider: dict[str, list[EventModel]] = {}
        starts_by_provider: dict[str, set[dt.datetime]] = {}
        if feature in ("buffers", "lead_time", "holds"):
            events_by_provider = _future_events_by_provider(scheduled, _title_q(feature), now)
            if feature == "buffers" and events_by_provider:
                starts_by_provider = _appointment_starts(sorted(events_by_provider), now)
        for pid in scheduled:
            if feature == "overrides":
                rows = _override_rows(pid, to_provider_naive(now, pid).date())
            elif feature == "facility_rounds":
                rows = _round_rows(pid)
            elif feature == "facility_blocks":
                rows = _facility_block_rows(pid, to_provider_naive(now, pid).date())
            else:
                rows = _event_rows(feature, pid, events_by_provider.get(pid, []), starts_by_provider.get(pid, set()))
            if rows:
                by_provider[pid] = rows

    names = get_provider_displays(list(by_provider)) if by_provider else {}
    providers: list[dict[str, Any]] = [
        {"provider_id": pid, "name": names.get(pid, {}).get("name", ""), "count": len(rows), "rows": rows}
        for pid, rows in by_provider.items()
    ]
    # Sorted first, so the MAX_ROWS rows shown belong to the providers listed first.
    providers.sort(key=lambda p: (p["name"].split(" ")[-1].lower(), p["name"].lower()))
    total = 0
    shown = 0
    for p in providers:
        total += p["count"]
        p["rows"] = p["rows"][: max(0, MAX_ROWS - shown)]
        shown += len(p["rows"])
    return {"feature": feature, "total": total, "columns": columns, "providers": providers}


# ── Applying a change ─────────────────────────────────────────────────

def _delete_future(feature: str, now: dt.datetime) -> list[Effect]:
    if feature == "lead_time":
        return delete_all_lead_time_events()
    # One pass for every provider: their calendars, then one event query across them.
    cal_ids, _ = _calendars_by_owner(_providers_with_schedules())
    if not cal_ids:
        return []
    if feature == "holds":
        return [EventEffect(event_id=eid).delete() for eid in _hold_event_ids(cal_ids)]
    return [
        EventEffect(event_id=str(eid)).delete()
        for eid in EventModel.objects.filter(
            _title_q(feature), calendar__id__in=cal_ids, is_cancelled=False, ends_at__gt=now
        ).values_list("id", flat=True)
    ]


def _resync_availability(provider_ids: list[str]) -> list[Effect]:
    """Redraw availability and lead time for these providers, after overrides or timezones change."""
    schedulable = get_schedulable_provider_ids()
    effects: list[Effect] = []
    for pid in provider_ids:
        effects.extend(sync_provider_availability(pid, schedulable_ids=schedulable))
        effects.extend(build_provider_lead_time_effects(pid, get_rules_for_provider(pid)))
    return effects


def _redraw_for_timezone_change(provider_ids: list[str], flip: Any) -> list[Effect]:
    """Rebuild these providers' events around a timezone change made by ``flip()``.

    One-off blocks are deleted before the change, while their events still
    carry the old timezone's times, and redrawn after it, the same way a single
    provider's timezone change is handled.
    """
    blocks = [b for b in get_all_blocks() if b.provider_id in provider_ids]
    # Its lookup cache holds the old timezones, so the redraw below builds its own.
    effects: list[Effect] = build_delete_blocks_effects(blocks, keep_others=False)
    flip()
    effects.extend(_resync_availability(provider_ids))
    effects.extend(build_recurring_blocks_resync_effects(
        [rb for rb in get_all_recurring_blocks() if rb.provider_id in provider_ids]
    ))
    effects.extend(build_blocks_event_effects(blocks))
    effects.extend(refresh_round_limits_for(provider_ids))
    return effects


def apply_feature_change(feature: str, on: bool, choice: str = "") -> list[Effect]:
    """Turn ``feature`` on or off and return the calendar effects that go with it.

    Raises ValueError for an unknown feature or a choice that feature doesn't offer.
    """
    if feature not in FEATURES:
        raise ValueError(f"Unknown feature: {feature}")
    if not on and choice not in CHOICES[feature]:
        raise ValueError(f"Choose one of: {', '.join(CHOICES[feature])}")
    now = dt.datetime.now(dt.UTC)
    effects: list[Effect] = []

    if feature == "provider_timezones":
        moved = [pid for pid, tz in get_all_provider_timezones().items() if tz]
        effects = _redraw_for_timezone_change(moved, lambda: set_feature(feature, on))
    elif feature == "facility_rounds":
        set_feature(feature, on, keep_existing_overrides=(choice != "remove"))
        if on or choice == "remove":
            # Rounds come back on, or come off: redraw every provider who has one.
            with_rounds = sorted({r.provider_id for r in get_all_rules() if r.is_round})
            effects = _resync_availability(with_rounds)
            # "Round full" blocks go when rounds come off, and are recounted when they come back.
            for pid in with_rounds:
                effects.extend(refresh_round_limits(pid))
    elif feature == "overrides":
        set_feature(feature, on, keep_existing_overrides=(choice != "stop"))
        if on or choice == "stop":
            # Hours on override dates change either way: back to regular, or back to the override.
            rules = get_all_rules()
            with_overrides = sorted({r.provider_id for r in rules if r.date_overrides})
            effects = _resync_availability(with_overrides)
            # Recurring blocks (lunch and similar) skip override dates, so they are redrawn too.
            effects.extend(build_recurring_blocks_resync_effects(
                [rb for rb in get_all_recurring_blocks() if rb.provider_id in with_overrides]
            ))
            # A round's hours on its override dates moved, so its "Round full" blocks are recounted.
            effects.extend(refresh_round_limits_for(with_overrides, [r for r in rules if r.date_overrides]))
    else:
        # For holds, keep_existing_overrides means "keep existing holds" (settings.holds_drawn).
        set_feature(feature, on, keep_existing_overrides=(choice != "remove"))
        if not on and choice == "remove":
            effects = _delete_future(feature, now)
        elif on and feature == "lead_time":
            # Only schedulable providers, as the background job does: it never clears
            # blocks drawn for anyone else.
            schedulable = get_schedulable_provider_ids()
            for pid in _providers_with_schedules():
                if pid in schedulable:
                    effects.extend(build_provider_lead_time_effects(pid, get_rules_for_provider(pid)))
        elif on and feature == "holds":
            # Draw each schedulable provider's holds now rather than waiting for the background job.
            schedulable = get_schedulable_provider_ids()
            holds_by_provider: dict[str, list] = {}
            for rb in get_all_recurring_blocks():
                if rb.is_active and rb.hold_type != "none" and rb.provider_id in schedulable:
                    holds_by_provider.setdefault(rb.provider_id, []).append(rb)
            for pid, blocks in holds_by_provider.items():
                effects.extend(build_provider_hold_refresh_effects(pid, blocks))

    log.info("features: %s turned %s (choice=%s), %d effects", feature, "on" if on else "off", choice or "-", len(effects))
    return effects

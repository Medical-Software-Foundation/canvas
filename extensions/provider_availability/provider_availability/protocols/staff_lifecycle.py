"""Protocol handlers for staff lifecycle events and plugin install."""

from __future__ import annotations

from canvas_sdk.effects import Effect
from canvas_sdk.events import EventType
from canvas_sdk.protocols import BaseProtocol
from canvas_sdk.v1.data.staff import Staff
from logger import log

from provider_availability.engine.admin_calendar import missing_clinic_calendar_effects
from provider_availability.engine.job_errors import log_job_failure
from provider_availability.engine.round_limits import refresh_provider as refresh_round_limits
from provider_availability.engine.roles import (
    get_schedulable_provider_ids,
    get_schedulable_staff,
)
from provider_availability.engine.event_sync import (
    EVENT_LAYOUT_VERSION,
    build_block_event_effects,
    build_delete_block_effects,
    build_delete_effects,
    build_provider_lead_time_effects,
    build_recurring_blocks_resync_effects,
    sync_provider_availability,
)
from provider_availability.engine.storage import (
    copy_settings_to_table,
    delete_rules_for_provider,
    get_all_blocks,
    get_all_recurring_blocks,
    get_all_rules,
    get_rules_for_provider,
    get_synced_version,
    is_first_install,
    mark_installed,
    set_synced_version,
)


def _event_layout_marker() -> str:
    """What install compares to decide on a full rebuild: the event layout, not the plugin version."""
    return f"events-{EVENT_LAYOUT_VERSION}"


class OnStaffActivated(BaseProtocol):
    """Create a Clinic calendar when a provider is activated."""

    RESPONDS_TO = EventType.Name(EventType.STAFF_ACTIVATED)

    def compute(self) -> list[Effect]:
        staff_id = self.event.target.id
        staff_key = str(staff_id)

        try:
            staff = Staff.objects.get(id=staff_id)
        except Staff.DoesNotExist:
            log.warning("OnStaffActivated: staff not found for id %s", staff_id)
            return []

        # Only create calendars for staff in a schedulable role (configurable
        # per practice by role internal code; until configured, the Provider role type).
        if str(staff.id) not in get_schedulable_provider_ids():
            log.info(
                "OnStaffActivated: %s %s not in a schedulable role, skipping",
                staff.first_name,
                staff.last_name,
            )
            return []

        effects = missing_clinic_calendar_effects([staff])
        log.info(
            "OnStaffActivated: %s Clinic calendar for %s %s",
            "created" if effects else "already has a",
            staff.first_name,
            staff.last_name,
        )
        return effects


class OnStaffDeactivated(BaseProtocol):
    """Clean up availability rules and calendar events when a staff member is deactivated."""

    RESPONDS_TO = EventType.Name(EventType.STAFF_DEACTIVATED)

    def compute(self) -> list[Effect]:
        staff_id = self.event.target.id
        provider_id = str(staff_id)

        try:
            staff = Staff.objects.get(id=staff_id)
            staff_name = f"{staff.first_name} {staff.last_name}".strip()
        except Staff.DoesNotExist:
            staff_name = provider_id

        rules = get_rules_for_provider(provider_id)
        if not rules:
            log.info(
                "OnStaffDeactivated: no rules for provider %s (%s), skipping",
                provider_id,
                staff_name,
            )
            return []

        effects = build_delete_effects(provider_id)

        count = delete_rules_for_provider(provider_id)
        if any(r.is_round for r in rules):
            # The rounds are gone, so this removes their "Round full" blocks.
            effects.extend(refresh_round_limits(provider_id))
        log.info(
            "OnStaffDeactivated: deleted %d rules and %d event effects for %s (%s)",
            count,
            len(effects),
            provider_id,
            staff_name,
        )
        return effects


class OnPluginInstalled(BaseProtocol):
    """Create Clinic calendars for all active providers and sync rules on install/update.

    Canvas fires PLUGIN_CREATED only on a plugin's first upload, and
    PLUGIN_UPDATED when it is enabled or its code changes, so this listens for
    both. Every run checks for missing Clinic calendars (required for the
    Canvas schedule view to work), one query. Redrawing every provider's
    events runs only on first install or when EVENT_LAYOUT_VERSION changes.
    """

    RESPONDS_TO = [
        EventType.Name(EventType.PLUGIN_CREATED),
        EventType.Name(EventType.PLUGIN_UPDATED),
    ]

    def compute(self) -> list[Effect]:
        effects: list[Effect] = []

        # Step 1: Create Clinic calendars for all active providers
        active_staff = get_schedulable_staff()
        log.info("OnPluginInstalled: checking %d schedulable staff for Clinic calendars", len(active_staff))
        # One query for everyone, not two per staff member.
        cal_created = 0
        try:
            calendar_effects = missing_clinic_calendar_effects(active_staff)
            effects.extend(calendar_effects)
            cal_created = len(calendar_effects)
        except Exception:
            log_job_failure("install_clinic_calendars")
        cal_skipped = len(active_staff) - cal_created

        log.info(
            "OnPluginInstalled: calendars created=%d, skipped=%d",
            cal_created,
            cal_skipped,
        )

        # Settings saved before 0.28.0 are only in the cache; keep them in the
        # table too, so they outlive the cache. A failure is logged with its
        # traceback and install carries on; the next install tries again.
        try:
            copied = copy_settings_to_table()
            if copied:
                log.info("OnPluginInstalled: copied %d settings to the table", copied)
        except Exception:
            log_job_failure("install_copy_settings")

        # Step 2: Decide whether a full event resync is warranted.
        # A full resync rebuilds every plugin event across all calendars,
        # which is expensive at scale. It's only needed when the plugin is
        # first installed or when the way events are drawn changed
        # (EVENT_LAYOUT_VERSION). Any other release, or a redeploy, leaves
        # the existing events correct, so we skip the batch.
        first_install = is_first_install()
        current_version = _event_layout_marker()
        synced_version = get_synced_version()
        should_full_sync = first_install or synced_version != current_version

        if not should_full_sync:
            log.info(
                "OnPluginInstalled: event layout unchanged (%s), skipping full "
                "resync (existing events already match it)",
                current_version,
            )
            return effects

        # Step 3: Read stored data for the full sync.
        rules = get_all_rules()
        blocks = get_all_blocks()
        recurring_blocks = get_all_recurring_blocks()

        if not (rules or blocks or recurring_blocks):
            log.warning(
                "OnPluginInstalled: cache empty, preserving existing events"
            )
            if first_install:
                mark_installed()
            set_synced_version(current_version)
            return effects

        rules_synced = 0
        lead_time_count = 0
        blocks_synced = 0
        recurring_synced = 0

        if first_install:
            mark_installed()
        log.info(
            "OnPluginInstalled: %s — reconciling plugin events (non-destructive)",
            "first install" if first_install else f"event layout change to {current_version}",
        )

        # Step 4: Per-entity reconciliation. We deliberately do NOT sweep every
        # event off the Clinic/Admin calendars — that would delete events this
        # plugin didn't create (manual entries, other plugins, external sync).
        # Each builder below deletes only its OWN prior events (scoped by the
        # plugin's titles / the entity's time range) before recreating, so a
        # redeploy repairs drift without collateral deletion or duplicates.
        # Only currently-schedulable providers get availability rebuilt;
        # sync_provider_availability clears it for everyone else.
        schedulable_ids = {str(s.id) for s in active_staff}
        provider_ids_synced: set[str] = set()
        for rule in rules:
            try:
                # sync_provider_availability deletes this provider's "Available"
                # events (preserving past) then rebuilds — safe to call directly.
                if rule.provider_id not in provider_ids_synced:
                    effects.extend(
                        sync_provider_availability(rule.provider_id, schedulable_ids=schedulable_ids)
                    )
                    provider_ids_synced.add(rule.provider_id)
                    # Lead time is per provider: build it once from all the provider's rules.
                    if rule.provider_id in schedulable_ids:
                        provider_rules = [r for r in rules if r.provider_id == rule.provider_id]
                        effects.extend(build_provider_lead_time_effects(rule.provider_id, provider_rules))
                rules_synced += 1
                if (
                    rule.is_active
                    and rule.booking_interval.min_lead_hours > 0
                    and rule.provider_id in schedulable_ids
                ):
                    lead_time_count += 1
            except Exception:
                log_job_failure("install_rule", rule.provider_id)

        for block in blocks:
            try:
                # build_block_event_effects only creates; delete this block's
                # own prior events first so a redeploy doesn't duplicate them.
                effects.extend(build_delete_block_effects(block.provider_id, block, keep_others=False))
                effects.extend(build_block_event_effects(block))
                blocks_synced += 1
            except Exception:
                log_job_failure("install_block", block.provider_id)

        # One pass per provider: blocks sharing a reason, and all holds, share events.
        rb_by_provider: dict[str, list] = {}
        for rb in recurring_blocks:
            rb_by_provider.setdefault(rb.provider_id, []).append(rb)
        for rb_provider_id, provider_rbs in rb_by_provider.items():
            try:
                effects.extend(build_recurring_blocks_resync_effects(provider_rbs))
                recurring_synced += len(provider_rbs)
            except Exception:
                log_job_failure("install_recurring_blocks", rb_provider_id)

        set_synced_version(current_version)

        log.info(
            "OnPluginInstalled: first_install=%s, version=%s, synced %d rules, %d lead-time, %d blocks, %d recurring blocks, %d total effects",
            first_install,
            current_version,
            rules_synced,
            lead_time_count,
            blocks_synced,
            recurring_synced,
            len(effects),
        )
        return effects

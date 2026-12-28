"""Custom-data storage for provider availability rules, blocks and settings.

The rows live in the ``canvas__provider_availability`` namespace (see
``provider_availability.models``). Each rule and block row stores the full
serialized dataclass in ``data``. Settings are one row each in
``SettingRecord``, and saved admin views one row per staff member in
``SavedViewRecord``. Backend errors propagate, so a missing namespace shows up
as a failed request instead of an empty schedule.
"""

from __future__ import annotations

from typing import Any

from provider_availability.engine.models import AdminBlock, ProviderAvailabilityRule, RecurringBlock
from provider_availability.models import (
    BlockMetadataRecord,
    RecurringBlockMetadataRecord,
    RuleRecord,
    SavedViewRecord,
    SettingRecord,
)

PRACTICE_TZ_SETTING = "practice_timezone"
PROVIDER_TZ_SETTING_PREFIX = "provider_timezone:"
SCHEDULABLE_ROLES_SETTING = "schedulable_roles"
SCHEDULABLE_SEEN_SETTING = "schedulable_ids_seen"
EXPIRED_SNOOZE_SETTING = "expired_snoozed"
INSTALLED_SETTING = "installed"
SYNCED_VERSION_SETTING = "synced_version"
LAST_SYNC_SETTING = "last_sync_date"
MIGRATION_COMPLETE_SETTING = "migration_complete"


# ── Settings ───────────────────────────────────────────────────────────


def _get_setting(key: str) -> Any:
    """Return a setting's value, or None when it was never saved."""
    row = SettingRecord.objects.filter(key=key).first()
    return None if row is None else row.value


def _set_setting(key: str, value: Any) -> None:
    """Create or replace one setting row."""
    SettingRecord.objects.update_or_create(key=key, defaults={"value": value})


def _delete_setting(key: str) -> None:
    SettingRecord.objects.filter(key=key).delete()


# ── Rule CRUD ──────────────────────────────────────────────────────────


def save_rule(rule: ProviderAvailabilityRule) -> None:
    """Create or replace a rule's row."""
    RuleRecord.objects.update_or_create(
        rule_id=rule.id,
        defaults={
            "provider_id": rule.provider_id,
            "group_id": rule.group_id or "",
            "data": rule.to_dict(),
        },
    )


def get_rule_by_id(provider_id: str, rule_id: str) -> ProviderAvailabilityRule | None:
    """Get a specific rule by provider ID and rule UUID."""
    row = RuleRecord.objects.filter(provider_id=provider_id, rule_id=rule_id).first()
    return None if row is None else ProviderAvailabilityRule.from_dict(row.data)


def get_rules_for_provider(provider_id: str) -> list[ProviderAvailabilityRule]:
    """Get all rules for a specific provider."""
    return [ProviderAvailabilityRule.from_dict(r.data) for r in RuleRecord.objects.filter(provider_id=provider_id)]


def get_all_rules() -> list[ProviderAvailabilityRule]:
    """Get every stored rule."""
    return [ProviderAvailabilityRule.from_dict(r.data) for r in RuleRecord.objects.all()]


def delete_rule_by_id(provider_id: str, rule_id: str) -> bool:
    """Delete a specific rule by provider ID and rule UUID."""
    RuleRecord.objects.filter(provider_id=provider_id, rule_id=rule_id).delete()
    return True


def delete_rules_for_provider(provider_id: str) -> int:
    """Delete all rules for a provider. Returns count of deleted rules."""
    deleted, _ = RuleRecord.objects.filter(provider_id=provider_id).delete()
    return int(deleted)


# ── Admin Block CRUD ───────────────────────────────────────────────────


def save_block(block: AdminBlock) -> None:
    """Create or replace an admin block's row."""
    BlockMetadataRecord.objects.update_or_create(
        block_id=block.id,
        defaults={
            "provider_id": block.provider_id,
            "group_id": block.group_id or "",
            "data": block.to_dict(),
        },
    )


def get_blocks_for_provider(provider_id: str) -> list[AdminBlock]:
    """Get all admin blocks for a specific provider."""
    return [AdminBlock.from_dict(r.data) for r in BlockMetadataRecord.objects.filter(provider_id=provider_id)]


def get_block_by_id(provider_id: str, block_id: str) -> AdminBlock | None:
    """Get a specific block by provider ID and block UUID."""
    row = BlockMetadataRecord.objects.filter(provider_id=provider_id, block_id=block_id).first()
    return None if row is None else AdminBlock.from_dict(row.data)


def get_all_blocks() -> list[AdminBlock]:
    """Get every stored admin block."""
    return [AdminBlock.from_dict(r.data) for r in BlockMetadataRecord.objects.all()]


def delete_block(provider_id: str, block_id: str) -> bool:
    """Delete a specific admin block."""
    BlockMetadataRecord.objects.filter(provider_id=provider_id, block_id=block_id).delete()
    return True


# ── Recurring Block CRUD ───────────────────────────────────────────────


def save_recurring_block(block: RecurringBlock) -> None:
    """Create or replace a recurring block's row."""
    RecurringBlockMetadataRecord.objects.update_or_create(
        block_id=block.id,
        defaults={
            "provider_id": block.provider_id,
            "group_id": block.group_id or "",
            "hold_type": block.hold_type,
            "data": block.to_dict(),
        },
    )


def get_recurring_blocks_for_provider(provider_id: str) -> list[RecurringBlock]:
    """Get all recurring blocks for a specific provider."""
    return [
        RecurringBlock.from_dict(r.data) for r in RecurringBlockMetadataRecord.objects.filter(provider_id=provider_id)
    ]


def get_all_recurring_blocks() -> list[RecurringBlock]:
    """Get every stored recurring block."""
    return [RecurringBlock.from_dict(r.data) for r in RecurringBlockMetadataRecord.objects.all()]


def get_recurring_block_by_id(provider_id: str, block_id: str) -> RecurringBlock | None:
    """Get a specific recurring block by provider ID and block UUID."""
    row = RecurringBlockMetadataRecord.objects.filter(provider_id=provider_id, block_id=block_id).first()
    return None if row is None else RecurringBlock.from_dict(row.data)


def delete_recurring_block(provider_id: str, block_id: str) -> bool:
    """Delete a specific recurring block."""
    RecurringBlockMetadataRecord.objects.filter(provider_id=provider_id, block_id=block_id).delete()
    return True


# ── Group lookups ──────────────────────────────────────────────────────


def get_rules_by_group(group_id: str) -> list[ProviderAvailabilityRule]:
    """Get all rules sharing a group_id."""
    if not group_id:
        return []
    return [ProviderAvailabilityRule.from_dict(r.data) for r in RuleRecord.objects.filter(group_id=group_id)]


def get_blocks_by_group(group_id: str) -> list[AdminBlock]:
    """Get all admin blocks sharing a group_id."""
    if not group_id:
        return []
    return [AdminBlock.from_dict(r.data) for r in BlockMetadataRecord.objects.filter(group_id=group_id)]


def get_recurring_blocks_by_group(group_id: str) -> list[RecurringBlock]:
    """Get all recurring blocks sharing a group_id."""
    if not group_id:
        return []
    return [RecurringBlock.from_dict(r.data) for r in RecurringBlockMetadataRecord.objects.filter(group_id=group_id)]


# ── Daily sync date ────────────────────────────────────────────────────


def get_last_sync_date() -> str:
    """Get the last daily sync date string (ISO format), or empty if never synced."""
    val = _get_setting(LAST_SYNC_SETTING)
    return str(val) if val else ""


def set_last_sync_date(date_str: str) -> None:
    """Store today's date as the last sync date."""
    _set_setting(LAST_SYNC_SETTING, date_str)


# ── Expired-item snoozes ───────────────────────────────────────────────


def get_expired_snoozes() -> dict[str, str]:
    """Provider id → ISO date until which the expired-items question stays hidden."""
    val = _get_setting(EXPIRED_SNOOZE_SETTING)
    return dict(val) if isinstance(val, dict) else {}


def set_expired_snoozes(snoozes: dict[str, str]) -> None:
    """Store the snooze map."""
    _set_setting(EXPIRED_SNOOZE_SETTING, snoozes)


# ── Practice timezone ─────────────────────────────────────────────────


def get_practice_timezone() -> str:
    """Get the practice timezone name, defaulting to UTC."""
    val = _get_setting(PRACTICE_TZ_SETTING)
    return str(val) if val else "UTC"


def set_practice_timezone(tz_name: str) -> None:
    """Store the practice timezone name."""
    _set_setting(PRACTICE_TZ_SETTING, tz_name)


# ── Schedulable roles ─────────────────────────────────────────────────


def get_schedulable_roles() -> list[str] | None:
    """Get the StaffRole internal codes a practice chose as schedulable.

    Returns None when roles were never configured. Callers treat that as
    "every staff member with a Provider role type", so nobody's bookability
    changes until a practice saves its own list.
    """
    val = _get_setting(SCHEDULABLE_ROLES_SETTING)
    return None if val is None else list(val)


def set_schedulable_roles(codes: list[str]) -> None:
    """Store the schedulable role internal codes."""
    _set_setting(SCHEDULABLE_ROLES_SETTING, list(codes))


def get_seen_schedulable_ids() -> list[str] | None:
    """The schedulable staff ids availability was last reconciled against."""
    val = _get_setting(SCHEDULABLE_SEEN_SETTING)
    return None if val is None else list(val)


def set_seen_schedulable_ids(ids: list[str]) -> None:
    """Record the schedulable staff ids availability now reflects."""
    _set_setting(SCHEDULABLE_SEEN_SETTING, sorted(ids))


# ── Per-provider timezone ────────────────────────────────────────────


def get_provider_timezone(provider_id: str) -> str | None:
    """Get a provider's timezone, or None if not explicitly set."""
    val = _get_setting(f"{PROVIDER_TZ_SETTING_PREFIX}{provider_id}")
    return str(val) if val else None


def set_provider_timezone(provider_id: str, tz_name: str) -> None:
    """Store a provider's timezone."""
    _set_setting(f"{PROVIDER_TZ_SETTING_PREFIX}{provider_id}", tz_name)


def clear_provider_timezone(provider_id: str) -> None:
    """Remove a provider's explicit timezone (reverts to practice TZ)."""
    _delete_setting(f"{PROVIDER_TZ_SETTING_PREFIX}{provider_id}")


def get_all_provider_timezones() -> dict[str, str]:
    """Return a dict of {provider_id: timezone} for all providers with explicit TZ."""
    prefix_len = len(PROVIDER_TZ_SETTING_PREFIX)
    return {
        row.key[prefix_len:]: str(row.value)
        for row in SettingRecord.objects.filter(key__startswith=PROVIDER_TZ_SETTING_PREFIX)
        if row.value
    }


# ── Per-staff saved view ──────────────────────────────────────────────
#
# The set of providers a staff member chose to see by default in the admin UI.
# An empty or absent list means "show everyone".


def get_my_view(staff_id: str) -> list[str]:
    """Get the provider ids this staff member saved as their default view."""
    if not staff_id:
        return []
    row = SavedViewRecord.objects.filter(staff_id=staff_id).first()
    return list(row.provider_ids) if row and row.provider_ids else []


def set_my_view(staff_id: str, provider_ids: list[str]) -> None:
    """Save this staff member's default view."""
    if not staff_id:
        return
    SavedViewRecord.objects.update_or_create(staff_id=staff_id, defaults={"provider_ids": list(provider_ids)})


def clear_my_view(staff_id: str) -> None:
    """Remove this staff member's saved view, reverting them to seeing everyone."""
    if not staff_id:
        return
    SavedViewRecord.objects.filter(staff_id=staff_id).delete()


# ── Install markers ───────────────────────────────────────────────────


def is_first_install() -> bool:
    """Return True if the plugin has never been installed before."""
    return _get_setting(INSTALLED_SETTING) is None


def mark_installed() -> None:
    """Record that the plugin has been installed."""
    _set_setting(INSTALLED_SETTING, True)


def get_synced_version() -> str:
    """Return the event layout marker whose events were last fully synced, or ''."""
    val = _get_setting(SYNCED_VERSION_SETTING)
    return str(val) if val else ""


def set_synced_version(version: str) -> None:
    """Record the event layout marker that a full event sync was last run for."""
    _set_setting(SYNCED_VERSION_SETTING, version)


# ── Cache migration flag ──────────────────────────────────────────────


def is_migration_complete() -> bool:
    """Return True once the plugin cache has been copied into custom data."""
    return bool(_get_setting(MIGRATION_COMPLETE_SETTING))


def mark_migration_complete() -> None:
    """Record that the plugin cache has been copied into custom data."""
    _set_setting(MIGRATION_COMPLETE_SETTING, True)

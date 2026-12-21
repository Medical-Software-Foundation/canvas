"""Read-only access to the plugin cache, used only by the one-time migration.

Plugin versions up to 0.23 kept rules, blocks and settings in the plugin cache
under ``pa:*`` keys. ``migration`` reads them through this module once, copies
them into custom data, and the cache entries then lapse on their own. Nothing
here writes to the cache or renews a TTL.
"""

from __future__ import annotations

from typing import Any

from canvas_sdk.caching.plugins import get_cache

from provider_availability.engine.models import AdminBlock, ProviderAvailabilityRule, RecurringBlock

RULE_INDEX_KEY = "pa:rules:index"
BLOCK_INDEX_KEY = "pa:blocks:index"
RECURRING_BLOCK_INDEX_KEY = "pa:recurring_blocks:index"
PRACTICE_TZ_KEY = "pa:practice_timezone"
PROVIDER_TZ_PREFIX = "pa:provider_tz:"
PROVIDER_TZ_INDEX_KEY = "pa:provider_tz:index"
SCHEDULABLE_ROLES_KEY = "pa:schedulable_roles"
SCHEDULABLE_SEEN_KEY = "pa:schedulable_ids_seen"
EXPIRED_SNOOZE_KEY = "pa:expired_snoozed"
MY_VIEW_PREFIX = "pa:my_view:"
MY_VIEW_INDEX_KEY = "pa:my_view:index"
INSTALL_SENTINEL_KEY = "pa:installed"
SYNCED_VERSION_KEY = "pa:synced_version"
LAST_SYNC_KEY = "pa:last_sync_date"


def _get_cache() -> Any:
    return get_cache()


def _values_for_index(index_key: str) -> list[dict]:
    """Return the cached dicts an index key lists, skipping entries that expired."""
    cache = _get_cache()
    keys = cache.get(index_key)
    if not keys:
        return []
    data_map = cache.get_many(list(keys))
    return [data for data in data_map.values() if data is not None]


def all_rules() -> list[ProviderAvailabilityRule]:
    """Every rule still present in the cache."""
    return [ProviderAvailabilityRule.from_dict(d) for d in _values_for_index(RULE_INDEX_KEY)]


def all_blocks() -> list[AdminBlock]:
    """Every admin block still present in the cache."""
    return [AdminBlock.from_dict(d) for d in _values_for_index(BLOCK_INDEX_KEY)]


def all_recurring_blocks() -> list[RecurringBlock]:
    """Every recurring block still present in the cache."""
    return [RecurringBlock.from_dict(d) for d in _values_for_index(RECURRING_BLOCK_INDEX_KEY)]


def provider_timezones() -> dict[str, str]:
    """Provider id → timezone for every provider with a cached timezone."""
    cache = _get_cache()
    result: dict[str, str] = {}
    for pid in cache.get(PROVIDER_TZ_INDEX_KEY) or []:
        val = cache.get(f"{PROVIDER_TZ_PREFIX}{pid}")
        if val:
            result[str(pid)] = str(val)
    return result


def saved_views() -> dict[str, list[str]]:
    """Staff id → saved provider ids for every cached admin view."""
    cache = _get_cache()
    result: dict[str, list[str]] = {}
    for sid in cache.get(MY_VIEW_INDEX_KEY) or []:
        val = cache.get(f"{MY_VIEW_PREFIX}{sid}")
        if val:
            result[str(sid)] = list(val)
    return result


def settings_snapshot() -> dict[str, Any]:
    """Cached plugin-wide settings, keyed by their custom-data setting names.

    A setting absent from the cache is absent from the result, so the
    migration never writes a value nobody saved.
    """
    cache = _get_cache()
    snapshot: dict[str, Any] = {}

    practice_tz = cache.get(PRACTICE_TZ_KEY)
    if practice_tz:
        snapshot["practice_timezone"] = str(practice_tz)

    roles = cache.get(SCHEDULABLE_ROLES_KEY)
    if roles is not None:
        snapshot["schedulable_roles"] = list(roles)

    seen = cache.get(SCHEDULABLE_SEEN_KEY)
    if seen is not None:
        snapshot["schedulable_ids_seen"] = sorted(seen)

    snoozes = cache.get(EXPIRED_SNOOZE_KEY)
    if isinstance(snoozes, dict) and snoozes:
        snapshot["expired_snoozed"] = dict(snoozes)

    if cache.get(INSTALL_SENTINEL_KEY) is not None:
        snapshot["installed"] = True

    synced_version = cache.get(SYNCED_VERSION_KEY)
    if synced_version:
        snapshot["synced_version"] = str(synced_version)

    last_sync = cache.get(LAST_SYNC_KEY)
    if last_sync:
        snapshot["last_sync_date"] = str(last_sync)

    return snapshot

"""Read-only access to the plugin cache, used only by the one-time migration.

Plugin versions up to 0.23 kept rules, blocks and settings in the plugin cache
under ``pa:*`` keys. ``migration`` reads them through this module once and
copies them into custom data. Until that copy completes, the cron task calls
``renew_ttls`` so the entries outlive a copy that keeps failing; afterwards
nothing renews them and they lapse on their own.
"""

from __future__ import annotations

from typing import Any, Callable

from canvas_sdk.caching.plugins import get_cache
from logger import log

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

# The TTL plugin versions up to 0.23 wrote every entry with.
CACHE_TTL_SECONDS = 14 * 24 * 60 * 60 - 3600

_INDEX_KEYS = (RULE_INDEX_KEY, BLOCK_INDEX_KEY, RECURRING_BLOCK_INDEX_KEY)
_SCALAR_KEYS = (
    PRACTICE_TZ_KEY,
    SCHEDULABLE_ROLES_KEY,
    SCHEDULABLE_SEEN_KEY,
    EXPIRED_SNOOZE_KEY,
    INSTALL_SENTINEL_KEY,
    SYNCED_VERSION_KEY,
    LAST_SYNC_KEY,
)


def _get_cache() -> Any:
    return get_cache()


def _parse_index(index_key: str, parse: Callable[[dict], Any]) -> list[Any]:
    """Parse the cached dicts an index key lists, skipping expired and unreadable entries.

    Each entry parses on its own, so one malformed entry is logged by its cache
    key and skipped rather than stopping the copy of everything else.
    """
    cache = _get_cache()
    keys = cache.get(index_key)
    if not keys:
        return []
    parsed: list[Any] = []
    for key, data in cache.get_many(list(keys)).items():
        if data is None:
            continue
        try:
            parsed.append(parse(data))
        except (KeyError, TypeError, ValueError, AttributeError):
            log.warning("provider_availability: skipping unreadable cache entry %s", key)
    return parsed


def all_rules() -> list[ProviderAvailabilityRule]:
    """Every readable rule still present in the cache."""
    return _parse_index(RULE_INDEX_KEY, ProviderAvailabilityRule.from_dict)


def all_blocks() -> list[AdminBlock]:
    """Every readable admin block still present in the cache."""
    return _parse_index(BLOCK_INDEX_KEY, AdminBlock.from_dict)


def all_recurring_blocks() -> list[RecurringBlock]:
    """Every readable recurring block still present in the cache."""
    return _parse_index(RECURRING_BLOCK_INDEX_KEY, RecurringBlock.from_dict)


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


def renew_ttls() -> int:
    """Rewrite every ``pa:*`` entry still in the cache with a fresh TTL.

    Returns the number of entries renewed.
    """
    cache = _get_cache()
    keys: list[str] = list(_SCALAR_KEYS)
    for index_key in _INDEX_KEYS:
        keys.append(index_key)
        keys.extend(cache.get(index_key) or [])
    keys.append(PROVIDER_TZ_INDEX_KEY)
    keys.extend(f"{PROVIDER_TZ_PREFIX}{pid}" for pid in cache.get(PROVIDER_TZ_INDEX_KEY) or [])
    keys.append(MY_VIEW_INDEX_KEY)
    keys.extend(f"{MY_VIEW_PREFIX}{sid}" for sid in cache.get(MY_VIEW_INDEX_KEY) or [])

    renewed = 0
    for key in keys:
        value = cache.get(key)
        if value is not None:
            cache.set(key, value, timeout_seconds=CACHE_TTL_SECONDS)
            renewed = renewed + 1
    return renewed

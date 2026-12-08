"""Storage for provider availability: rules and blocks in the plugin cache, settings in a table.

The plugin cache deletes any key not renewed within 14 days, so practice settings
(admins, access, feature switches, rule defaults, practice timezone, schedulable
roles) are also kept in the ``SavedSetting`` table. The cache stays in front of the
table so reading a setting costs no query; a cache miss reads the table and puts
the value back.
"""

from __future__ import annotations

from typing import Any, Callable

from canvas_sdk.caching.plugins import get_cache
from django.db.transaction import atomic

from provider_availability.engine.models import AdminBlock, ProviderAvailabilityRule, RecurringBlock
from provider_availability.models import SavedSetting

INDEX_KEY = "pa:rules:index"
BLOCK_INDEX_KEY = "pa:blocks:index"
RECURRING_BLOCK_INDEX_KEY = "pa:recurring_blocks:index"
EVENT_IDS_PREFIX = "pa:event_ids:"
SCHEDULABLE_ROLES_KEY = "pa:schedulable_roles"
SCHEDULABLE_SEEN_KEY = "pa:schedulable_ids_seen"
EXPIRED_SNOOZE_KEY = "pa:expired_snoozed"
PRACTICE_TZ_KEY = "pa:practice_timezone"
PROVIDER_TZ_PREFIX = "pa:provider_tz:"
PROVIDER_TZ_INDEX_KEY = "pa:provider_tz:index"
MY_VIEW_PREFIX = "pa:my_view:"
MY_VIEW_INDEX_KEY = "pa:my_view:index"
INSTALL_SENTINEL_KEY = "pa:installed"
SYNCED_VERSION_KEY = "pa:synced_version"
LAST_TTL_REFRESH_KEY = "pa:last_ttl_refresh"
# Practice settings (engine/settings.py): feature switches, new rule defaults, access control
FEATURES_KEY = "pa:features"
RULE_DEFAULTS_KEY = "pa:rule_defaults"
ACCESS_KEY = "pa:access"
ROUND_VISIT_PREFIX = "pa:round_visit:"
# Before 0.27.0 every provider's facilities were one dict under this key; it is read
# once and moved to one key per provider (engine.facilities).
PROVIDER_FACILITIES_KEY = "pa:provider_facilities"
PROVIDER_FACILITIES_PREFIX = "pa:provider_facilities:"
PROVIDER_FACILITIES_INDEX_KEY = "pa:provider_facilities_index"
CACHE_TTL_SECONDS = 14 * 24 * 60 * 60 - 3600  # 14 days minus 1 hour buffer
TTL_REFRESH_INTERVAL_SECONDS = 6 * 60 * 60  # 6 hours between full TTL refreshes


def _get_cache() -> Any:
    return get_cache()


# ── Saved settings (kept in the SavedSetting table as well as the cache) ──

SAVED_SETTING_KEYS = (FEATURES_KEY, RULE_DEFAULTS_KEY, ACCESS_KEY, PRACTICE_TZ_KEY, SCHEDULABLE_ROLES_KEY)


def _saved_settings() -> Any:
    return SavedSetting.objects


# Cached in place of a setting nobody has saved, so the table is asked once, not on
# every read. A real setting is never this dict. It lasts 5 minutes and is never
# renewed: if it lands just after a first save (a read that missed the table racing
# the save), the saved value comes back from the table within 5 minutes.
_NEVER_SAVED = {"pa_never_saved": True}
NEVER_SAVED_TTL_SECONDS = 5 * 60


def load_setting(cache: Any, key: str, unsaved: Any = None) -> Any:
    """A saved setting: from the cache, else from the table (and put back in the cache).

    ``unsaved`` is what a never-saved setting reads as. Either way the answer is
    cached, so a setting nobody has saved costs one query, not one per read.
    """
    value = cache.get(key)
    if value == _NEVER_SAVED:
        return unsaved
    if value is not None:
        return value
    row = _saved_settings().filter(key=key).first()
    if row is None:
        cache.set(key, _NEVER_SAVED, timeout_seconds=NEVER_SAVED_TTL_SECONDS)
        return unsaved
    cache.set(key, row.value, timeout_seconds=CACHE_TTL_SECONDS)
    return row.value


def save_setting(cache: Any, key: str, value: Any) -> None:
    """Save a setting to the table and the cache."""
    _saved_settings().update_or_create(key=key, defaults={"value": value})
    cache.set(key, value, timeout_seconds=CACHE_TTL_SECONDS)


def _atomic() -> Any:
    return atomic()


def update_setting(cache: Any, key: str, change: Callable[[Any], Any], unsaved: Any) -> Any:
    """Change one setting with its table row locked, and return the new value.

    ``change`` gets the saved value (or ``unsaved``) and returns the new one; raising
    leaves the setting as it was. The row lock makes a second save wait for the
    first and then build on its result, so two admins saving at once can't drop each
    other's change. A missing row is created and locked in the same step. The cache is
    written while the lock is held, so cache writes land in the same order as the saves.
    """
    with _atomic():
        cached = cache.get(key)
        seed = cached if cached is not None and cached != _NEVER_SAVED else unsaved
        row, _ = _saved_settings().select_for_update().get_or_create(key=key, defaults={"value": seed})
        value = change(row.value)
        _saved_settings().update_or_create(key=key, defaults={"value": value})
        cache.set(key, value, timeout_seconds=CACHE_TTL_SECONDS)
    return value


def copy_settings_to_table() -> int:
    """Save to the table any setting the cache holds and the table lacks.

    Runs on install, so settings saved before 0.28.0 (cache only) are kept in the
    table from the first install of this version. Returns how many were copied.
    """
    cache = _get_cache()
    in_table = set(_saved_settings().filter(key__in=SAVED_SETTING_KEYS).values_list("key", flat=True))
    copied = 0
    for key in SAVED_SETTING_KEYS:
        if key in in_table:
            continue
        value = cache.get(key)
        if value is not None and value != _NEVER_SAVED:
            _saved_settings().update_or_create(key=key, defaults={"value": value})
            copied = copied + 1
    return copied


# ── Rule CRUD ──────────────────────────────────────────────────────────


def save_rule(rule: ProviderAvailabilityRule) -> None:
    """Save a rule to cache and update the index."""
    cache = _get_cache()
    cache.set(rule.cache_key, rule.to_dict(), timeout_seconds=CACHE_TTL_SECONDS)
    _add_to_index(rule.cache_key)


def get_rule_by_id(provider_id: str, rule_id: str) -> ProviderAvailabilityRule | None:
    """Get a specific rule by provider ID and rule UUID."""
    cache = _get_cache()
    key = f"pa:rules:{provider_id}:{rule_id}"
    data = cache.get(key)
    if data is None:
        return None
    return ProviderAvailabilityRule.from_dict(data)


def get_rules_for_provider(provider_id: str) -> list[ProviderAvailabilityRule]:
    """Get all rules for a specific provider."""
    all_keys = _get_index()
    prefix = f"pa:rules:{provider_id}:"
    provider_keys = [k for k in all_keys if k.startswith(prefix)]

    if not provider_keys:
        return []

    cache = _get_cache()
    data_map = cache.get_many(provider_keys)
    rules = []
    for data in data_map.values():
        if data is not None:
            rules.append(ProviderAvailabilityRule.from_dict(data))
    return rules


def get_all_rules() -> list[ProviderAvailabilityRule]:
    """Get all rules from cache."""
    all_keys = _get_index()
    if not all_keys:
        return []

    cache = _get_cache()
    data_map = cache.get_many(all_keys)
    rules = []
    for data in data_map.values():
        if data is not None:
            rules.append(ProviderAvailabilityRule.from_dict(data))
    return rules


def delete_rule_by_id(provider_id: str, rule_id: str) -> bool:
    """Delete a specific rule by provider ID and rule UUID."""
    cache = _get_cache()
    key = f"pa:rules:{provider_id}:{rule_id}"
    cache.delete(key)
    _remove_from_index(key)
    return True


def delete_rules_for_provider(provider_id: str) -> int:
    """Delete all rules for a provider. Returns count of deleted rules."""
    all_keys = _get_index()
    prefix = f"pa:rules:{provider_id}:"
    provider_keys = [k for k in all_keys if k.startswith(prefix)]

    cache = _get_cache()
    for key in provider_keys:
        cache.delete(key)
        _remove_from_index(key)

    return len(provider_keys)


# ── Rule index helpers ─────────────────────────────────────────────────


def _get_index() -> list[str]:
    """Get the list of all rule cache keys."""
    cache = _get_cache()
    index = cache.get(INDEX_KEY)
    if index is None:
        return []
    return list(index)


def _add_to_index(key: str) -> None:
    """Add a key to the rule index."""
    cache = _get_cache()
    index = _get_index()
    if key not in index:
        index.append(key)
    cache.set(INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


def _remove_from_index(key: str) -> None:
    """Remove a key from the rule index."""
    cache = _get_cache()
    index = _get_index()
    if key in index:
        index.remove(key)
        cache.set(INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


# ── Event ID mapping (rule → Canvas Event UUIDs) ─────────────────────


def get_event_ids(rule_id: str) -> list[str]:
    """Get stored Canvas Event UUIDs for a rule."""
    cache = _get_cache()
    data = cache.get(f"{EVENT_IDS_PREFIX}{rule_id}")
    return list(data) if data else []


def get_event_ids_many(item_ids: list[str]) -> dict[str, list[str]]:
    """Stored Canvas Event UUIDs for several items, in one read. Items with none are left out."""
    if not item_ids:
        return {}
    stored = _get_cache().get_many([f"{EVENT_IDS_PREFIX}{i}" for i in item_ids]) or {}
    # get_many can return keys with the cache's own prefix in front, so key by what follows ours.
    return {str(k).split(EVENT_IDS_PREFIX, 1)[-1]: list(v) for k, v in stored.items() if v}


def delete_event_ids(rule_id: str) -> None:
    """Remove stored Canvas Event UUIDs for a rule."""
    cache = _get_cache()
    cache.delete(f"{EVENT_IDS_PREFIX}{rule_id}")


# ── Admin Block CRUD ───────────────────────────────────────────────────


def save_block(block: AdminBlock) -> None:
    """Save an admin block to cache and update the block index."""
    cache = _get_cache()
    cache.set(block.cache_key, block.to_dict(), timeout_seconds=CACHE_TTL_SECONDS)
    _add_to_block_index(block.cache_key)


def get_blocks_for_provider(provider_id: str) -> list[AdminBlock]:
    """Get all admin blocks for a specific provider."""
    all_keys = _get_block_index()
    prefix = f"pa:blocks:{provider_id}:"
    provider_keys = [k for k in all_keys if k.startswith(prefix)]

    if not provider_keys:
        return []

    cache = _get_cache()
    data_map = cache.get_many(provider_keys)
    blocks = []
    for data in data_map.values():
        if data is not None:
            blocks.append(AdminBlock.from_dict(data))
    return blocks


def get_block_by_id(provider_id: str, block_id: str) -> AdminBlock | None:
    """Get a specific block by provider ID and block UUID."""
    cache = _get_cache()
    key = f"pa:blocks:{provider_id}:{block_id}"
    data = cache.get(key)
    if data is None:
        return None
    return AdminBlock.from_dict(data)


def get_all_blocks() -> list[AdminBlock]:
    """Get all admin blocks from cache."""
    all_keys = _get_block_index()
    if not all_keys:
        return []

    cache = _get_cache()
    data_map = cache.get_many(all_keys)
    blocks = []
    for data in data_map.values():
        if data is not None:
            blocks.append(AdminBlock.from_dict(data))
    return blocks


def save_blocks(blocks: list[AdminBlock]) -> None:
    """Save several admin blocks, updating the block index once."""
    if not blocks:
        return
    cache = _get_cache()
    for block in blocks:
        cache.set(block.cache_key, block.to_dict(), timeout_seconds=CACHE_TTL_SECONDS)
    index = _get_block_index()
    known = set(index)
    for block in blocks:
        if block.cache_key not in known:
            known.add(block.cache_key)
            index.append(block.cache_key)
    cache.set(BLOCK_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


def delete_blocks(blocks: list[AdminBlock]) -> None:
    """Delete several admin blocks, updating the block index once."""
    if not blocks:
        return
    cache = _get_cache()
    keys = {b.cache_key for b in blocks}
    for key in keys:
        cache.delete(key)
    index = _get_block_index()
    kept = [k for k in index if k not in keys]
    if len(kept) != len(index):
        cache.set(BLOCK_INDEX_KEY, kept, timeout_seconds=CACHE_TTL_SECONDS)


def delete_block(provider_id: str, block_id: str) -> bool:
    """Delete a specific admin block from cache."""
    cache = _get_cache()
    key = f"pa:blocks:{provider_id}:{block_id}"
    cache.delete(key)
    _remove_from_block_index(key)
    return True


# ── Block index helpers ────────────────────────────────────────────────


def _get_block_index() -> list[str]:
    """Get the list of all block cache keys."""
    cache = _get_cache()
    index = cache.get(BLOCK_INDEX_KEY)
    if index is None:
        return []
    return list(index)


def _add_to_block_index(key: str) -> None:
    """Add a key to the block index."""
    cache = _get_cache()
    index = _get_block_index()
    if key not in index:
        index.append(key)
    cache.set(BLOCK_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


def _remove_from_block_index(key: str) -> None:
    """Remove a key from the block index."""
    cache = _get_cache()
    index = _get_block_index()
    if key in index:
        index.remove(key)
        cache.set(BLOCK_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


# ── Recurring Block CRUD ───────────────────────────────────────────────


def save_recurring_block(block: RecurringBlock) -> None:
    """Save a recurring block to cache and update the index."""
    cache = _get_cache()
    cache.set(block.cache_key, block.to_dict(), timeout_seconds=CACHE_TTL_SECONDS)
    _add_to_recurring_block_index(block.cache_key)


def get_recurring_blocks_for_provider(provider_id: str) -> list[RecurringBlock]:
    """Get all recurring blocks for a specific provider."""
    all_keys = _get_recurring_block_index()
    prefix = f"pa:recurring_blocks:{provider_id}:"
    provider_keys = [k for k in all_keys if k.startswith(prefix)]

    if not provider_keys:
        return []

    cache = _get_cache()
    data_map = cache.get_many(provider_keys)
    blocks = []
    for data in data_map.values():
        if data is not None:
            blocks.append(RecurringBlock.from_dict(data))
    return blocks


def get_all_recurring_blocks() -> list[RecurringBlock]:
    """Get all recurring blocks from cache."""
    all_keys = _get_recurring_block_index()
    if not all_keys:
        return []

    cache = _get_cache()
    data_map = cache.get_many(all_keys)
    blocks = []
    for data in data_map.values():
        if data is not None:
            blocks.append(RecurringBlock.from_dict(data))
    return blocks


def get_recurring_block_by_id(provider_id: str, block_id: str) -> RecurringBlock | None:
    """Get a specific recurring block by provider ID and block UUID."""
    cache = _get_cache()
    key = f"pa:recurring_blocks:{provider_id}:{block_id}"
    data = cache.get(key)
    if data is None:
        return None
    return RecurringBlock.from_dict(data)


def delete_recurring_block(provider_id: str, block_id: str) -> bool:
    """Delete a specific recurring block from cache."""
    cache = _get_cache()
    key = f"pa:recurring_blocks:{provider_id}:{block_id}"
    cache.delete(key)
    _remove_from_recurring_block_index(key)
    return True


# ── Recurring block index helpers ─────────────────────────────────────


def _get_recurring_block_index() -> list[str]:
    """Get the list of all recurring block cache keys."""
    cache = _get_cache()
    index = cache.get(RECURRING_BLOCK_INDEX_KEY)
    if index is None:
        return []
    return list(index)


def _add_to_recurring_block_index(key: str) -> None:
    """Add a key to the recurring block index."""
    cache = _get_cache()
    index = _get_recurring_block_index()
    if key not in index:
        index.append(key)
    cache.set(RECURRING_BLOCK_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


def _remove_from_recurring_block_index(key: str) -> None:
    """Remove a key from the recurring block index."""
    cache = _get_cache()
    index = _get_recurring_block_index()
    if key in index:
        index.remove(key)
        cache.set(RECURRING_BLOCK_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


# ── Group lookups ──────────────────────────────────────────────────────


def get_rules_by_group(group_id: str) -> list[ProviderAvailabilityRule]:
    """Get all rules sharing a group_id."""
    return [r for r in get_all_rules() if r.group_id == group_id]


def get_blocks_by_group(group_id: str) -> list[AdminBlock]:
    """Get all admin blocks sharing a group_id."""
    return [b for b in get_all_blocks() if b.group_id == group_id]


def get_recurring_blocks_by_group(group_id: str) -> list[RecurringBlock]:
    """Get all recurring blocks sharing a group_id."""
    return [b for b in get_all_recurring_blocks() if b.group_id == group_id]


# ── Daily sync date ────────────────────────────────────────────────────

LAST_SYNC_KEY = "pa:last_sync_date"


def get_last_sync_date() -> str:
    """Get the last daily sync date string (ISO format), or empty if never synced."""
    cache = _get_cache()
    val = cache.get(LAST_SYNC_KEY)
    return str(val) if val else ""


def set_last_sync_date(date_str: str) -> None:
    """Store today's date as the last sync date."""
    cache = _get_cache()
    cache.set(LAST_SYNC_KEY, date_str, timeout_seconds=CACHE_TTL_SECONDS)


# ── Round visit notes ──────────────────────────────────────────────────


def get_round_visit(appointment_id: str) -> dict[str, Any] | None:
    """Where a visit of a provider with rounds was last counted (engine.round_limits.remember_visit)."""
    val = _get_cache().get(ROUND_VISIT_PREFIX + str(appointment_id))
    return dict(val) if isinstance(val, dict) else None


def set_round_visit(appointment_id: str, note: dict[str, Any]) -> None:
    """Kept for the cache TTL and not refreshed: an expired note only costs a wider recount."""
    _get_cache().set(ROUND_VISIT_PREFIX + str(appointment_id), note, timeout_seconds=CACHE_TTL_SECONDS)


def clear_round_visit(appointment_id: str) -> None:
    _get_cache().delete(ROUND_VISIT_PREFIX + str(appointment_id))


# ── Expired-item snoozes ───────────────────────────────────────────────


def get_expired_snoozes() -> dict[str, str]:
    """Provider id → ISO date until which the expired-items question stays hidden."""
    val = _get_cache().get(EXPIRED_SNOOZE_KEY)
    return dict(val) if isinstance(val, dict) else {}


def set_expired_snoozes(snoozes: dict[str, str]) -> None:
    """Store the snooze map. Kept alive past the cache TTL by refresh_all_ttls."""
    _get_cache().set(EXPIRED_SNOOZE_KEY, snoozes, timeout_seconds=CACHE_TTL_SECONDS)


# ── TTL refresh ────────────────────────────────────────────────────────


def should_refresh_ttls() -> bool:
    """Return True if enough time has elapsed since the last full TTL refresh."""
    cache = _get_cache()
    last = cache.get(LAST_TTL_REFRESH_KEY)
    if last is None:
        return True
    try:
        elapsed = _now_timestamp() - float(last)
        return elapsed >= TTL_REFRESH_INTERVAL_SECONDS
    except (ValueError, TypeError):
        return True


def mark_ttl_refresh_done() -> None:
    """Record that a full TTL refresh just completed."""
    cache = _get_cache()
    cache.set(LAST_TTL_REFRESH_KEY, str(_now_timestamp()), timeout_seconds=CACHE_TTL_SECONDS)


def _now_timestamp() -> float:
    """Current UTC time as a POSIX timestamp."""
    from datetime import UTC, datetime

    return datetime.now(UTC).timestamp()


def refresh_all_ttls() -> int:
    """Refresh TTLs on all cached rules and blocks. Returns count of refreshed rules."""
    cache = _get_cache()

    # Refresh rules (use individual get() calls — get_many returns prefixed keys)
    all_keys = _get_index()
    refreshed = 0
    if all_keys:
        stale_keys = []
        for key in all_keys:
            data = cache.get(key)
            if data is not None:
                cache.set(key, data, timeout_seconds=CACHE_TTL_SECONDS)
                refreshed += 1
            else:
                stale_keys.append(key)

        for key in stale_keys:
            _remove_from_index(key)

        current_index = _get_index()
        if current_index:
            cache.set(INDEX_KEY, current_index, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh event_id mappings for all active rules
    for key in all_keys:
        parts = key.split(":")
        if len(parts) == 4:
            rule_id = parts[3]
            eid_key = f"{EVENT_IDS_PREFIX}{rule_id}"
            eid_data = cache.get(eid_key)
            if eid_data is not None:
                cache.set(eid_key, eid_data, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh blocks
    block_keys = _get_block_index()
    if block_keys:
        stale_block_keys = []
        for key in block_keys:
            data = cache.get(key)
            if data is not None:
                cache.set(key, data, timeout_seconds=CACHE_TTL_SECONDS)
            else:
                stale_block_keys.append(key)

        for key in stale_block_keys:
            _remove_from_block_index(key)

        current_block_index = _get_block_index()
        if current_block_index:
            cache.set(BLOCK_INDEX_KEY, current_block_index, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh recurring blocks
    recurring_keys = _get_recurring_block_index()
    if recurring_keys:
        stale_recurring_keys = []
        for key in recurring_keys:
            data = cache.get(key)
            if data is not None:
                cache.set(key, data, timeout_seconds=CACHE_TTL_SECONDS)
            else:
                stale_recurring_keys.append(key)

        for key in stale_recurring_keys:
            _remove_from_recurring_block_index(key)

        current_recurring_index = _get_recurring_block_index()
        if current_recurring_index:
            cache.set(RECURRING_BLOCK_INDEX_KEY, current_recurring_index, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh practice timezone (the never-saved marker is left to expire)
    tz_val = cache.get(PRACTICE_TZ_KEY)
    if tz_val is not None and tz_val != _NEVER_SAVED:
        cache.set(PRACTICE_TZ_KEY, tz_val, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh schedulable roles, the bookable set the background job last
    # reconciled against (if it lapsed, the next change would go unapplied), and
    # the version install last synced (if it lapsed, a same-version redeploy
    # would rebuild every event)
    for key in (
        SCHEDULABLE_ROLES_KEY, SCHEDULABLE_SEEN_KEY, EXPIRED_SNOOZE_KEY, SYNCED_VERSION_KEY,
        FEATURES_KEY, RULE_DEFAULTS_KEY, ACCESS_KEY, PROVIDER_FACILITIES_KEY, PROVIDER_FACILITIES_INDEX_KEY,
    ):
        val = cache.get(key)
        if val is not None and val != _NEVER_SAVED:
            cache.set(key, val, timeout_seconds=CACHE_TTL_SECONDS)

    # Each provider's saved facilities are refreshed by the background job
    # (engine.facilities.refresh_provider_facility_ttls), which knows who is schedulable.

    # Refresh provider timezones
    tz_index = _get_provider_tz_index()
    if tz_index:
        for pid in tz_index:
            tz_key = f"{PROVIDER_TZ_PREFIX}{pid}"
            tz_data = cache.get(tz_key)
            if tz_data is not None:
                cache.set(tz_key, tz_data, timeout_seconds=CACHE_TTL_SECONDS)
        cache.set(PROVIDER_TZ_INDEX_KEY, tz_index, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh saved per-staff views
    view_index = _get_my_view_index()
    if view_index:
        for sid in view_index:
            view_key = f"{MY_VIEW_PREFIX}{sid}"
            view_data = cache.get(view_key)
            if view_data is not None:
                cache.set(view_key, view_data, timeout_seconds=CACHE_TTL_SECONDS)
        cache.set(MY_VIEW_INDEX_KEY, view_index, timeout_seconds=CACHE_TTL_SECONDS)

    # Refresh install sentinel
    sentinel = cache.get(INSTALL_SENTINEL_KEY)
    if sentinel is not None:
        cache.set(INSTALL_SENTINEL_KEY, sentinel, timeout_seconds=CACHE_TTL_SECONDS)

    # Mark that we just completed a full refresh
    mark_ttl_refresh_done()

    return refreshed


# ── Practice timezone ─────────────────────────────────────────────────


def get_practice_timezone() -> str:
    """Get the practice timezone name, defaulting to UTC."""
    val = load_setting(_get_cache(), PRACTICE_TZ_KEY)
    return str(val) if val else "UTC"


def set_practice_timezone(tz_name: str) -> None:
    """Store the practice timezone name."""
    save_setting(_get_cache(), PRACTICE_TZ_KEY, tz_name)


# ── Schedulable roles ─────────────────────────────────────────────────

def get_schedulable_roles() -> list[str] | None:
    """Get the StaffRole internal codes a practice chose as schedulable.

    Returns None when roles were never configured. Callers treat that as
    "every staff member with a Provider role type", which is what the plugin
    did before roles were configurable, so an upgrade changes nobody's
    bookability until a practice saves its own list.
    """
    val = load_setting(_get_cache(), SCHEDULABLE_ROLES_KEY)
    if val is None:
        return None
    return list(val)


def get_seen_schedulable_ids() -> list[str] | None:
    """The schedulable staff ids availability was last reconciled against."""
    cache = _get_cache()
    val = cache.get(SCHEDULABLE_SEEN_KEY)
    return None if val is None else list(val)


def set_seen_schedulable_ids(ids: list[str]) -> None:
    """Record the schedulable staff ids availability now reflects."""
    cache = _get_cache()
    cache.set(SCHEDULABLE_SEEN_KEY, sorted(ids), timeout_seconds=CACHE_TTL_SECONDS)


def set_schedulable_roles(codes: list[str]) -> None:
    """Store the schedulable role internal codes."""
    save_setting(_get_cache(), SCHEDULABLE_ROLES_KEY, codes)


# ── Per-provider timezone ────────────────────────────────────────────


def get_provider_timezone(provider_id: str) -> str | None:
    """Get a provider's timezone, or None if not explicitly set."""
    cache = _get_cache()
    val = cache.get(f"{PROVIDER_TZ_PREFIX}{provider_id}")
    return str(val) if val else None


def set_provider_timezone(provider_id: str, tz_name: str) -> None:
    """Store a provider's timezone and update the provider TZ index."""
    cache = _get_cache()
    cache.set(f"{PROVIDER_TZ_PREFIX}{provider_id}", tz_name, timeout_seconds=CACHE_TTL_SECONDS)
    _add_to_provider_tz_index(provider_id)


def clear_provider_timezone(provider_id: str) -> None:
    """Remove a provider's explicit timezone (reverts to practice TZ)."""
    cache = _get_cache()
    cache.delete(f"{PROVIDER_TZ_PREFIX}{provider_id}")
    _remove_from_provider_tz_index(provider_id)


def get_all_provider_timezones() -> dict[str, str]:
    """Return a dict of {provider_id: timezone} for all providers with explicit TZ."""
    cache = _get_cache()
    index = _get_provider_tz_index()
    if not index:
        return {}
    result: dict[str, str] = {}
    for pid in index:
        val = cache.get(f"{PROVIDER_TZ_PREFIX}{pid}")
        if val:
            result[pid] = str(val)
    return result


def _get_provider_tz_index() -> list[str]:
    """Get the list of provider IDs with explicit timezone set."""
    cache = _get_cache()
    index = cache.get(PROVIDER_TZ_INDEX_KEY)
    if index is None:
        return []
    return list(index)


def _add_to_provider_tz_index(provider_id: str) -> None:
    """Add a provider ID to the provider TZ index."""
    cache = _get_cache()
    index = _get_provider_tz_index()
    if provider_id not in index:
        index.append(provider_id)
    cache.set(PROVIDER_TZ_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


def _remove_from_provider_tz_index(provider_id: str) -> None:
    """Remove a provider ID from the provider TZ index."""
    cache = _get_cache()
    index = _get_provider_tz_index()
    if provider_id in index:
        index.remove(provider_id)
        cache.set(PROVIDER_TZ_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


# ── Per-staff saved view ──────────────────────────────────────────────
#
# The set of providers a staff member chose to see by default in the admin UI.
# Per-staff rather than global: two people managing different providers should
# not overwrite each other. An empty or absent list means "show everyone",
# which is the behavior before anyone saves a view.


def get_my_view(staff_id: str) -> list[str]:
    """Get the provider ids this staff member saved as their default view."""
    if not staff_id:
        return []
    cache = _get_cache()
    data = cache.get(f"{MY_VIEW_PREFIX}{staff_id}")
    return list(data) if data else []


def set_my_view(staff_id: str, provider_ids: list[str]) -> None:
    """Save this staff member's default view and index it for TTL refresh."""
    if not staff_id:
        return
    cache = _get_cache()
    cache.set(f"{MY_VIEW_PREFIX}{staff_id}", provider_ids, timeout_seconds=CACHE_TTL_SECONDS)
    _add_to_my_view_index(staff_id)


def clear_my_view(staff_id: str) -> None:
    """Remove this staff member's saved view, reverting them to seeing everyone."""
    if not staff_id:
        return
    cache = _get_cache()
    cache.delete(f"{MY_VIEW_PREFIX}{staff_id}")
    _remove_from_my_view_index(staff_id)


def _get_my_view_index() -> list[str]:
    """Get the list of staff ids that have a saved view."""
    cache = _get_cache()
    index = cache.get(MY_VIEW_INDEX_KEY)
    if index is None:
        return []
    return list(index)


def _add_to_my_view_index(staff_id: str) -> None:
    """Add a staff id to the saved-view index."""
    cache = _get_cache()
    index = _get_my_view_index()
    if staff_id not in index:
        index.append(staff_id)
    cache.set(MY_VIEW_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


def _remove_from_my_view_index(staff_id: str) -> None:
    """Remove a staff id from the saved-view index."""
    cache = _get_cache()
    index = _get_my_view_index()
    if staff_id in index:
        index.remove(staff_id)
        cache.set(MY_VIEW_INDEX_KEY, index, timeout_seconds=CACHE_TTL_SECONDS)


# ── Install sentinel ──────────────────────────────────────────────────


def is_first_install() -> bool:
    """Return True if the plugin has never been installed before."""
    cache = _get_cache()
    return cache.get(INSTALL_SENTINEL_KEY) is None


def mark_installed() -> None:
    """Record that the plugin has been installed."""
    cache = _get_cache()
    cache.set(INSTALL_SENTINEL_KEY, "1", timeout_seconds=CACHE_TTL_SECONDS)


def get_synced_version() -> str:
    """Return the plugin version whose events were last fully synced, or ''."""
    cache = _get_cache()
    val = cache.get(SYNCED_VERSION_KEY)
    return str(val) if val else ""


def set_synced_version(version: str) -> None:
    """Record the plugin version that a full event sync was last run for."""
    cache = _get_cache()
    cache.set(SYNCED_VERSION_KEY, version, timeout_seconds=CACHE_TTL_SECONDS)

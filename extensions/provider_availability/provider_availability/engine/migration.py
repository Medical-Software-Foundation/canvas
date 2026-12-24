"""One-time copy of earlier storage into this plugin's custom-data tables.

The install handler and the cron task call ``migrate_cache_to_custom_data``
before anything else. It copies two sources, then records the
``migration_complete`` setting so it never reads either again:

- the ``PluginConfigRecord`` settings row other copies of this plugin keep in
  this namespace (practice and provider timezones, install marker, last sync
  date). When that row says its own cache copy already ran, the cache is
  skipped: those copies stopped renewing it, so it can hold deleted items.
- every rule, block, recurring block, setting and saved view still in the
  plugin cache, where plugin versions up to 0.23 kept them. A setting in the
  ``PluginConfigRecord`` row wins over the cached value.

It is safe to run repeatedly. Rows already in custom data win over cached
copies, so a re-run never overwrites a newer edit. The flag is recorded only
after every write succeeds, so a run that fails partway is retried on the next
call. Once the flag is set the function returns without touching the cache, so
an item deleted afterwards is never copied back.
"""

from __future__ import annotations

from typing import Any

from logger import log

from provider_availability.engine.legacy_cache import (
    all_blocks as cache_all_blocks,
    all_recurring_blocks as cache_all_recurring_blocks,
    all_rules as cache_all_rules,
    provider_timezones as cache_provider_timezones,
    saved_views as cache_saved_views,
    settings_snapshot as cache_settings_snapshot,
)
from provider_availability.engine.storage import (
    INSTALLED_SETTING,
    LAST_SYNC_SETTING,
    PRACTICE_TZ_SETTING,
    PROVIDER_TZ_SETTING_PREFIX,
    is_migration_complete,
    mark_migration_complete,
    save_block,
    save_recurring_block,
    save_rule,
)
from provider_availability.models import (
    BlockMetadataRecord,
    PluginConfigRecord,
    RecurringBlockMetadataRecord,
    RuleRecord,
    SavedViewRecord,
    SettingRecord,
)


def migrate_cache_to_custom_data() -> dict[str, int] | None:
    """Copy the shared settings row and the plugin cache into custom data once.

    Returns per-entity counts of rows written, or None when the migration had
    already completed. Raises on a custom-data error so the caller can skip
    work that depends on stored data; the next call retries.
    """
    if is_migration_complete():
        return None

    config = _shared_config()
    read_cache = not config.get("migration_complete")

    rules = cache_all_rules() if read_cache else []
    existing_rule_ids = set(
        RuleRecord.objects.filter(rule_id__in=[r.id for r in rules]).values_list("rule_id", flat=True)
    )
    rules_written = 0
    for rule in rules:
        if rule.id not in existing_rule_ids:
            save_rule(rule)
            rules_written = rules_written + 1

    blocks = cache_all_blocks() if read_cache else []
    existing_block_ids = set(
        BlockMetadataRecord.objects.filter(block_id__in=[b.id for b in blocks]).values_list("block_id", flat=True)
    )
    blocks_written = 0
    for block in blocks:
        if block.id not in existing_block_ids:
            save_block(block)
            blocks_written = blocks_written + 1

    recurring = cache_all_recurring_blocks() if read_cache else []
    existing_recurring_ids = set(
        RecurringBlockMetadataRecord.objects.filter(block_id__in=[b.id for b in recurring]).values_list(
            "block_id", flat=True
        )
    )
    recurring_written = 0
    for rb in recurring:
        if rb.id not in existing_recurring_ids:
            save_recurring_block(rb)
            recurring_written = recurring_written + 1

    settings: dict[str, Any] = {}
    if read_cache:
        settings.update(cache_settings_snapshot())
        for provider_id, tz_name in cache_provider_timezones().items():
            settings[f"{PROVIDER_TZ_SETTING_PREFIX}{provider_id}"] = tz_name
    settings.update(_settings_from_config(config))
    existing_keys = set(
        SettingRecord.objects.filter(key__in=list(settings)).values_list("key", flat=True)
    )
    settings_written = 0
    for key, value in settings.items():
        if key not in existing_keys:
            SettingRecord.objects.create(key=key, value=value)
            settings_written = settings_written + 1

    views = cache_saved_views() if read_cache else {}
    existing_view_staff = set(
        SavedViewRecord.objects.filter(staff_id__in=list(views)).values_list("staff_id", flat=True)
    )
    views_written = 0
    for staff_id, provider_ids in views.items():
        if staff_id not in existing_view_staff:
            SavedViewRecord.objects.create(staff_id=staff_id, provider_ids=provider_ids)
            views_written = views_written + 1

    mark_migration_complete()

    counts = {
        "rules": rules_written,
        "blocks": blocks_written,
        "recurring_blocks": recurring_written,
        "settings": settings_written,
        "saved_views": views_written,
    }
    log.info("provider_availability: copied plugin cache into custom data: %s", counts)
    return counts


def _shared_config() -> dict[str, Any]:
    """The ``PluginConfigRecord`` row's values, or an empty dict when there is none."""
    row = PluginConfigRecord.objects.first()
    if row is None or row.data is None:
        return {}
    if not isinstance(row.data, dict):
        log.error("provider_availability: ignoring PluginConfigRecord row whose data is not an object")
        return {}
    return dict(row.data)


def _settings_from_config(config: dict[str, Any]) -> dict[str, Any]:
    """Map a ``PluginConfigRecord`` row's values onto this plugin's setting names.

    A value absent or empty in the row is absent from the result.
    """
    settings: dict[str, Any] = {}
    if config.get("practice_timezone"):
        settings[PRACTICE_TZ_SETTING] = str(config["practice_timezone"])
    provider_tzs = config.get("provider_timezones")
    if isinstance(provider_tzs, dict):
        for provider_id, tz_name in provider_tzs.items():
            if tz_name:
                settings[f"{PROVIDER_TZ_SETTING_PREFIX}{provider_id}"] = str(tz_name)
    if config.get("installed"):
        settings[INSTALLED_SETTING] = True
    if config.get("last_sync_date"):
        settings[LAST_SYNC_SETTING] = str(config["last_sync_date"])
    return settings

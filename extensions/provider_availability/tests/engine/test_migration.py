"""Tests for the one-time copy of the plugin cache into custom data."""

from datetime import datetime
from unittest.mock import patch

import pytest

from provider_availability.engine.migration import migrate_cache_to_custom_data
from provider_availability.engine.models import AdminBlock, ProviderAvailabilityRule, RecurringBlock
from provider_availability.engine.storage import (
    delete_rule_by_id,
    get_all_blocks,
    get_all_provider_timezones,
    get_all_recurring_blocks,
    get_all_rules,
    get_expired_snoozes,
    get_last_sync_date,
    get_my_view,
    get_practice_timezone,
    get_rule_by_id,
    get_schedulable_roles,
    get_seen_schedulable_ids,
    get_synced_version,
    is_first_install,
    is_migration_complete,
    save_block,
    save_recurring_block,
    save_rule,
    set_practice_timezone,
)


def _seed_cache_like_0_23(store):
    """Write the keys plugin version 0.23 kept in the cache, in its key format."""
    rule = ProviderAvailabilityRule(id="r1", provider_id="p1", group_id="g1")
    block = AdminBlock(
        id="b1", provider_id="p1", start=datetime(2027, 1, 4, 9, 0), end=datetime(2027, 1, 4, 12, 0)
    )
    hold = RecurringBlock(id="rb1", provider_id="p2", hold_type="same_day")
    store.update(
        {
            "pa:rules:index": ["pa:rules:p1:r1"],
            "pa:rules:p1:r1": rule.to_dict(),
            "pa:blocks:index": ["pa:blocks:p1:b1"],
            "pa:blocks:p1:b1": block.to_dict(),
            "pa:recurring_blocks:index": ["pa:recurring_blocks:p2:rb1"],
            "pa:recurring_blocks:p2:rb1": hold.to_dict(),
            "pa:practice_timezone": "America/Chicago",
            "pa:provider_tz:index": ["p1"],
            "pa:provider_tz:p1": "America/Denver",
            "pa:schedulable_roles": ["MD", "NP"],
            "pa:schedulable_ids_seen": ["p2", "p1"],
            "pa:expired_snoozed": {"p1": "2027-01-20"},
            "pa:my_view:index": ["s1"],
            "pa:my_view:s1": ["p1"],
            "pa:installed": "1",
            "pa:synced_version": "events-3",
            "pa:last_sync_date": "2026-12-20",
        }
    )
    return rule, block, hold


def test_copies_everything_from_the_cache(legacy_cache):
    rule, block, hold = _seed_cache_like_0_23(legacy_cache._store)

    counts = migrate_cache_to_custom_data()

    assert counts == {"rules": 1, "blocks": 1, "recurring_blocks": 1, "settings": 8, "saved_views": 1}
    assert [r.to_dict() for r in get_all_rules()] == [rule.to_dict()]
    assert [b.to_dict() for b in get_all_blocks()] == [block.to_dict()]
    assert [b.to_dict() for b in get_all_recurring_blocks()] == [hold.to_dict()]
    assert get_practice_timezone() == "America/Chicago"
    assert get_all_provider_timezones() == {"p1": "America/Denver"}
    assert get_schedulable_roles() == ["MD", "NP"]
    assert get_seen_schedulable_ids() == ["p1", "p2"]
    assert get_expired_snoozes() == {"p1": "2027-01-20"}
    assert get_my_view("s1") == ["p1"]
    assert get_last_sync_date() == "2026-12-20"
    assert is_migration_complete() is True


def test_carries_the_install_markers_so_upgrade_skips_the_full_resync(legacy_cache):
    _seed_cache_like_0_23(legacy_cache._store)
    migrate_cache_to_custom_data()
    assert is_first_install() is False
    assert get_synced_version() == "events-3"


def test_never_reads_the_cache_once_complete(legacy_cache):
    _seed_cache_like_0_23(legacy_cache._store)
    migrate_cache_to_custom_data()
    legacy_cache.get.reset_mock()

    assert migrate_cache_to_custom_data() is None
    legacy_cache.get.assert_not_called()


def test_a_deleted_rule_stays_deleted(legacy_cache):
    # The cache still holds the rule until its TTL lapses; a later run must
    # not copy it back.
    _seed_cache_like_0_23(legacy_cache._store)
    migrate_cache_to_custom_data()
    delete_rule_by_id("p1", "r1")

    migrate_cache_to_custom_data()

    assert get_all_rules() == []


def test_rows_already_stored_win_over_cached_copies(legacy_cache, custom_data):
    _seed_cache_like_0_23(legacy_cache._store)
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1", group_id="g1", is_active=False))
    set_practice_timezone("America/New_York")

    counts = migrate_cache_to_custom_data()

    assert counts["rules"] == 0
    assert len(custom_data["RuleRecord"].rows) == 1
    assert get_rule_by_id("p1", "r1").is_active is False
    assert get_practice_timezone() == "America/New_York"


def test_a_failed_run_leaves_the_flag_unset_and_the_retry_finishes(legacy_cache, custom_data):
    rule, block, _ = _seed_cache_like_0_23(legacy_cache._store)

    with patch("provider_availability.engine.migration.save_block", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError):
            migrate_cache_to_custom_data()
    assert is_migration_complete() is False
    assert [r.id for r in get_all_rules()] == ["r1"]

    counts = migrate_cache_to_custom_data()

    assert counts["rules"] == 0
    assert counts["blocks"] == 1
    assert len(custom_data["RuleRecord"].rows) == 1
    assert [b.id for b in get_all_blocks()] == [block.id]
    assert is_migration_complete() is True


def test_skips_entries_whose_cache_value_expired(legacy_cache):
    legacy_cache._store.update({"pa:rules:index": ["pa:rules:p1:gone"], "pa:provider_tz:index": ["p9"]})

    counts = migrate_cache_to_custom_data()

    assert counts == {"rules": 0, "blocks": 0, "recurring_blocks": 0, "settings": 0, "saved_views": 0}
    assert get_all_rules() == []
    assert get_all_provider_timezones() == {}


def test_an_empty_cache_still_completes(legacy_cache):
    assert migrate_cache_to_custom_data() == {
        "rules": 0,
        "blocks": 0,
        "recurring_blocks": 0,
        "settings": 0,
        "saved_views": 0,
    }
    assert is_migration_complete() is True
    assert is_first_install() is True


def test_stored_block_edits_win_over_cached_copies(legacy_cache, custom_data):
    _, block, hold = _seed_cache_like_0_23(legacy_cache._store)
    edited_block = AdminBlock.from_dict({**block.to_dict(), "reason": "edited"})
    edited_hold = RecurringBlock.from_dict({**hold.to_dict(), "hold_type": "next_day"})
    save_block(edited_block)
    save_recurring_block(edited_hold)

    counts = migrate_cache_to_custom_data()

    assert counts["blocks"] == 0
    assert counts["recurring_blocks"] == 0
    assert [b.reason for b in get_all_blocks()] == ["edited"]
    assert [b.hold_type for b in get_all_recurring_blocks()] == ["next_day"]


def test_skips_an_unreadable_cache_entry_and_copies_the_rest(legacy_cache, caplog):
    rule, block, hold = _seed_cache_like_0_23(legacy_cache._store)
    broken = rule.to_dict()
    del broken["provider_id"]
    legacy_cache._store["pa:rules:index"] = ["pa:rules:p1:broken", "pa:rules:p1:r1"]
    legacy_cache._store["pa:rules:p1:broken"] = broken

    counts = migrate_cache_to_custom_data()

    assert counts["rules"] == 1
    assert [r.id for r in get_all_rules()] == ["r1"]
    assert [b.id for b in get_all_blocks()] == [block.id]
    assert [b.id for b in get_all_recurring_blocks()] == [hold.id]
    assert is_migration_complete() is True
    assert "pa:rules:p1:broken" in caplog.text


def _seed_shared_config(custom_data, **data):
    """Write the single settings row other copies of this plugin keep in this namespace."""
    custom_data["PluginConfigRecord"].create(data=data)


def test_copies_settings_from_the_shared_config_row(custom_data):
    _seed_shared_config(
        custom_data,
        practice_timezone="America/Chicago",
        provider_timezones={"p1": "America/Denver", "p2": "America/Phoenix"},
        installed=True,
        last_sync_date="2026-12-20",
    )

    migrate_cache_to_custom_data()

    assert get_practice_timezone() == "America/Chicago"
    assert get_all_provider_timezones() == {"p1": "America/Denver", "p2": "America/Phoenix"}
    assert is_first_install() is False
    assert get_last_sync_date() == "2026-12-20"
    assert is_migration_complete() is True


def test_shared_config_row_wins_over_the_cache(legacy_cache, custom_data):
    _seed_cache_like_0_23(legacy_cache._store)
    _seed_shared_config(custom_data, practice_timezone="America/New_York", provider_timezones={"p1": "UTC"})

    migrate_cache_to_custom_data()

    assert get_practice_timezone() == "America/New_York"
    assert get_all_provider_timezones() == {"p1": "UTC"}


def test_skips_the_cache_when_the_shared_config_row_finished_its_own_copy(legacy_cache, custom_data):
    # Those copies stopped renewing the cache after their copy, so it can hold
    # rules deleted since.
    _seed_cache_like_0_23(legacy_cache._store)
    _seed_shared_config(custom_data, practice_timezone="America/Chicago", installed=True, migration_complete=True)

    counts = migrate_cache_to_custom_data()

    legacy_cache.get.assert_not_called()
    assert counts["rules"] == 0
    assert get_all_rules() == []
    assert get_practice_timezone() == "America/Chicago"
    assert is_first_install() is False
    assert is_migration_complete() is True


def test_ignores_a_shared_config_row_that_is_not_an_object(custom_data):
    _seed_shared_config(custom_data)
    custom_data["PluginConfigRecord"].rows[0].data = ["not", "an", "object"]

    migrate_cache_to_custom_data()

    assert get_practice_timezone() == "UTC"
    assert is_migration_complete() is True

"""Tests for provider_availability.engine.storage."""

from datetime import datetime

from provider_availability.engine.models import AdminBlock, ProviderAvailabilityRule, RecurringBlock
from provider_availability.engine.storage import (
    clear_my_view,
    clear_provider_timezone,
    delete_block,
    delete_recurring_block,
    delete_rule_by_id,
    delete_rules_for_provider,
    get_all_blocks,
    get_all_provider_timezones,
    get_all_recurring_blocks,
    get_all_rules,
    get_block_by_id,
    get_blocks_by_group,
    get_blocks_for_provider,
    get_expired_snoozes,
    get_last_sync_date,
    get_my_view,
    get_practice_timezone,
    get_provider_timezone,
    get_recurring_block_by_id,
    get_recurring_blocks_by_group,
    get_recurring_blocks_for_provider,
    get_rule_by_id,
    get_rules_by_group,
    get_rules_for_provider,
    get_seen_schedulable_ids,
    get_synced_version,
    is_first_install,
    is_migration_complete,
    mark_installed,
    mark_migration_complete,
    save_block,
    save_recurring_block,
    save_rule,
    set_expired_snoozes,
    set_last_sync_date,
    set_my_view,
    set_practice_timezone,
    set_provider_timezone,
    set_seen_schedulable_ids,
    set_synced_version,
)


def _block(block_id, provider_id="p1", group_id=""):
    return AdminBlock(
        id=block_id,
        provider_id=provider_id,
        start=datetime(2026, 1, 1, 9, 0),
        end=datetime(2026, 1, 1, 12, 0),
        group_id=group_id,
    )


# ── Rules ─────────────────────────────────────────────────────────────


def test_save_and_get_rule_roundtrips_every_field(sample_rule):
    save_rule(sample_rule)
    assert get_rule_by_id(sample_rule.provider_id, sample_rule.id).to_dict() == sample_rule.to_dict()


def test_save_rule_writes_lookup_columns(custom_data):
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1", group_id="g1"))
    (row,) = custom_data["RuleRecord"].rows
    assert (row.rule_id, row.provider_id, row.group_id) == ("r1", "p1", "g1")


def test_saving_a_rule_again_replaces_its_row(custom_data, sample_rule):
    save_rule(sample_rule)
    sample_rule.is_active = False
    save_rule(sample_rule)
    assert len(custom_data["RuleRecord"].rows) == 1
    assert get_rule_by_id(sample_rule.provider_id, sample_rule.id).is_active is False


def test_get_rule_is_scoped_to_its_provider(sample_rule):
    save_rule(sample_rule)
    assert get_rule_by_id("another-provider", sample_rule.id) is None


def test_get_rule_not_found():
    assert get_rule_by_id("p1", "missing") is None


def test_get_rules_for_provider_returns_only_theirs():
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1"))
    save_rule(ProviderAvailabilityRule(id="r2", provider_id="p1"))
    save_rule(ProviderAvailabilityRule(id="r3", provider_id="p2"))
    assert {r.id for r in get_rules_for_provider("p1")} == {"r1", "r2"}
    assert get_rules_for_provider("p3") == []


def test_get_all_rules():
    assert get_all_rules() == []
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1"))
    save_rule(ProviderAvailabilityRule(id="r2", provider_id="p2"))
    assert {r.id for r in get_all_rules()} == {"r1", "r2"}


def test_delete_rule_by_id_leaves_other_rules(sample_rule):
    save_rule(sample_rule)
    save_rule(ProviderAvailabilityRule(id="other", provider_id=sample_rule.provider_id))
    assert delete_rule_by_id(sample_rule.provider_id, sample_rule.id) is True
    assert [r.id for r in get_all_rules()] == ["other"]


def test_delete_rules_for_provider_counts_and_keeps_others():
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1"))
    save_rule(ProviderAvailabilityRule(id="r2", provider_id="p1"))
    save_rule(ProviderAvailabilityRule(id="r3", provider_id="p2"))
    assert delete_rules_for_provider("p1") == 2
    assert [r.id for r in get_all_rules()] == ["r3"]
    assert delete_rules_for_provider("nobody") == 0


# ── One-off blocks ────────────────────────────────────────────────────


def test_save_and_get_block_roundtrips(sample_block):
    save_block(sample_block)
    assert get_block_by_id(sample_block.provider_id, sample_block.id).to_dict() == sample_block.to_dict()


def test_get_block_not_found():
    assert get_block_by_id("p1", "missing") is None


def test_blocks_for_provider_and_all_blocks():
    save_block(_block("b1", "p1"))
    save_block(_block("b2", "p2"))
    assert [b.id for b in get_blocks_for_provider("p1")] == ["b1"]
    assert {b.id for b in get_all_blocks()} == {"b1", "b2"}


def test_delete_block_leaves_other_blocks():
    save_block(_block("b1"))
    save_block(_block("b2"))
    assert delete_block("p1", "b1") is True
    assert [b.id for b in get_all_blocks()] == ["b2"]


# ── Recurring blocks ──────────────────────────────────────────────────


def test_save_and_get_recurring_block_roundtrips(custom_data, sample_recurring_block):
    save_recurring_block(sample_recurring_block)
    got = get_recurring_block_by_id(sample_recurring_block.provider_id, sample_recurring_block.id)
    assert got.to_dict() == sample_recurring_block.to_dict()
    (row,) = custom_data["RecurringBlockMetadataRecord"].rows
    assert row.hold_type == sample_recurring_block.hold_type


def test_get_recurring_block_not_found():
    assert get_recurring_block_by_id("p1", "missing") is None


def test_recurring_blocks_for_provider_and_all():
    save_recurring_block(RecurringBlock(id="rb1", provider_id="p1"))
    save_recurring_block(RecurringBlock(id="rb2", provider_id="p2"))
    assert [b.id for b in get_recurring_blocks_for_provider("p1")] == ["rb1"]
    assert {b.id for b in get_all_recurring_blocks()} == {"rb1", "rb2"}


def test_delete_recurring_block_leaves_others():
    save_recurring_block(RecurringBlock(id="rb1", provider_id="p1"))
    save_recurring_block(RecurringBlock(id="rb2", provider_id="p1"))
    assert delete_recurring_block("p1", "rb1") is True
    assert [b.id for b in get_all_recurring_blocks()] == ["rb2"]


# ── Group lookups ─────────────────────────────────────────────────────


def test_get_rules_by_group():
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1", group_id="group-1"))
    save_rule(ProviderAvailabilityRule(id="r2", provider_id="p2", group_id="group-1"))
    save_rule(ProviderAvailabilityRule(id="r3", provider_id="p3", group_id="group-2"))
    assert {r.id for r in get_rules_by_group("group-1")} == {"r1", "r2"}


def test_get_blocks_by_group():
    save_block(_block("b1", group_id="g1"))
    save_block(_block("b2", group_id="g2"))
    assert [b.id for b in get_blocks_by_group("g1")] == ["b1"]


def test_get_recurring_blocks_by_group():
    save_recurring_block(RecurringBlock(id="rb1", provider_id="p1", group_id="g1"))
    save_recurring_block(RecurringBlock(id="rb2", provider_id="p2", group_id="g1"))
    save_recurring_block(RecurringBlock(id="rb3", provider_id="p2", group_id="g2"))
    assert {b.id for b in get_recurring_blocks_by_group("g1")} == {"rb1", "rb2"}


def test_empty_group_id_matches_nothing():
    # Ungrouped items store group_id "", and "" must not gather them all up.
    save_rule(ProviderAvailabilityRule(id="r1", provider_id="p1"))
    save_block(_block("b1"))
    save_recurring_block(RecurringBlock(id="rb1", provider_id="p1"))
    assert get_rules_by_group("") == []
    assert get_blocks_by_group("") == []
    assert get_recurring_blocks_by_group("") == []


# ── Settings ──────────────────────────────────────────────────────────


def test_practice_timezone_defaults_to_utc_then_saves():
    assert get_practice_timezone() == "UTC"
    set_practice_timezone("America/Chicago")
    assert get_practice_timezone() == "America/Chicago"


def test_provider_timezones():
    assert get_provider_timezone("p1") is None
    assert get_all_provider_timezones() == {}
    set_provider_timezone("p1", "America/New_York")
    set_provider_timezone("p2", "America/Denver")
    set_provider_timezone("p1", "America/Phoenix")
    assert get_provider_timezone("p1") == "America/Phoenix"
    assert get_all_provider_timezones() == {"p1": "America/Phoenix", "p2": "America/Denver"}


def test_provider_timezones_ignore_other_settings():
    set_practice_timezone("America/Chicago")
    set_provider_timezone("p1", "America/Denver")
    assert get_all_provider_timezones() == {"p1": "America/Denver"}


def test_clear_provider_timezone():
    set_provider_timezone("p1", "America/New_York")
    clear_provider_timezone("p1")
    clear_provider_timezone("never-set")
    assert get_provider_timezone("p1") is None
    assert get_all_provider_timezones() == {}


def test_each_setting_is_its_own_row(custom_data):
    # Writers of different settings must not overwrite each other.
    set_practice_timezone("America/Chicago")
    set_last_sync_date("2026-12-21")
    set_seen_schedulable_ids(["b", "a"])
    assert get_practice_timezone() == "America/Chicago"
    assert get_last_sync_date() == "2026-12-21"
    assert get_seen_schedulable_ids() == ["a", "b"]
    assert len(custom_data["SettingRecord"].rows) == 3


def test_sync_date():
    assert get_last_sync_date() == ""
    set_last_sync_date("2026-03-15")
    assert get_last_sync_date() == "2026-03-15"


def test_seen_schedulable_ids_distinguishes_never_from_empty():
    assert get_seen_schedulable_ids() is None
    set_seen_schedulable_ids([])
    assert get_seen_schedulable_ids() == []


def test_expired_snoozes():
    assert get_expired_snoozes() == {}
    set_expired_snoozes({"p1": "2027-01-20"})
    assert get_expired_snoozes() == {"p1": "2027-01-20"}


def test_install_and_sync_markers():
    assert is_first_install() is True
    assert get_synced_version() == ""
    mark_installed()
    set_synced_version("events-3")
    assert is_first_install() is False
    assert get_synced_version() == "events-3"


def test_migration_flag():
    assert is_migration_complete() is False
    mark_migration_complete()
    assert is_migration_complete() is True


# ── Saved views ───────────────────────────────────────────────────────


def test_saved_views_are_per_staff():
    set_my_view("s1", ["p1", "p2"])
    set_my_view("s2", ["p3"])
    set_my_view("s1", ["p2"])
    assert get_my_view("s1") == ["p2"]
    assert get_my_view("s2") == ["p3"]


def test_clear_my_view_leaves_others():
    set_my_view("s1", ["p1"])
    set_my_view("s2", ["p3"])
    clear_my_view("s1")
    assert get_my_view("s1") == []
    assert get_my_view("s2") == ["p3"]


def test_blank_staff_id_never_saves(custom_data):
    set_my_view("", ["p1"])
    clear_my_view("")
    assert get_my_view("") == []
    assert custom_data["SavedViewRecord"].rows == []

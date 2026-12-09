"""Settings kept in the SavedSetting table, with the cache in front of it."""

from unittest.mock import MagicMock, call, patch

import pytest

from provider_availability.engine import settings, storage
from provider_availability.engine.storage import (
    ACCESS_KEY,
    CACHE_TTL_SECONDS,
    FEATURES_KEY,
    PRACTICE_TZ_KEY,
    SCHEDULABLE_ROLES_KEY,
    copy_settings_to_table,
    NEVER_SAVED_TTL_SECONDS,
    load_setting,
    refresh_all_ttls,
    save_setting,
)
from provider_availability.protocols.settings_copy import CopySettingsOnInstall
from tests.conftest import FakeCache

SC_MODULE = "provider_availability.protocols.settings_copy"
ADMIN = "a" * 32


class TestLoadSetting:
    def test_a_cached_value_needs_no_query(self, saved_settings):
        cache = FakeCache()
        cache.set(ACCESS_KEY, {"admins_saved": True})
        assert load_setting(cache, ACCESS_KEY) == {"admins_saved": True}
        assert saved_settings.queries == 0

    def test_a_cache_miss_reads_the_table_and_caches_it(self, saved_settings):
        cache = MagicMock()
        cache.get.return_value = None
        saved_settings.rows[ACCESS_KEY] = {"admin_staff_ids": [ADMIN]}
        assert load_setting(cache, ACCESS_KEY, {}) == {"admin_staff_ids": [ADMIN]}
        assert cache.mock_calls == [
            call.get(ACCESS_KEY),
            call.set(ACCESS_KEY, {"admin_staff_ids": [ADMIN]}, timeout_seconds=CACHE_TTL_SECONDS),
        ]

    def test_a_never_saved_setting_caches_its_starting_value(self, saved_settings):
        cache = FakeCache()
        assert load_setting(cache, FEATURES_KEY, {}) == {}
        assert load_setting(cache, FEATURES_KEY, {}) == {}
        assert saved_settings.queries == 1
        assert saved_settings.rows == {}

    def test_a_never_saved_setting_with_no_starting_value_costs_one_query(self, saved_settings):
        cache = FakeCache()
        for _ in range(3):
            assert load_setting(cache, SCHEDULABLE_ROLES_KEY) is None
        assert saved_settings.queries == 1

    def test_never_saved_practice_timezone_costs_one_query(self, saved_settings):
        cache = FakeCache()
        with patch("provider_availability.engine.storage._get_cache", return_value=cache):
            for _ in range(200):
                assert storage.get_practice_timezone() == "UTC"
            assert storage.get_schedulable_roles() is None
            assert storage.get_schedulable_roles() is None
        assert saved_settings.queries == 2

    def test_saving_replaces_the_never_saved_marker(self, saved_settings):
        cache = FakeCache()
        with patch("provider_availability.engine.storage._get_cache", return_value=cache):
            assert storage.get_schedulable_roles() is None
            storage.set_schedulable_roles(["MD"])
            assert storage.get_schedulable_roles() == ["MD"]


class TestNeverSavedMarker:
    def test_the_marker_expires_in_five_minutes(self, saved_settings):
        cache = MagicMock()
        cache.get.return_value = None
        assert load_setting(cache, ACCESS_KEY, {}) == {}
        assert cache.set.mock_calls == [call(ACCESS_KEY, {"pa_never_saved": True}, timeout_seconds=NEVER_SAVED_TTL_SECONDS)]
        assert NEVER_SAVED_TTL_SECONDS == 300

    def test_the_six_hour_renewal_leaves_the_marker_to_expire(self, saved_settings):
        cache = FakeCache()
        load_setting(cache, ACCESS_KEY, {})
        load_setting(cache, PRACTICE_TZ_KEY)
        cache.set(FEATURES_KEY, {"holds": False})
        renewed = []
        real_set = cache.set

        def recording_set(key, value, timeout_seconds=None):
            renewed.append(key)
            real_set(key, value, timeout_seconds)

        with patch("provider_availability.engine.storage._get_cache", return_value=cache), \
             patch.object(cache, "set", side_effect=recording_set):
            refresh_all_ttls()
        assert FEATURES_KEY in renewed
        assert ACCESS_KEY not in renewed
        assert PRACTICE_TZ_KEY not in renewed


class TestSavesBuildOnTheTable:
    def test_a_save_reads_the_locked_row_not_a_stale_cache(self, settings_cache, saved_settings):
        settings.save_group("North", [], [ADMIN])
        # Another process's cache copy from before that save.
        settings_cache.data[ACCESS_KEY] = {"groups": []}
        settings.save_group("South", [], [ADMIN])
        assert [g["name"] for g in settings.get_access_config()["groups"]] == ["North", "South"]
        assert saved_settings.locks == 2

    def test_a_refused_change_saves_nothing(self, settings_cache, saved_settings):
        settings.save_group("North", [], [ADMIN])
        before = dict(saved_settings.rows)
        with pytest.raises(ValueError):
            settings.save_group("north", [], [])
        assert saved_settings.rows == before

    def test_the_cache_is_written_while_the_row_is_locked(self, saved_settings):
        from contextlib import contextmanager

        events: list[str] = []

        @contextmanager
        def locked():
            events.append("lock")
            yield
            events.append("unlock")

        cache = FakeCache()
        real_set = cache.set

        def recording_set(key, value, timeout_seconds=None):
            events.append("cache")
            real_set(key, value, timeout_seconds)

        with patch("provider_availability.engine.storage._atomic", side_effect=locked), \
             patch.object(cache, "set", side_effect=recording_set):
            storage.update_setting(cache, ACCESS_KEY, lambda v: {**v, "default_access": "none"}, {})
        assert events == ["lock", "cache", "unlock"]
        assert saved_settings.rows[ACCESS_KEY] == {"default_access": "none"}

    def test_features_build_on_the_table(self, settings_cache, saved_settings):
        settings.set_feature("holds", False, keep_existing_overrides=False)
        settings_cache.data[FEATURES_KEY] = {}
        settings.set_feature("buffers", False)
        features = settings.get_features()
        assert (features["holds"], features["buffers"]) == (False, False)


class TestSaveSetting:
    def test_saves_to_the_table_and_the_cache(self, saved_settings):
        cache = MagicMock()
        save_setting(cache, PRACTICE_TZ_KEY, "America/Denver")
        assert saved_settings.rows == {PRACTICE_TZ_KEY: "America/Denver"}
        assert cache.mock_calls == [call.set(PRACTICE_TZ_KEY, "America/Denver", timeout_seconds=CACHE_TTL_SECONDS)]


class TestSettingsOutliveTheCache:
    def test_admins_come_back_after_the_cache_loses_them(self, settings_cache, saved_settings):
        settings.set_admins([], [ADMIN])
        settings.set_default_access("none")
        settings_cache.data.clear()
        config = settings.get_access_config()
        assert config["admin_staff_ids"] == [ADMIN]
        assert config["admins_saved"] is True
        assert config["default_access"] == "none"

    def test_feature_switches_come_back_after_the_cache_loses_them(self, settings_cache):
        settings.set_feature("holds", False)
        settings_cache.data.clear()
        assert settings.is_feature_on("holds") is False

    def test_practice_timezone_and_roles_come_back(self, saved_settings):
        cache = FakeCache()
        with patch("provider_availability.engine.storage._get_cache", return_value=cache):
            storage.set_practice_timezone("America/Chicago")
            storage.set_schedulable_roles(["MD"])
            cache.data.clear()
            assert storage.get_practice_timezone() == "America/Chicago"
            assert storage.get_schedulable_roles() == ["MD"]


class TestCopySettingsToTable:
    def test_copies_cached_settings_the_table_lacks(self, saved_settings):
        cache = FakeCache()
        cache.set(ACCESS_KEY, {"admin_staff_ids": [ADMIN]})
        cache.set(FEATURES_KEY, {"holds": False})
        saved_settings.rows[FEATURES_KEY] = {"holds": True}
        with patch("provider_availability.engine.storage._get_cache", return_value=cache):
            copied = copy_settings_to_table()
        assert copied == 1
        # The table's own value wins over an older cached one.
        assert saved_settings.rows == {ACCESS_KEY: {"admin_staff_ids": [ADMIN]}, FEATURES_KEY: {"holds": True}}

    def test_the_never_saved_marker_is_not_copied(self, saved_settings):
        cache = FakeCache()
        load_setting(cache, ACCESS_KEY, {})
        with patch("provider_availability.engine.storage._get_cache", return_value=cache):
            assert copy_settings_to_table() == 0
        assert saved_settings.rows == {}

    def test_nothing_cached_copies_nothing(self, saved_settings):
        with patch("provider_availability.engine.storage._get_cache", return_value=FakeCache()):
            assert copy_settings_to_table() == 0
        assert saved_settings.rows == {}


class TestCopySettingsOnInstall:
    def test_copies_settings_and_returns_no_effects(self):
        with patch(f"{SC_MODULE}.copy_settings_to_table", return_value=2) as copy:
            assert CopySettingsOnInstall(MagicMock()).compute() == []
        assert copy.mock_calls == [call()]

    def test_a_failed_copy_is_raised(self):
        with patch(f"{SC_MODULE}.copy_settings_to_table", side_effect=RuntimeError("table")):
            with pytest.raises(RuntimeError):
                CopySettingsOnInstall(MagicMock()).compute()

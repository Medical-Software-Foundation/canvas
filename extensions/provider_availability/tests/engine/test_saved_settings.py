"""Settings kept in the SavedSetting table, with the cache in front of it."""

from unittest.mock import MagicMock, call, patch

from provider_availability.engine import settings, storage
from provider_availability.engine.storage import (
    ACCESS_KEY,
    CACHE_TTL_SECONDS,
    FEATURES_KEY,
    PRACTICE_TZ_KEY,
    SCHEDULABLE_ROLES_KEY,
    copy_settings_to_table,
    load_setting,
    save_setting,
)
from provider_availability.protocols.staff_lifecycle import OnPluginInstalled
from tests.conftest import FakeCache

SL_MODULE = "provider_availability.protocols.staff_lifecycle"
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

    def test_no_starting_value_caches_nothing(self, saved_settings):
        cache = FakeCache()
        assert load_setting(cache, SCHEDULABLE_ROLES_KEY) is None
        assert cache.data == {}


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

    def test_nothing_cached_copies_nothing(self, saved_settings):
        with patch("provider_availability.engine.storage._get_cache", return_value=FakeCache()):
            assert copy_settings_to_table() == 0
        assert saved_settings.rows == {}


class TestInstallCopiesSettings:
    def _install(self, copy):
        handler = OnPluginInstalled(MagicMock())
        with patch(f"{SL_MODULE}.get_schedulable_staff", return_value=[]), \
             patch("provider_availability.engine.admin_calendar.CalendarModel.objects"), \
             patch(f"{SL_MODULE}.copy_settings_to_table", copy), \
             patch(f"{SL_MODULE}.is_first_install", return_value=False), \
             patch(f"{SL_MODULE}._event_layout_marker", return_value="1.0"), \
             patch(f"{SL_MODULE}.get_synced_version", return_value="1.0"), \
             patch(f"{SL_MODULE}.log_job_failure") as failure:
            result = handler.compute()
        return result, failure

    def test_install_copies_settings(self):
        copy = MagicMock(return_value=2)
        result, failure = self._install(copy)
        assert copy.mock_calls == [call()]
        assert failure.mock_calls == []
        assert result == []

    def test_a_failed_copy_is_logged_and_install_carries_on(self):
        copy = MagicMock(side_effect=RuntimeError("table"))
        result, failure = self._install(copy)
        assert failure.mock_calls == [call("install_copy_settings")]
        assert result == []

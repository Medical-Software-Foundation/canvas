"""Tests for provider_availability.cron.cache_refresh."""

import datetime as dt
from datetime import date, timedelta
import pytest
from unittest.mock import MagicMock, call, patch

from provider_availability.cron.cache_refresh import (
    _reconcile_if_schedulable_changed,
    CacheRefreshTask,
    _daily_resync,
    _ensure_provider_calendars,
    _refresh_hold_blocks,
    _refresh_lead_time_blocks,
)
from provider_availability.engine.legacy_cache import CACHE_TTL_SECONDS as LEGACY_CACHE_TTL_SECONDS
from provider_availability.engine.models import (
    BookingInterval,
    ProviderAvailabilityRule,
    TimeWindow,
)


CR_MODULE = "provider_availability.cron.cache_refresh"


class TestCacheRefreshTaskExecute:
    """Test that execute() copies the cache first and delegates to helpers."""

    @pytest.fixture(autouse=True)
    def _no_schedulable_change(self):
        with patch(f"{CR_MODULE}.get_schedulable_staff", return_value=[]), \
             patch(f"{CR_MODULE}._reconcile_if_schedulable_changed", return_value=[]):
            yield

    def test_execute_copies_the_cache_first_then_runs_every_step(self):
        handler = CacheRefreshTask(MagicMock())
        order = []

        with patch(f"{CR_MODULE}.migrate_cache_to_custom_data", side_effect=lambda: order.append("migrate")) as mock_migrate, \
             patch(f"{CR_MODULE}.get_last_sync_date", return_value=date.today().isoformat()), \
             patch(f"{CR_MODULE}._ensure_provider_calendars", side_effect=lambda s: order.append("cal") or []) as mock_cal, \
             patch(f"{CR_MODULE}._daily_resync", return_value=[]) as mock_resync, \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[]) as mock_lead, \
             patch(f"{CR_MODULE}._refresh_hold_blocks", return_value=[]) as mock_hold:

            result = handler.execute()

            assert mock_migrate.mock_calls == [call()]
            assert order == ["migrate", "cal"]
            assert mock_cal.mock_calls == [call([])]
            assert mock_resync.mock_calls == [call()]
            assert mock_lead.mock_calls == [call(set())]  # the bookable set (empty here)
            # Same day → hold refresh is NOT run
            assert mock_hold.mock_calls == []
            assert result == []

    def test_a_failed_cache_copy_skips_every_step_and_logs_it(self, caplog):
        handler = CacheRefreshTask(MagicMock())

        with patch(f"{CR_MODULE}.migrate_cache_to_custom_data", side_effect=RuntimeError("namespace missing")), \
             patch(f"{CR_MODULE}.get_last_sync_date") as mock_sync_date, \
             patch(f"{CR_MODULE}._ensure_provider_calendars") as mock_cal, \
             patch(f"{CR_MODULE}._daily_resync") as mock_resync, \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks") as mock_lead, \
             patch(f"{CR_MODULE}._refresh_hold_blocks") as mock_hold:

            result = handler.execute()

        assert result == []
        for skipped in (mock_sync_date, mock_cal, mock_resync, mock_lead, mock_hold):
            assert skipped.mock_calls == []
        assert "PA_JOB_FAILED cache_migration all" in caplog.text

    def test_a_failed_cache_copy_renews_the_cache_ttls(self, legacy_cache):
        legacy_cache._store.update(
            {
                "pa:rules:index": ["pa:rules:p1:r1"],
                "pa:rules:p1:r1": {"id": "r1"},
                "pa:practice_timezone": "America/Chicago",
            }
        )
        handler = CacheRefreshTask(MagicMock())

        with patch(f"{CR_MODULE}.migrate_cache_to_custom_data", side_effect=RuntimeError("db down")):
            assert handler.execute() == []

        renewed = {c.args[0]: c.kwargs["timeout_seconds"] for c in legacy_cache.set.mock_calls}
        assert set(renewed) == {"pa:rules:index", "pa:rules:p1:r1", "pa:practice_timezone"}
        assert set(renewed.values()) == {LEGACY_CACHE_TTL_SECONDS}

    def test_a_completed_copy_leaves_the_cache_ttls_alone(self, legacy_cache):
        legacy_cache._store.update({"pa:practice_timezone": "America/Chicago"})
        handler = CacheRefreshTask(MagicMock())
        with patch(f"{CR_MODULE}._ensure_provider_calendars", return_value=[]), \
             patch(f"{CR_MODULE}._daily_resync", return_value=[]), \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[]), \
             patch(f"{CR_MODULE}._refresh_hold_blocks", return_value=[]):
            handler.execute()
            legacy_cache.set.reset_mock()
            handler.execute()
        legacy_cache.set.assert_not_called()

    def test_runs_against_custom_data_with_nothing_patched_but_the_steps(self):
        # The autouse fakes give an empty cache and empty tables: the copy
        # completes and the steps run.
        handler = CacheRefreshTask(MagicMock())
        with patch(f"{CR_MODULE}._ensure_provider_calendars", return_value=[]), \
             patch(f"{CR_MODULE}._daily_resync", return_value=[]) as mock_resync, \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[]), \
             patch(f"{CR_MODULE}._refresh_hold_blocks", return_value=[]):
            assert handler.execute() == []
        assert mock_resync.mock_calls == [call()]

    def test_execute_refreshes_holds_only_on_day_change(self):
        """Hold refresh runs when the day rolled over, and is skipped otherwise."""
        handler = CacheRefreshTask(MagicMock())
        hold_effect = MagicMock()

        common = {
            "cal": patch(f"{CR_MODULE}._ensure_provider_calendars", return_value=[]),
            "resync": patch(f"{CR_MODULE}._daily_resync", return_value=[]),
            "lead": patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[]),
        }

        # Day changed (last sync was yesterday) → hold refresh runs
        with common["cal"], common["resync"], common["lead"], \
             patch(f"{CR_MODULE}.get_last_sync_date", return_value="2000-01-01"), \
             patch(f"{CR_MODULE}._refresh_hold_blocks", return_value=[hold_effect]) as mock_hold:
            result = handler.execute()
            assert mock_hold.mock_calls == [call()]
            assert result == [hold_effect]

        # Same day → hold refresh skipped
        with patch(f"{CR_MODULE}._ensure_provider_calendars", return_value=[]), \
             patch(f"{CR_MODULE}._daily_resync", return_value=[]), \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[]), \
             patch(f"{CR_MODULE}.get_last_sync_date", return_value=date.today().isoformat()), \
             patch(f"{CR_MODULE}._refresh_hold_blocks", return_value=[hold_effect]) as mock_hold2:
            result = handler.execute()
            assert mock_hold2.mock_calls == []
            assert result == []

    def test_execute_aggregates_effects(self):
        handler = CacheRefreshTask(MagicMock())

        cal_effect = MagicMock()
        resync_effect = MagicMock()
        lead_effect = MagicMock()

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=date.today().isoformat()), \
             patch(f"{CR_MODULE}._ensure_provider_calendars", return_value=[cal_effect]), \
             patch(f"{CR_MODULE}._daily_resync", return_value=[resync_effect]), \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[lead_effect]), \
             patch(f"{CR_MODULE}._refresh_hold_blocks", return_value=[]):

            result = handler.execute()

            assert result == [cal_effect, resync_effect, lead_effect]


class TestDailyResync:
    """Test _daily_resync: only syncs on date change and for boundary rules."""

    def test_skips_when_already_synced_today(self):
        today_str = date.today().isoformat()

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=today_str) as mock_get, \
             patch(f"{CR_MODULE}.get_all_rules") as mock_rules:

            result = _daily_resync()

            assert mock_get.mock_calls == [call()]
            assert mock_rules.mock_calls == []
            assert result == []

    def test_syncs_on_new_day(self):
        yesterday_str = (date.today() - timedelta(days=1)).isoformat()
        today = date.today()

        rule_starting_today = MagicMock()
        rule_starting_today.is_active = True
        rule_starting_today.weekly_schedule = {"monday": []}
        rule_starting_today.effective_start = today
        rule_starting_today.effective_end = None
        rule_starting_today.provider_id = "p1"

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=yesterday_str), \
             patch(f"{CR_MODULE}.get_all_rules", return_value=[rule_starting_today]) as mock_rules, \
             patch(f"{CR_MODULE}.get_schedulable_provider_ids", return_value={"p1", "p2"}), \
             patch(f"{CR_MODULE}.sync_provider_availability", return_value=["effect1"]) as mock_sync, \
             patch(f"{CR_MODULE}.set_last_sync_date") as mock_set:

            result = _daily_resync()

            assert mock_rules.mock_calls == [call()]
            assert mock_sync.mock_calls == [call("p1", schedulable_ids={"p1", "p2"})]
            assert mock_set.mock_calls == [call(today.isoformat())]
            assert result == ["effect1"]

    def test_daily_rule_starting_today_is_synced(self):
        """Daily rules keep their hours in time_windows and have no weekly schedule."""
        today = date.today()
        daily = MagicMock()
        daily.is_active = True
        daily.recurrence_frequency = "daily"
        daily.weekly_schedule = {}
        daily.time_windows = ["9-5"]
        daily.effective_start = today
        daily.effective_end = None
        daily.provider_id = "p3"

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=""), \
             patch(f"{CR_MODULE}.get_all_rules", return_value=[daily]), \
             patch(f"{CR_MODULE}.get_schedulable_provider_ids", return_value={"p3"}), \
             patch(f"{CR_MODULE}.sync_provider_availability", return_value=["fx"]) as mock_sync, \
             patch(f"{CR_MODULE}.set_last_sync_date"):
            assert _daily_resync() == ["fx"]
            assert mock_sync.mock_calls == [call("p3", schedulable_ids={"p3"})]

    def test_syncs_rule_expiring_yesterday(self):
        today = date.today()
        yesterday = today - timedelta(days=1)

        rule_expired_yesterday = MagicMock()
        rule_expired_yesterday.is_active = True
        rule_expired_yesterday.weekly_schedule = {"tuesday": []}
        rule_expired_yesterday.effective_start = None
        rule_expired_yesterday.effective_end = yesterday
        rule_expired_yesterday.provider_id = "p2"

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=""), \
             patch(f"{CR_MODULE}.get_all_rules", return_value=[rule_expired_yesterday]), \
             patch(f"{CR_MODULE}.get_schedulable_provider_ids", return_value={"p1", "p2"}), \
             patch(f"{CR_MODULE}.sync_provider_availability", return_value=[]) as mock_sync, \
             patch(f"{CR_MODULE}.set_last_sync_date") as mock_set:

            result = _daily_resync()

            assert mock_sync.mock_calls == [call("p2", schedulable_ids={"p1", "p2"})]
            assert mock_set.mock_calls == [call(today.isoformat())]

    def test_skips_inactive_rule(self):
        today = date.today()

        inactive_rule = MagicMock()
        inactive_rule.is_active = False
        inactive_rule.weekly_schedule = {"monday": []}
        inactive_rule.effective_start = today
        inactive_rule.provider_id = "p3"

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=""), \
             patch(f"{CR_MODULE}.get_all_rules", return_value=[inactive_rule]), \
             patch(f"{CR_MODULE}.sync_provider_availability") as mock_sync, \
             patch(f"{CR_MODULE}.set_last_sync_date"):

            result = _daily_resync()

            assert mock_sync.mock_calls == []
            assert result == []

    def test_skips_rule_without_weekly_schedule(self):
        today = date.today()

        rule_no_schedule = MagicMock()
        rule_no_schedule.is_active = True
        rule_no_schedule.weekly_schedule = {}
        rule_no_schedule.effective_start = today
        rule_no_schedule.provider_id = "p4"

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=""), \
             patch(f"{CR_MODULE}.get_all_rules", return_value=[rule_no_schedule]), \
             patch(f"{CR_MODULE}.sync_provider_availability") as mock_sync, \
             patch(f"{CR_MODULE}.set_last_sync_date"):

            result = _daily_resync()

            assert mock_sync.mock_calls == []
            assert result == []

    def test_deduplicates_providers(self):
        """When multiple rules match for the same provider, only sync once."""
        today = date.today()
        yesterday = today - timedelta(days=1)

        rule_a = MagicMock()
        rule_a.is_active = True
        rule_a.weekly_schedule = {"monday": []}
        rule_a.effective_start = today
        rule_a.effective_end = None
        rule_a.provider_id = "p1"

        rule_b = MagicMock()
        rule_b.is_active = True
        rule_b.weekly_schedule = {"tuesday": []}
        rule_b.effective_start = None
        rule_b.effective_end = yesterday
        rule_b.provider_id = "p1"

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=""), \
             patch(f"{CR_MODULE}.get_all_rules", return_value=[rule_a, rule_b]), \
             patch(f"{CR_MODULE}.get_schedulable_provider_ids", return_value={"p1"}), \
             patch(f"{CR_MODULE}.sync_provider_availability", return_value=[]) as mock_sync, \
             patch(f"{CR_MODULE}.set_last_sync_date"):

            result = _daily_resync()

            # Only one call despite two matching rules for same provider
            assert mock_sync.mock_calls == [call("p1", schedulable_ids={"p1"})]

    def test_exception_is_caught(self):
        """An exception in get_all_rules should be caught and return empty."""
        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=""), \
             patch(f"{CR_MODULE}.get_all_rules", side_effect=RuntimeError("boom")):

            result = _daily_resync()

            assert result == []


class TestRefreshLeadTimeBlocks:
    """Test _refresh_lead_time_blocks."""

    def test_calls_build_for_active_rules_with_lead_time(self):
        rule_with_lead = MagicMock()
        rule_with_lead.is_active = True
        rule_with_lead.booking_interval.min_lead_hours = 24

        rule_no_lead = MagicMock()
        rule_no_lead.is_active = True
        rule_no_lead.booking_interval.min_lead_hours = 0

        rule_inactive = MagicMock()
        rule_inactive.is_active = False
        rule_inactive.booking_interval.min_lead_hours = 48

        lead_effect = MagicMock()

        with patch(f"{CR_MODULE}.get_all_rules", return_value=[rule_with_lead, rule_no_lead, rule_inactive]) as mock_rules, \
             patch(f"{CR_MODULE}.build_provider_lead_time_effects", return_value=[lead_effect]) as mock_build:

            result = _refresh_lead_time_blocks()

            assert mock_rules.mock_calls == [call()]
            assert mock_build.mock_calls == [call(rule_with_lead.provider_id, [rule_with_lead])]
            assert result == [lead_effect]

    def test_no_rules(self):
        with patch(f"{CR_MODULE}.get_all_rules", return_value=[]), \
             patch(f"{CR_MODULE}.build_provider_lead_time_effects") as mock_build:

            result = _refresh_lead_time_blocks()

            assert mock_build.mock_calls == []
            assert result == []

    def test_exception_is_caught(self):
        with patch(f"{CR_MODULE}.get_all_rules", side_effect=RuntimeError("boom")):

            result = _refresh_lead_time_blocks()

            assert result == []


class TestEnsureProviderCalendars:
    """Test _ensure_provider_calendars."""

    def _mock_existing(self, mock_cal, existing_keys):
        """Existing Clinic calendars, one per staff key, found by description."""
        mock_cal.filter.return_value.values_list.return_value = [
            (f"cal-{k}", f"Someone: Clinic", k) for k in existing_keys
        ]

    def test_creates_calendar_for_provider_missing_one(self):
        staff = MagicMock()
        staff.id = "staff-uuid-1"
        staff.first_name = "Alice"
        staff.last_name = "Smith"

        with patch(f"{CR_MODULE}.get_schedulable_staff", return_value=[staff]) as mock_sched, \
             patch("provider_availability.engine.admin_calendar.CalendarModel.objects") as mock_cal:
            self._mock_existing(mock_cal, [])  # no existing calendars

            result = _ensure_provider_calendars()

            assert mock_sched.mock_calls == [call()]
            # single bulk lookup, not one query per provider
            assert mock_cal.filter.call_count == 1
            assert mock_cal.filter.return_value.values_list.mock_calls == [call("id", "title", "description")]
            assert len(result) == 1

    def test_skips_provider_with_existing_calendar(self):
        staff = MagicMock()
        staff.id = "staff-uuid-2"

        with patch(f"{CR_MODULE}.get_schedulable_staff", return_value=[staff]), \
             patch("provider_availability.engine.admin_calendar.CalendarModel.objects") as mock_cal:
            self._mock_existing(mock_cal, ["staff-uuid-2"])  # already has one

            result = _ensure_provider_calendars()

            assert result == []

    def test_handles_multiple_providers(self):
        staff_a = MagicMock()
        staff_a.id = "staff-a"
        staff_a.first_name = "Alice"
        staff_a.last_name = "A"

        staff_b = MagicMock()
        staff_b.id = "staff-b"
        staff_b.first_name = "Bob"
        staff_b.last_name = "B"

        with patch(f"{CR_MODULE}.get_schedulable_staff", return_value=[staff_a, staff_b]), \
             patch("provider_availability.engine.admin_calendar.CalendarModel.objects") as mock_cal:
            # staff_a has no calendar, staff_b has one
            self._mock_existing(mock_cal, ["staff-b"])

            result = _ensure_provider_calendars()

            # Only staff_a should get a calendar
            assert len(result) == 1

    def test_no_active_providers(self):
        with patch(f"{CR_MODULE}.get_schedulable_staff", return_value=[]), \
             patch("provider_availability.engine.admin_calendar.CalendarModel.objects") as mock_cal:
            self._mock_existing(mock_cal, [])
            result = _ensure_provider_calendars()

            assert result == []

    def test_exception_is_caught(self):
        with patch(f"{CR_MODULE}.get_schedulable_staff", side_effect=RuntimeError("db error")):
            result = _ensure_provider_calendars()

            assert result == []


class TestRefreshHoldBlocks:
    def test_refreshes_active_hold_blocks(self):
        block = MagicMock()
        block.is_active = True
        block.hold_type = "same_day"

        with patch(f"{CR_MODULE}.get_all_recurring_blocks", return_value=[block]), \
             patch(f"{CR_MODULE}.build_provider_hold_refresh_effects", return_value=[MagicMock()]) as mock_build:
            result = _refresh_hold_blocks()

            mock_build.assert_called_once_with(block.provider_id, [block])
            assert len(result) == 1

    def test_skips_inactive_blocks(self):
        block = MagicMock()
        block.is_active = False
        block.hold_type = "same_day"

        with patch(f"{CR_MODULE}.get_all_recurring_blocks", return_value=[block]), \
             patch(f"{CR_MODULE}.build_provider_hold_refresh_effects") as mock_build:
            result = _refresh_hold_blocks()

            mock_build.assert_not_called()
            assert result == []

    def test_skips_blocks_with_no_hold(self):
        block = MagicMock()
        block.is_active = True
        block.hold_type = "none"

        with patch(f"{CR_MODULE}.get_all_recurring_blocks", return_value=[block]), \
             patch(f"{CR_MODULE}.build_provider_hold_refresh_effects") as mock_build:
            result = _refresh_hold_blocks()

            mock_build.assert_not_called()
            assert result == []


class TestScheduleLookupFailure:
    def test_a_failed_lookup_still_runs_the_other_refreshes(self):
        handler = CacheRefreshTask(MagicMock())
        lead_effect = MagicMock()

        with patch(f"{CR_MODULE}.get_last_sync_date", return_value=date.today().isoformat()), \
             patch(f"{CR_MODULE}.get_schedulable_staff", side_effect=RuntimeError("db down")), \
             patch(f"{CR_MODULE}._ensure_provider_calendars") as mock_cal, \
             patch(f"{CR_MODULE}._reconcile_if_schedulable_changed") as mock_rec, \
             patch(f"{CR_MODULE}._daily_resync", return_value=[]) as mock_resync, \
             patch(f"{CR_MODULE}._refresh_lead_time_blocks", return_value=[lead_effect]):

            result = handler.execute()

            assert result == [lead_effect]
            assert mock_resync.mock_calls == [call()]
            assert mock_cal.mock_calls == []
            assert mock_rec.mock_calls == []


class TestReconcileWhenSchedulableChanges:
    """Who is bookable can change outside the plugin (a role edit, an
    activation, the Provider role type fallback switching). Availability is
    rebuilt when it does, and left alone when it does not."""

    def test_first_tick_only_records_the_set(self):
        with patch(f"{CR_MODULE}.get_seen_schedulable_ids", return_value=None), \
             patch(f"{CR_MODULE}.set_seen_schedulable_ids") as mock_set, \
             patch("provider_availability.api.availability_api._reconcile_availability_to_roles") as mock_rec:
            assert _reconcile_if_schedulable_changed({"b", "a"}) == []
            assert mock_set.mock_calls == [call(["a", "b"])]
            assert mock_rec.mock_calls == []

    def test_unchanged_set_does_nothing(self):
        with patch(f"{CR_MODULE}.get_seen_schedulable_ids", return_value=["a", "b"]), \
             patch("provider_availability.api.availability_api._reconcile_availability_to_roles") as mock_rec:
            assert _reconcile_if_schedulable_changed({"a", "b"}) == []
            assert mock_rec.mock_calls == []

    def test_changed_set_rebuilds_only_who_changed(self):
        """"b" became bookable and "c" stopped; "a" is unchanged and is not re-synced."""
        with patch(f"{CR_MODULE}.get_seen_schedulable_ids", return_value=["a", "c"]), \
             patch("provider_availability.api.availability_api._reconcile_availability_to_roles",
                   return_value=["sync"]) as mock_rec:
            assert _reconcile_if_schedulable_changed({"a", "b"}) == ["sync"]
            assert mock_rec.mock_calls == [call(only={"b", "c"})]



class TestJobFailuresAreIsolatedAndFindable:
    def test_one_providers_lead_time_failure_does_not_stop_the_others(self):
        a, b = MagicMock(provider_id="p-bad"), MagicMock(provider_id="p-ok")
        for r in (a, b):
            r.is_active = True
            r.booking_interval.min_lead_hours = 4

        def build(pid, rules):
            if pid == "p-bad":
                raise ValueError("bad data")
            return ["lead-ok"]

        with patch(f"{CR_MODULE}.get_all_rules", return_value=[a, b]), \
             patch(f"{CR_MODULE}.build_provider_lead_time_effects", side_effect=build), \
             patch("provider_availability.engine.job_errors.log") as mock_log:
            assert _refresh_lead_time_blocks() == ["lead-ok"]
        assert mock_log.exception.mock_calls == [call("PA_JOB_FAILED %s %s", "lead_time", "p-bad")]

    def test_one_providers_hold_failure_does_not_stop_the_others(self):
        bad, ok = MagicMock(provider_id="p-bad"), MagicMock(provider_id="p-ok")
        for b in (bad, ok):
            b.is_active = True
            b.hold_type = "same_day"

        def build(pid, blocks):
            if pid == "p-bad":
                raise ValueError("bad data")
            return ["hold-ok"]

        with patch(f"{CR_MODULE}.get_all_recurring_blocks", return_value=[bad, ok]), \
             patch(f"{CR_MODULE}.build_provider_hold_refresh_effects", side_effect=build), \
             patch("provider_availability.engine.job_errors.log") as mock_log:
            assert _refresh_hold_blocks() == ["hold-ok"]
        assert mock_log.exception.mock_calls == [call("PA_JOB_FAILED %s %s", "hold_refresh", "p-bad")]

    def test_step_wide_failure_names_all(self):
        with patch(f"{CR_MODULE}.get_all_rules", side_effect=RuntimeError("cache down")), \
             patch("provider_availability.engine.job_errors.log") as mock_log:
            assert _refresh_lead_time_blocks() == []
        assert mock_log.exception.mock_calls == [call("PA_JOB_FAILED %s %s", "lead_time", "all")]


class TestLeadTimeOnlyForBookableProviders:
    def _rule(self, pid):
        r = MagicMock(provider_id=pid)
        r.is_active = True
        r.booking_interval.min_lead_hours = 4
        return r

    def test_providers_no_longer_bookable_are_skipped(self):
        bookable, gone = self._rule("p-in"), self._rule("p-out")
        with patch(f"{CR_MODULE}.get_all_rules", return_value=[bookable, gone]), \
             patch(f"{CR_MODULE}.build_provider_lead_time_effects", return_value=["lt"]) as mock_build:
            assert _refresh_lead_time_blocks({"p-in"}) == ["lt"]
        assert mock_build.mock_calls == [call("p-in", [bookable])]

    def test_failed_or_empty_lookup_refreshes_everyone(self):
        a, b = self._rule("p1"), self._rule("p2")
        lookups: list[set[str] | None] = [None, set()]
        for ids in lookups:
            with patch(f"{CR_MODULE}.get_all_rules", return_value=[a, b]), \
                 patch(f"{CR_MODULE}.build_provider_lead_time_effects", return_value=[]) as mock_build:
                _refresh_lead_time_blocks(ids)
            assert [c.args[0] for c in mock_build.mock_calls] == ["p1", "p2"]

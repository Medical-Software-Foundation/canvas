"""Tests for provider_availability.engine.overlap."""

import datetime as dt
from datetime import date, time
from unittest.mock import MagicMock, call, patch

from provider_availability.engine.models import ProviderAvailabilityRule, TimeWindow
from provider_availability.engine.overlap import _date_ranges_overlap, check_rule_overlap


# ── _date_ranges_overlap ──────────────────────────────────────────────


class TestDateRangesOverlap:
    def test_both_unbounded(self):
        assert _date_ranges_overlap(None, None, None, None) is True

    def test_a_unbounded_b_bounded(self):
        assert _date_ranges_overlap(
            None, None, date(2026, 1, 1), date(2026, 12, 31)
        ) is True

    def test_non_overlapping_a_before_b(self):
        assert _date_ranges_overlap(
            date(2026, 1, 1), date(2026, 3, 31),
            date(2026, 4, 1), date(2026, 6, 30),
        ) is False

    def test_non_overlapping_b_before_a(self):
        assert _date_ranges_overlap(
            date(2026, 4, 1), date(2026, 6, 30),
            date(2026, 1, 1), date(2026, 3, 31),
        ) is False

    def test_overlapping(self):
        assert _date_ranges_overlap(
            date(2026, 1, 1), date(2026, 6, 30),
            date(2026, 3, 1), date(2026, 12, 31),
        ) is True

    def test_adjacent_dates_no_overlap(self):
        # March 31 < April 1 → no overlap
        assert _date_ranges_overlap(
            date(2026, 1, 1), date(2026, 3, 31),
            date(2026, 4, 1), date(2026, 6, 30),
        ) is False

    def test_same_end_and_start_overlaps(self):
        # March 31 end == March 31 start → overlap (not strictly less than)
        assert _date_ranges_overlap(
            date(2026, 1, 1), date(2026, 3, 31),
            date(2026, 3, 31), date(2026, 6, 30),
        ) is True

    def test_a_end_unbounded(self):
        assert _date_ranges_overlap(
            date(2026, 1, 1), None,
            date(2026, 3, 1), date(2026, 6, 30),
        ) is True

    def test_b_start_unbounded(self):
        assert _date_ranges_overlap(
            date(2026, 1, 1), date(2026, 6, 30),
            None, date(2026, 12, 31),
        ) is True


# ── check_rule_overlap ────────────────────────────────────────────────


class TestCheckRuleOverlap:
    def _make_rule(self, rule_id="r1", provider_id="p1", schedule=None, is_active=True,
                   eff_start=None, eff_end=None):
        if schedule is None:
            schedule = {"monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))]}
        return ProviderAvailabilityRule(
            id=rule_id,
            provider_id=provider_id,
            weekly_schedule=schedule,
            is_active=is_active,
            effective_start=eff_start,
            effective_end=eff_end,
        )

    def test_no_existing_rules(self):
        new_rule = self._make_rule("new")
        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = []

            result = check_rule_overlap(new_rule)

            assert mock_get.mock_calls == [call("p1")]
            assert result is None

    def test_overlapping_time_windows(self):
        existing = self._make_rule("existing", schedule={
            "monday": [TimeWindow(start=dt.time(10, 0), end=dt.time(14, 0))],
        })
        new_rule = self._make_rule("new", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })

        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = [existing]

            result = check_rule_overlap(new_rule)

            assert mock_get.mock_calls == [call("p1")]
            assert result is not None
            assert result == "Overlaps existing availability on Mon: 9:00 AM \u2013 12:00 PM conflicts with 10:00 AM \u2013 2:00 PM."

    def test_non_overlapping_time_windows(self):
        existing = self._make_rule("existing", schedule={
            "monday": [TimeWindow(start=dt.time(13, 0), end=dt.time(17, 0))],
        })
        new_rule = self._make_rule("new", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })

        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = [existing]

            result = check_rule_overlap(new_rule)

            assert mock_get.mock_calls == [call("p1")]
            assert result is None

    def test_different_days_no_overlap(self):
        existing = self._make_rule("existing", schedule={
            "tuesday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })
        new_rule = self._make_rule("new", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })

        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = [existing]

            result = check_rule_overlap(new_rule)

            assert mock_get.mock_calls == [call("p1")]
            assert result is None

    def test_excluded_rule_id(self):
        existing = self._make_rule("same-rule", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })
        new_rule = self._make_rule("same-rule", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })

        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = [existing]

            result = check_rule_overlap(new_rule, exclude_rule_id="same-rule")

            assert mock_get.mock_calls == [call("p1")]
            assert result is None

    def test_inactive_rule_skipped(self):
        existing = self._make_rule("existing", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        }, is_active=False)
        new_rule = self._make_rule("new", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        })

        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = [existing]

            result = check_rule_overlap(new_rule)

            assert mock_get.mock_calls == [call("p1")]
            assert result is None

    def test_non_overlapping_date_ranges(self):
        existing = self._make_rule("existing", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        }, eff_start=date(2026, 1, 1), eff_end=date(2026, 3, 31))
        new_rule = self._make_rule("new", schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
        }, eff_start=date(2026, 4, 1), eff_end=date(2026, 6, 30))

        with patch("provider_availability.engine.overlap.get_rules_for_provider") as mock_get:
            mock_get.return_value = [existing]

            result = check_rule_overlap(new_rule)

            assert mock_get.mock_calls == [call("p1")]
            assert result is None


# ── date overrides against other rules ─────────────────────────────────


def _rule(rule_id, start, end, overrides=None):
    return ProviderAvailabilityRule(
        id=rule_id, provider_id="p1", is_active=True,
        weekly_schedule={"monday": [TimeWindow(start=time(start), end=time(end))]},
        date_overrides=overrides or [],
    )


class TestOverrideOverlap:
    MONDAY = date(2026, 12, 7)

    def test_override_stretching_into_another_rule_is_rejected(self):
        from provider_availability.engine.models import DateOverride
        from provider_availability.engine.overlap import check_override_overlap

        morning, afternoon = _rule("am", 9, 12), _rule("pm", 13, 17)
        stretch = DateOverride(date=self.MONDAY, time_windows=[TimeWindow(start=time(9), end=time(17))])
        msg = check_override_overlap(morning, stretch, existing_rules=[morning, afternoon])
        assert msg and "Mon, Dec 7, 2026" in msg and "1:00 PM \u2013 5:00 PM" in msg

    def test_override_inside_its_own_hours_is_fine(self):
        from provider_availability.engine.models import DateOverride
        from provider_availability.engine.overlap import check_override_overlap

        morning, afternoon = _rule("am", 9, 12), _rule("pm", 13, 17)
        shorter = DateOverride(date=self.MONDAY, time_windows=[TimeWindow(start=time(9), end=time(11))])
        assert check_override_overlap(morning, shorter, existing_rules=[morning, afternoon]) is None

    def test_other_rule_closed_that_day_is_fine(self):
        from provider_availability.engine.models import DateOverride
        from provider_availability.engine.overlap import check_override_overlap

        closed = DateOverride(date=self.MONDAY, is_closed=True, time_windows=[])
        morning, afternoon = _rule("am", 9, 12), _rule("pm", 13, 17, overrides=[closed])
        stretch = DateOverride(date=self.MONDAY, time_windows=[TimeWindow(start=time(9), end=time(17))])
        assert check_override_overlap(morning, stretch, existing_rules=[morning, afternoon]) is None

    def test_rule_edit_into_another_rules_override_day_is_rejected(self):
        """The afternoon rule's one-day override reaches 11:00; a new 10-12 morning rule hits it."""
        from provider_availability.engine.models import DateOverride

        early = DateOverride(date=self.MONDAY, time_windows=[TimeWindow(start=time(11), end=time(17))])
        afternoon = _rule("pm", 13, 17, overrides=[early])
        new_morning = _rule("am", 10, 12)
        msg = check_rule_overlap(new_morning, existing_rules=[afternoon])
        assert msg and "Mon, Dec 7, 2026" in msg

    def test_overrides_stopped_in_settings_no_longer_block_a_rule(self):
        """Overrides turned off with "stop": the afternoon rule keeps 1-5 PM, so 10-12 fits."""
        from provider_availability.engine import settings
        from provider_availability.engine.models import DateOverride

        settings.set_feature("overrides", False, keep_existing_overrides=False)
        early = DateOverride(date=self.MONDAY, time_windows=[TimeWindow(start=time(11), end=time(17))])
        afternoon = _rule("pm", 13, 17, overrides=[early])
        assert check_rule_overlap(_rule("am", 10, 12), existing_rules=[afternoon]) is None

    def test_overrides_kept_in_settings_still_block_a_rule(self):
        from provider_availability.engine import settings
        from provider_availability.engine.models import DateOverride

        settings.set_feature("overrides", False, keep_existing_overrides=True)
        early = DateOverride(date=self.MONDAY, time_windows=[TimeWindow(start=time(11), end=time(17))])
        afternoon = _rule("pm", 13, 17, overrides=[early])
        assert check_rule_overlap(_rule("am", 10, 12), existing_rules=[afternoon])



class TestEveryWeekdayIsChecked:
    """Every weekday two rules share is checked and named, not only the first shared date."""

    def _rule(self, rid, days, start, end, **kw):
        from datetime import date, time
        windows = {d: [TimeWindow(start=time(*start), end=time(*end))] for d in days}
        return ProviderAvailabilityRule(id=rid, provider_id="p1", weekly_schedule=windows,
                                        effective_start=kw.pop("effective_start", date(2026, 11, 11)), **kw)

    def test_all_clashing_days_are_named(self):
        from provider_availability.engine import settings

        settings.set_feature("facility_rounds", True)
        saved = self._rule("saved", ["monday", "wednesday", "friday", "saturday", "sunday"], (9, 0), (17, 0),
                           facility_id="fac-1", facility_name="Juniper Ridge Care")
        new = self._rule("new", ["monday", "wednesday", "friday", "saturday", "sunday"], (9, 0), (17, 0))
        assert check_rule_overlap(new, existing_rules=[saved]) == (
            "Overlaps the facility round at Juniper Ridge Care on Mon, Wed, Fri, Sat, Sun: "
            "9:00 AM \u2013 5:00 PM conflicts with 9:00 AM \u2013 5:00 PM."
        )

    def test_rounds_removed_by_the_switch_still_block_and_say_hidden(self):
        from provider_availability.engine import settings
        from provider_availability.engine.overlap import check_override_overlap
        from provider_availability.engine.models import DateOverride

        settings.set_feature("facility_rounds", True)
        settings.set_feature("facility_rounds", False, keep_existing_overrides=False)
        saved = self._rule("saved", ["monday"], (9, 0), (17, 0), facility_id="fac-1", facility_name="Juniper Ridge Care")
        new = self._rule("new", ["monday"], (9, 0), (17, 0))
        assert check_rule_overlap(new, existing_rules=[saved]) == (
            "Overlaps the facility round at Juniper Ridge Care, hidden while Facility rounds are off in Settings, "
            "on Mon: 9:00 AM \u2013 5:00 PM conflicts with 9:00 AM \u2013 5:00 PM."
        )
        # 2026-11-16 is a Monday.
        ovr = DateOverride(date=date(2026, 11, 16), time_windows=[TimeWindow(start=time(9, 0), end=time(12, 0))])
        message = check_override_overlap(new, ovr, existing_rules=[saved])
        assert message is not None
        assert "hidden while Facility rounds are off" in message

    def test_kept_rounds_still_block(self):
        from provider_availability.engine import settings

        settings.set_feature("facility_rounds", True)
        settings.set_feature("facility_rounds", False, keep_existing_overrides=True)
        saved = self._rule("saved", ["monday"], (9, 0), (17, 0), facility_id="fac-1", facility_name="Juniper Ridge Care")
        new = self._rule("new", ["monday"], (9, 0), (17, 0))
        assert check_rule_overlap(new, existing_rules=[saved]) is not None

    def test_a_clash_on_a_later_weekday_is_caught(self):
        # The first shared date is a Monday with no clash; Tuesday clashes.
        from datetime import date, time
        saved = ProviderAvailabilityRule(id="saved", provider_id="p1", effective_start=date(2026, 11, 16), weekly_schedule={
            "monday": [TimeWindow(start=time(9, 0), end=time(10, 0))],
            "tuesday": [TimeWindow(start=time(9, 0), end=time(17, 0))],
        })
        new = ProviderAvailabilityRule(id="new", provider_id="p1", effective_start=date(2026, 11, 16), weekly_schedule={
            "monday": [TimeWindow(start=time(13, 0), end=time(14, 0))],
            "tuesday": [TimeWindow(start=time(9, 0), end=time(12, 0))],
        })
        assert check_rule_overlap(new, existing_rules=[saved]) == (
            "Overlaps existing availability on Tue: 9:00 AM \u2013 12:00 PM conflicts with 9:00 AM \u2013 5:00 PM."
        )

    def test_different_hours_per_day_are_listed_per_day(self):
        from datetime import time
        saved = self._rule("saved", ["monday"], (9, 0), (17, 0), reason="Office hours")
        saved.weekly_schedule["tuesday"] = [TimeWindow(start=time(13, 0), end=time(15, 0))]
        new = self._rule("new", ["monday", "tuesday"], (8, 0), (14, 0))
        assert check_rule_overlap(new, existing_rules=[saved]) == (
            "Overlaps availability \u201cOffice hours\u201d on Mon, Tue: Mon 8:00 AM \u2013 2:00 PM conflicts with "
            "9:00 AM \u2013 5:00 PM; Tue 8:00 AM \u2013 2:00 PM conflicts with 1:00 PM \u2013 3:00 PM."
        )

    def test_biweekly_rules_on_alternating_weeks_still_pass(self):
        from datetime import date
        a = self._rule("a", ["monday"], (9, 0), (17, 0), recurrence_interval=2, effective_start=date(2026, 11, 16))
        b = self._rule("b", ["monday"], (9, 0), (17, 0), recurrence_interval=2, effective_start=date(2026, 11, 23))
        assert check_rule_overlap(a, existing_rules=[b]) is None

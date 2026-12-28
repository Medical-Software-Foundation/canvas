"""Tests for provider_availability.engine.legacy_cache."""

from provider_availability.engine.legacy_cache import CACHE_TTL_SECONDS, all_blocks, renew_ttls


def test_renew_ttls_rewrites_every_entry_still_in_the_cache(legacy_cache):
    legacy_cache._store.update(
        {
            "pa:rules:index": ["pa:rules:p1:r1", "pa:rules:p1:gone"],
            "pa:rules:p1:r1": {"id": "r1"},
            "pa:blocks:index": ["pa:blocks:p1:b1"],
            "pa:blocks:p1:b1": {"id": "b1"},
            "pa:recurring_blocks:index": ["pa:recurring_blocks:p1:rb1"],
            "pa:recurring_blocks:p1:rb1": {"id": "rb1"},
            "pa:provider_tz:index": ["p1"],
            "pa:provider_tz:p1": "America/Denver",
            "pa:my_view:index": ["s1"],
            "pa:my_view:s1": ["p1"],
            "pa:installed": "1",
            "pa:synced_version": "events-3",
        }
    )

    assert renew_ttls() == 12

    calls = {c.args[0]: (c.args[1], c.kwargs["timeout_seconds"]) for c in legacy_cache.set.mock_calls}
    assert calls["pa:rules:p1:r1"] == ({"id": "r1"}, CACHE_TTL_SECONDS)
    assert calls["pa:provider_tz:p1"] == ("America/Denver", CACHE_TTL_SECONDS)
    assert calls["pa:my_view:s1"] == (["p1"], CACHE_TTL_SECONDS)
    assert "pa:rules:p1:gone" not in calls
    assert len(calls) == 12


def test_renew_ttls_on_an_empty_cache_writes_nothing(legacy_cache):
    assert renew_ttls() == 0
    legacy_cache.set.assert_not_called()


def test_an_entry_that_is_not_a_dict_is_skipped(legacy_cache):
    legacy_cache._store.update({"pa:blocks:index": ["pa:blocks:p1:b1"], "pa:blocks:p1:b1": "garbage"})
    assert all_blocks() == []

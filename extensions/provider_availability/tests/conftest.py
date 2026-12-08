"""Shared fixtures for provider-availability tests."""

import datetime as dt
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from provider_availability.engine.models import (
    AdminBlock,
    AvailableSlot,
    BookingInterval,
    BufferTime,
    DateOverride,
    ProviderAvailabilityRule,
    RecurringBlock,
    TimeWindow,
)


_PLUGIN_DIR = Path(__file__).resolve().parent.parent / "provider_availability"


def _render_plugin_template(template_name, context=None, **kwargs):
    """Stand-in for the SDK's render_to_string, which needs a running plugin.

    Renders the plugin's real file with a plain Django engine, so the tests
    exercise the same template the plugin serves.
    """
    from django.template.engine import Engine

    engine = Engine(dirs=[str(_PLUGIN_DIR)])
    return engine.render_to_string(str(_PLUGIN_DIR / template_name.lstrip("/")), context=context)


@pytest.fixture(autouse=True)
def _admin_page_renders_from_file():
    with patch("provider_availability.templates.admin_ui.render_to_string", side_effect=_render_plugin_template):
        yield


@pytest.fixture(autouse=True)
def _no_stored_recurring_blocks():
    """Recurring-block resyncs redraw the provider's other blocks from storage,
    which needs a running plugin. Default to none stored; tests that care patch it."""
    with patch("provider_availability.engine.event_sync.get_recurring_blocks_for_provider", return_value=[]), \
         patch("provider_availability.engine.event_sync.get_blocks_for_provider", return_value=[]), \
         patch("provider_availability.engine.event_sync.name_is_shared", return_value=False):
        yield


class QS(list):
    """A list that answers the queryset calls the plugin makes on query results.

    Tests stub ``Model.objects.filter`` with a plain list; code that asks for
    ``.values_list("id", flat=True)`` needs this instead.
    """

    def values_list(self, *fields, flat=False):
        if flat:
            return [getattr(o, fields[0]) for o in self]
        return [tuple(getattr(o, f) for f in fields) for o in self]

    def order_by(self, *fields):
        return self

    def first(self):
        return self[0] if self else None

    def exclude(self, **conditions):
        """Drop rows whose attributes equal every condition (plain field names only)."""
        return QS(o for o in self if not all(getattr(o, k, object()) == v for k, v in conditions.items()))


PROVIDER_ID = "provider-uuid-123"
LOCATION_ID = "location-uuid-456"
VISIT_TYPE_ID = "visit-type-uuid-789"


@pytest.fixture
def mock_cache():
    """A mock plugin cache that behaves like a dict."""
    store: dict[str, object] = {}

    cache = MagicMock()
    cache.get.side_effect = lambda key, default=None: store.get(key, default)
    cache.set.side_effect = lambda key, value, timeout_seconds=None: store.__setitem__(key, value)
    cache.delete.side_effect = lambda key: store.pop(key, None)

    def get_many(keys):
        return {k: store[k] for k in keys if k in store}

    cache.get_many.side_effect = get_many
    cache._store = store
    return cache


@pytest.fixture
def patch_cache(mock_cache):
    """Patch storage._get_cache to return mock_cache."""
    with patch("provider_availability.engine.storage._get_cache", return_value=mock_cache):
        yield mock_cache


@pytest.fixture
def sample_time_window():
    """A 9:00-12:00 time window."""
    return TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))


@pytest.fixture
def sample_rule():
    """A basic availability rule for testing."""
    return ProviderAvailabilityRule(
        id="rule-uuid-001",
        provider_id=PROVIDER_ID,
        location_ids=[LOCATION_ID],
        visit_types=[VISIT_TYPE_ID],
        weekly_schedule={
            "monday": [TimeWindow(start=dt.time(9, 0), end=dt.time(12, 0))],
            "wednesday": [TimeWindow(start=dt.time(13, 0), end=dt.time(17, 0))],
        },
        buffer_minutes=BufferTime(pre=0, post=15),
        booking_interval=BookingInterval(min_lead_hours=24, slot_granularity_minutes=15),
        is_active=True,
    )


@pytest.fixture
def sample_block():
    """A basic admin block for testing."""
    return AdminBlock(
        id="block-uuid-001",
        provider_id=PROVIDER_ID,
        start=datetime(2026, 3, 10, 9, 0),
        end=datetime(2026, 3, 10, 12, 0),
        reason="PTO",
    )


@pytest.fixture
def sample_recurring_block():
    """A basic recurring block for testing."""
    return RecurringBlock(
        id="recurring-block-001",
        provider_id=PROVIDER_ID,
        weekly_schedule={
            "friday": [TimeWindow(start=dt.time(12, 0), end=dt.time(13, 0))],
        },
        reason="Lunch",
        is_active=True,
    )


@pytest.fixture
def mock_event():
    """A mock Canvas SDK event."""
    event = MagicMock()
    event.target.id = "target-uuid-123"
    return event


class FakeCache:
    """In-memory stand-in for the plugin cache, for code that reads settings."""

    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value, timeout_seconds=None):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)

    def get_many(self, keys):
        return {k: self.data[k] for k in keys if k in self.data}


class FakeSavedSettings:
    """In-memory stand-in for SavedSetting.objects. ``queries`` counts filter() calls."""

    def __init__(self):
        self.rows = {}
        self.queries = 0
        self.locks = 0

    def filter(self, key=None, key__in=None):
        self.queries += 1
        keys = [key] if key is not None else list(key__in or [])
        return QS(SimpleNamespace(key=k, value=self.rows[k]) for k in keys if k in self.rows)

    def update_or_create(self, key, defaults):
        self.rows[key] = defaults["value"]
        return SimpleNamespace(key=key, value=defaults["value"]), True

    def get_or_create(self, key, defaults):
        created = key not in self.rows
        if created:
            self.rows[key] = defaults["value"]
        return SimpleNamespace(key=key, value=self.rows[key]), created

    def select_for_update(self):
        self.locks += 1
        return self

    def get(self, key):
        return SimpleNamespace(key=key, value=self.rows[key])


@pytest.fixture(autouse=True)
def saved_settings():
    """The SavedSetting table starts empty. Saves run in a stand-in transaction."""
    table = FakeSavedSettings()
    with patch("provider_availability.engine.storage._saved_settings", return_value=table), \
         patch("provider_availability.engine.storage._atomic", return_value=nullcontext()):
        yield table


@pytest.fixture(autouse=True)
def settings_cache():
    """Practice settings start unsaved: every feature on, defaults at 0, no access config."""
    cache = FakeCache()
    with patch("provider_availability.engine.settings._get_cache", return_value=cache), \
         patch("provider_availability.engine.facilities._get_cache", return_value=cache):
        yield cache


class FakeEvents:
    """A stand-in for Event.objects that applies the filters block deletes use.

    Supports calendar__id__in, is_cancelled, starts_at, starts_at__in, ends_at,
    title, title__in and starts_at__date (Q arguments are ignored), then
    .exclude(title=...) and .values_list(...). ``queries`` counts filter() calls.
    """

    def __init__(self, events):
        self.events = list(events)
        self.queries = 0

    def filter(self, *q, **kw):
        self.queries += 1
        rows = [e for e in self.events if self._match(e, kw)]
        return _FakeEventRows(rows)

    @staticmethod
    def _match(e, kw):
        for key, value in kw.items():
            if key == "calendar__id__in" and e["calendar"] not in value:
                return False
            if key == "is_cancelled" and e.get("is_cancelled", False) != value:
                return False
            if key == "starts_at" and e["starts_at"] != value:
                return False
            if key == "starts_at__in" and e["starts_at"] not in value:
                return False
            if key == "ends_at" and e["ends_at"] != value:
                return False
            if key == "title" and e["title"] != value:
                return False
            if key == "title__in" and e["title"] not in value:
                return False
            if key == "starts_at__date" and e["starts_at"].date() != value:
                return False
        return True


class _FakeEventRows(list):
    def exclude(self, **kw):
        return _FakeEventRows(e for e in self if not all(e.get(k) == v for k, v in kw.items()))

    def values_list(self, *fields, flat=False):
        if flat:
            return [e[fields[0]] for e in self]
        return [tuple(e[f] for f in fields) for e in self]

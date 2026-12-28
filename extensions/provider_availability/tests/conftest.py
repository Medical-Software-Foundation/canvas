"""Shared fixtures for provider-availability tests."""

import datetime as dt
from contextlib import ExitStack
from pathlib import Path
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


PROVIDER_ID = "provider-uuid-123"
LOCATION_ID = "location-uuid-456"
VISIT_TYPE_ID = "visit-type-uuid-789"


# ── In-memory custom data ─────────────────────────────────────────────
#
# The CustomModels have no tables in the test database, so every test gets an
# in-memory manager on each model's ``objects``. It answers the queryset calls
# the plugin makes (exact, ``__in`` and ``__startswith`` filters, upserts,
# deletes, ``values_list``) and enforces each table's unique column.


class _FakeRow:
    def __init__(self, **fields):
        for key, value in fields.items():
            setattr(self, key, value)

    def save(self):
        pass


def _matches(row, lookups):
    for lookup, expected in lookups.items():
        field, _, op = lookup.partition("__")
        value = getattr(row, field, None)
        if op == "in":
            if value not in expected:
                return False
        elif op == "startswith":
            if not str(value).startswith(expected):
                return False
        elif op:
            raise NotImplementedError(f"fake custom data has no '{op}' lookup")
        elif value != expected:
            return False
    return True


class _FakeQuerySet:
    def __init__(self, manager, rows):
        self._manager = manager
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)

    def filter(self, **lookups):
        return _FakeQuerySet(self._manager, [r for r in self._rows if _matches(r, lookups)])

    def first(self):
        return self._rows[0] if self._rows else None

    def count(self):
        return len(self._rows)

    def values_list(self, *fields, flat=False):
        if flat:
            return [getattr(r, fields[0]) for r in self._rows]
        return [tuple(getattr(r, f) for f in fields) for r in self._rows]

    def delete(self):
        for row in self._rows:
            self._manager.rows.remove(row)
        return len(self._rows), {}


class _FakeManager:
    def __init__(self, unique_field, defaults):
        self.unique_field = unique_field
        self.defaults = defaults
        self.rows = []

    def all(self):
        return _FakeQuerySet(self, list(self.rows))

    def filter(self, **lookups):
        return self.all().filter(**lookups)

    def first(self):
        return self.all().first()

    def create(self, **fields):
        if self.unique_field is not None:
            key = fields[self.unique_field]
            if any(getattr(r, self.unique_field) == key for r in self.rows):
                raise ValueError(f"duplicate {self.unique_field}={key!r}")
        row = _FakeRow(**{**self.defaults, **fields})
        self.rows.append(row)
        return row

    def update_or_create(self, defaults=None, **lookups):
        row = self.filter(**lookups).first()
        if row is None:
            return self.create(**lookups, **(defaults or {})), True
        for key, value in (defaults or {}).items():
            setattr(row, key, value)
        return row, False


@pytest.fixture(autouse=True)
def custom_data():
    """Give every CustomModel an in-memory manager. Yields managers by model name."""
    from provider_availability.models import (
        BlockMetadataRecord,
        PluginConfigRecord,
        RecurringBlockMetadataRecord,
        RuleRecord,
        SavedViewRecord,
        SettingRecord,
    )

    managers = {
        RuleRecord: _FakeManager("rule_id", {"group_id": "", "data": {}}),
        BlockMetadataRecord: _FakeManager("block_id", {"group_id": "", "data": {}}),
        RecurringBlockMetadataRecord: _FakeManager("block_id", {"group_id": "", "hold_type": "none", "data": {}}),
        SettingRecord: _FakeManager("key", {"value": None}),
        SavedViewRecord: _FakeManager("staff_id", {"provider_ids": []}),
        PluginConfigRecord: _FakeManager(None, {"data": {}}),
    }
    with ExitStack() as stack:
        for model, manager in managers.items():
            stack.enter_context(patch.object(model, "objects", manager))
        yield {model.__name__: manager for model, manager in managers.items()}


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


@pytest.fixture(autouse=True)
def legacy_cache(mock_cache):
    """Point the migration's read-only cache reader at mock_cache (empty unless a test seeds it)."""
    with patch("provider_availability.engine.legacy_cache._get_cache", return_value=mock_cache):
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

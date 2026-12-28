"""Single-row settings table written by other deployed copies of this plugin.

Those copies share this plugin's namespace and rule and block tables, and keep
their settings in one ``pluginconfigrecord`` row instead of ``settingrecord``
rows. This plugin only reads the row, during the one-time copy in
``engine.migration``.

The ``data`` JSON shape::

    {
        "practice_timezone": "America/Chicago",
        "provider_timezones": {"<provider_id>": "America/Phoenix"},
        "installed": true,
        "last_sync_date": "2026-12-20",
        "migration_complete": true,
    }
"""

from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import JSONField


class PluginConfigRecord(CustomModel):
    """Settings row in the other copies' layout."""

    data = JSONField(default=dict)

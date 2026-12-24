"""Stored row for one plugin setting.

One row per setting, so writers of different settings (the admin UI, the
cron task, the install handler) never overwrite each other. Per-provider
timezones are one row each, keyed ``provider_timezone:<provider_id>``.
"""

from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import JSONField, TextField, UniqueConstraint


class SettingRecord(CustomModel):
    """One named plugin setting holding a JSON value."""

    key: TextField[str, str] = TextField()
    value = JSONField(null=True)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["key"], name="uq_pa_setting_key"),
        ]

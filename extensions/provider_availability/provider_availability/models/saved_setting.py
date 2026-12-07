from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import JSONField, TextField, UniqueConstraint


class SavedSetting(CustomModel):
    """One practice-wide setting, by its cache key (``pa:access``, ``pa:features``...)."""

    key: TextField[str, str] = TextField()
    value = JSONField(default=dict)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["key"], name="pa_saved_setting_key"),
        ]

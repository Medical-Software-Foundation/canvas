"""Stored row for one recurring block.

``data`` holds the full ``RecurringBlock.to_dict()`` payload. ``block_id``,
``provider_id``, ``group_id`` and ``hold_type`` are copied into columns for
indexed lookups.
"""

from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import Index, JSONField, TextField, UniqueConstraint


class RecurringBlockMetadataRecord(CustomModel):
    """One recurring block, keyed by its plugin-generated UUID."""

    block_id: TextField[str, str] = TextField()
    provider_id: TextField[str, str] = TextField()
    group_id: TextField[str, str] = TextField(default="")
    hold_type: TextField[str, str] = TextField(default="none")
    data = JSONField(default=dict)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["block_id"], name="uq_pa_recurring_block_id"),
        ]
        indexes = [
            Index(fields=["provider_id"]),
            Index(fields=["group_id"]),
        ]

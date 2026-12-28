"""Stored row for one one-off admin block.

``data`` holds the full ``AdminBlock.to_dict()`` payload. ``block_id``,
``provider_id`` and ``group_id`` are copied into columns for indexed lookups.
The blocks of one multi-date batch share a ``group_id``.
"""

from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import Index, JSONField, TextField, UniqueConstraint


class BlockMetadataRecord(CustomModel):
    """One admin block, keyed by its plugin-generated UUID."""

    block_id: TextField[str, str] = TextField()
    provider_id: TextField[str, str] = TextField()
    group_id: TextField[str, str] = TextField(default="")
    data = JSONField(default=dict)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["block_id"], name="uq_pa_block_id"),
        ]
        indexes = [
            Index(fields=["provider_id"]),
            Index(fields=["group_id"]),
        ]

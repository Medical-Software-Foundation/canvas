"""Stored row for one availability rule.

``data`` holds the full ``ProviderAvailabilityRule.to_dict()`` payload. ``rule_id``,
``provider_id`` and ``group_id`` are copied into columns for indexed lookups.
"""

from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import Index, JSONField, TextField, UniqueConstraint


class RuleRecord(CustomModel):
    """One availability rule, keyed by its plugin-generated UUID."""

    rule_id: TextField[str, str] = TextField()
    provider_id: TextField[str, str] = TextField()
    group_id: TextField[str, str] = TextField(default="")
    data = JSONField(default=dict)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["rule_id"], name="uq_pa_rule_id"),
        ]
        indexes = [
            Index(fields=["provider_id"]),
            Index(fields=["group_id"]),
        ]

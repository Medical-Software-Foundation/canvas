"""Stored row for one staff member's saved admin view.

The providers a staff member chose to see by default in the admin UI. One row
per staff member, so two people managing different providers never overwrite
each other.
"""

from __future__ import annotations

from canvas_sdk.v1.data.base import CustomModel
from django.db.models import JSONField, TextField, UniqueConstraint


class SavedViewRecord(CustomModel):
    """The provider ids one staff member sees by default."""

    staff_id: TextField[str, str] = TextField()
    provider_ids = JSONField(default=list)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["staff_id"], name="uq_pa_saved_view_staff_id"),
        ]

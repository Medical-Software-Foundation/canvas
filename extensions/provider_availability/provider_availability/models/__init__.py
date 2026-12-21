"""Custom-data tables holding the plugin's rules, blocks and settings.

The tables live in the ``canvas__provider_availability`` namespace. The rule
and block tables use the same names and columns as other deployed copies of
this plugin, so an instance can move between copies without moving its data.
"""

from provider_availability.models.block_record import BlockMetadataRecord
from provider_availability.models.recurring_block_record import RecurringBlockMetadataRecord
from provider_availability.models.rule_record import RuleRecord
from provider_availability.models.saved_view_record import SavedViewRecord
from provider_availability.models.setting_record import SettingRecord

__all__ = [
    "BlockMetadataRecord",
    "RecurringBlockMetadataRecord",
    "RuleRecord",
    "SavedViewRecord",
    "SettingRecord",
]

"""Custom-data tables holding the plugin's rules, blocks and settings.

The tables live in the ``canvas__provider_availability`` namespace. Other
copies of this plugin that keep their data in this namespace use the same rule
and block tables, and keep their settings in ``PluginConfigRecord``. An
instance on one of those copies moves to this one without moving data: the
one-time copy in ``engine.migration`` reads that settings row. A copy with its
own namespace, such as ``canvas__provider_availability_include_nonproviders``,
keeps its data where this plugin cannot read it.
"""

from provider_availability.models.block_record import BlockMetadataRecord
from provider_availability.models.plugin_config_record import PluginConfigRecord
from provider_availability.models.recurring_block_record import RecurringBlockMetadataRecord
from provider_availability.models.rule_record import RuleRecord
from provider_availability.models.saved_view_record import SavedViewRecord
from provider_availability.models.setting_record import SettingRecord

__all__ = [
    "BlockMetadataRecord",
    "PluginConfigRecord",
    "RecurringBlockMetadataRecord",
    "RuleRecord",
    "SavedViewRecord",
    "SettingRecord",
]

"""Keep settings saved before 0.28.0 in the SavedSetting table."""

from __future__ import annotations

from canvas_sdk.effects import Effect
from canvas_sdk.events import EventType
from canvas_sdk.protocols import BaseProtocol
from logger import log

from provider_availability.engine.storage import copy_settings_to_table


class CopySettingsOnInstall(BaseProtocol):
    """On install or update, copy settings held only in the cache to the table.

    Its own handler, so a failure is raised to the logs without stopping
    OnPluginInstalled's calendar setup. It writes the plugin's own custom data
    table directly: custom data tables have no effect to write through.
    """

    RESPONDS_TO = [
        EventType.Name(EventType.PLUGIN_CREATED),
        EventType.Name(EventType.PLUGIN_UPDATED),
    ]

    def compute(self) -> list[Effect]:
        copied = copy_settings_to_table()
        log.info("CopySettingsOnInstall: copied %d settings to the table", copied)
        return []

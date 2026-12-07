"""Tables kept in the instance database (Canvas custom data).

Everything else the plugin saves lives in the plugin cache, which deletes any key
not renewed within 14 days. Settings live here too so a practice's admins,
access levels and feature switches are never lost that way.
"""

from provider_availability.models.saved_setting import SavedSetting

__all__ = ["SavedSetting"]

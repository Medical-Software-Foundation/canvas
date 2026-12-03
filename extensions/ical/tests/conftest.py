"""Shared test setup for the ical plugin."""

import sys
from pathlib import Path

# Put the plugin container directory on sys.path so `import ical` resolves
# regardless of the cwd pytest was invoked from.
_CONTAINER_DIR = Path(__file__).resolve().parent.parent
if str(_CONTAINER_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTAINER_DIR))

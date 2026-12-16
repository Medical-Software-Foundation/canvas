"""Mock LLM replies for testing visit-summaries flows without API keys.

These stand in for the JSON a real model returns, so mock mode runs the same
extraction and rendering code as a real provider. Empty values make the renderer
show the extracted chart data as is.
"""
from __future__ import annotations

from typing import Any

MOCK_LLM_REPLIES: dict[str, dict[str, Any]] = {
    "previous_visit": {"chief_complaint": "", "diagnoses": [], "plan_items": []},
    "since_last_visit": {
        "lab_interpretation": "Sample text. A real provider describes notable lab trends here.",
    },
    "avs": {
        "discussion": "Sample text. A real provider explains the visit in plain language here.",
        "medications": [],
        "next_steps": [],
        "warning_signs": ["Sample text. A real provider lists warning signs here."],
    },
}

MOCK_DISCLAIMER = (
    '<p style="margin-top:16px;font-size:11px;color:#9ca3af;font-style:italic;">'
    "Mock data. Set LLM_PROVIDER to a real provider for AI-generated summaries.</p>"
)

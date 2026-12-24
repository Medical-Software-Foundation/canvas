"""Checks on CANVAS_MANIFEST.json that the sandbox validator does not make."""

import json
from pathlib import Path

MANIFEST = json.loads((Path(__file__).parent.parent / "provider_availability" / "CANVAS_MANIFEST.json").read_text())


def test_every_secret_has_a_variables_entry():
    # The settings UI masks a secret only when its variables entry says so.
    assert {v["name"] for v in MANIFEST["variables"]} == set(MANIFEST["secrets"])


def test_namespace_access_key_is_masked():
    sensitive = {v["name"]: v["sensitive"] for v in MANIFEST["variables"]}
    assert sensitive["namespace_read_write_access_key"] is True


def test_custom_data_namespace_matches_the_other_deployed_copy():
    assert MANIFEST["custom_data"] == {"namespace": "canvas__provider_availability", "access": "read_write"}

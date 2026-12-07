"""Tests for provider_availability.api.csv_import_api."""

from __future__ import annotations

import json
from http import HTTPStatus
from unittest.mock import DEFAULT, MagicMock, call, patch

from provider_availability.api.csv_import_api import CSVImportAPI
from provider_availability.engine.access import CANVAS_SUPPORT_KEY
from provider_availability.engine.models import ProviderAvailabilityRule

CSV_MODULE = "provider_availability.api.csv_import_api"

HEADER = (
    "type,staff_key,location,visit_type,day,start,end,all_day,date,reason,"
    "hold_type,buffer_pre,buffer_post,min_lead_hours,slot_minutes,"
    "recurrence_frequency,recurrence_interval,effective_start,effective_end,group_key"
)

STAFF_IDS = {"1234567890"}
LOCATIONS = [{"id": "loc-1", "name": "Main Clinic"}]
VISIT_TYPES = [{"id": "vt-1", "name": "New Patient"}]


def _parse(response) -> tuple[dict, int]:
    body = json.loads(getattr(response, "content"))
    return body, response.status_code


def _handler(json_body: dict | None = None, secrets: dict | None = None) -> CSVImportAPI:
    handler = CSVImportAPI(MagicMock())
    handler.request = MagicMock()
    # Import is admin-only; Canvas Support is an admin before any are saved.
    handler.request.headers = {"canvas-logged-in-user-id": CANVAS_SUPPORT_KEY}
    handler.request.json.return_value = json_body or {}
    handler.secrets = secrets or {}
    return handler


def _file_part(content: str) -> MagicMock:
    fp = MagicMock()
    fp.is_file.return_value = True
    fp.content = content.encode("utf-8")
    return fp


def _set_upload(handler: CSVImportAPI, content: str | None) -> None:
    form = {"file": _file_part(content)} if content is not None else {}
    handler.request.form_data.return_value = form


def _patch_lookups():
    return patch.multiple(
        CSV_MODULE,
        get_active_staff_ids=MagicMock(return_value=STAFF_IDS),
        get_active_locations=MagicMock(return_value=LOCATIONS),
        get_scheduleable_visit_types=MagicMock(return_value=VISIT_TYPES),
        get_all_rules=MagicMock(return_value=[]),
    )


# -- template ----------------------------------------------------------------


def test_download_template_returns_csv():
    handler = _handler()
    result = handler.download_template()
    resp = result[0]
    assert resp.status_code == HTTPStatus.OK
    assert resp.headers["Content-Type"] == "text/csv"
    assert b"staff_key" in resp.content


# -- validate ----------------------------------------------------------------


def test_validate_missing_file_returns_400():
    handler = _handler()
    _set_upload(handler, None)
    body, status = _parse(handler.validate_upload()[0])
    assert status == HTTPStatus.BAD_REQUEST
    assert "No CSV file" in body["error"]


def test_validate_not_a_file_returns_400():
    handler = _handler()
    fp = MagicMock()
    fp.is_file.return_value = False
    handler.request.form_data.return_value = {"file": fp}
    _, status = _parse(handler.validate_upload()[0])
    assert status == HTTPStatus.BAD_REQUEST


def test_validate_groups_rows_into_one_rule():
    handler = _handler()
    csv = (
        HEADER + "\n"
        + "rule,1234567890,Main Clinic,,monday,09:00,12:00,,,,,,,,,weekly,1,2026-07-01,,\n"
        + "rule,1234567890,Main Clinic,,monday,13:00,17:00,,,,,,,,,weekly,1,2026-07-01,,\n"
    )
    _set_upload(handler, csv)
    with _patch_lookups(), patch(CSV_MODULE + ".check_rule_overlap", return_value=None):
        body, _ = _parse(handler.validate_upload()[0])
    assert body["total_rows"] == 2
    assert body["record_count"] == 1
    assert body["rule_count"] == 1
    assert body["error_count"] == 0
    assert body["records"][0]["provider_id"] == "1234567890"


def test_validate_surfaces_structural_error():
    handler = _handler()
    csv = HEADER + "\n" + "rule,1234567890,Main Clinic,,funday,09:00,12:00,,,,,,,,,weekly,1,2026-07-01,,\n"
    _set_upload(handler, csv)
    with _patch_lookups(), patch(CSV_MODULE + ".check_rule_overlap", return_value=None):
        body, _ = _parse(handler.validate_upload()[0])
    assert body["error_count"] == 1
    assert body["errors"][0]["row_number"] == 2
    assert any("day must be one of" in e for e in body["errors"][0]["errors"])


def test_validate_surfaces_unknown_provider():
    handler = _handler()
    csv = HEADER + "\n" + "rule,0000000000,Main Clinic,,monday,09:00,12:00,,,,,,,,,weekly,1,2026-07-01,,\n"
    _set_upload(handler, csv)
    with _patch_lookups(), patch(CSV_MODULE + ".check_rule_overlap", return_value=None):
        body, _ = _parse(handler.validate_upload()[0])
    assert body["record_count"] == 0
    assert "not found" in body["errors"][0]["errors"][0]


def test_validate_flags_overlap_and_excludes_record():
    handler = _handler()
    csv = HEADER + "\n" + "rule,1234567890,Main Clinic,,monday,09:00,12:00,,,,,,,,,weekly,1,2026-07-01,,\n"
    _set_upload(handler, csv)
    with _patch_lookups(), patch(
        CSV_MODULE + ".check_rule_overlap", return_value="Overlapping availability on Monday"
    ):
        body, _ = _parse(handler.validate_upload()[0])
    assert body["record_count"] == 0
    assert body["error_count"] == 1
    assert "Overlapping" in body["errors"][0]["errors"][0]


def test_validate_fetches_rules_once_and_passes_them_to_overlap():
    """Overlap check reuses one get_all_rules() read instead of a per-row scan."""
    handler = _handler()
    saved = ProviderAvailabilityRule(id="r-saved", provider_id="1234567890")
    csv = HEADER + "\n" + "rule,1234567890,Main Clinic,,monday,09:00,12:00,,,,,,,,,weekly,1,2026-07-01,,\n"
    _set_upload(handler, csv)
    with _patch_lookups(), \
         patch(CSV_MODULE + ".get_all_rules", return_value=[saved]) as mock_all_rules, \
         patch(CSV_MODULE + ".check_rule_overlap", return_value=None) as mock_overlap:
        handler.validate_upload()

    # Rules index read exactly once for the whole upload.
    assert mock_all_rules.mock_calls == [call()]
    # The overlap check received the provider's pre-fetched rules (no self-fetch).
    assert mock_overlap.call_count == 1
    assert mock_overlap.call_args_list[0].kwargs["existing_rules"][0] is saved


def test_validate_counts_blocks_and_rblocks():
    handler = _handler()
    csv = (
        HEADER + "\n"
        + "block,1234567890,,,,,,true,2026-07-04,Holiday,,,,,,,,,,\n"
        + "rblock,1234567890,,,monday,12:00,13:00,,,Lunch,none,,,,,weekly,1,2026-07-01,,\n"
    )
    _set_upload(handler, csv)
    with _patch_lookups(), patch(CSV_MODULE + ".check_rule_overlap", return_value=None):
        body, _ = _parse(handler.validate_upload()[0])
    assert body["block_count"] == 1
    assert body["rblock_count"] == 1
    assert body["record_count"] == 2


# -- commit ------------------------------------------------------------------


def test_validate_denied_when_not_authorized():
    handler = _handler()
    _set_upload(handler, HEADER + "\n")
    denied = [MagicMock()]
    with patch(CSV_MODULE + "._check_write_access", return_value=denied), \
         patch(CSV_MODULE + ".parse_csv") as parse:
        result = handler.validate_upload()
    assert result is denied
    assert handler.request.form_data.mock_calls == []
    assert parse.mock_calls == []


def test_commit_denied_when_not_authorized():
    handler = _handler(json_body={"records": [{"kind": "rule"}]})
    denied = [MagicMock()]
    with patch(CSV_MODULE + "._check_write_access", return_value=denied):
        result = handler.commit_records()
    assert result is denied


def test_commit_no_records_returns_400():
    handler = _handler(json_body={"records": []})
    with patch(CSV_MODULE + "._check_write_access", return_value=None):
        body, status = _parse(handler.commit_records()[0])
    assert status == HTTPStatus.BAD_REQUEST


def test_commit_saves_rule_block_rblock_and_syncs():
    rule_rec = {
        "kind": "rule", "provider_id": "prov-1", "location_ids": ["loc-1"],
        "visit_types": [], "weekly_schedule": {"monday": [{"start": "09:00", "end": "12:00"}]},
        "time_windows": [], "buffer_minutes": {"pre": 0, "post": 15},
        "booking_interval": {"min_lead_hours": 24, "slot_granularity_minutes": 15},
        "recurrence_frequency": "weekly", "recurrence_interval": 1,
        "effective_start": None, "effective_end": None, "reason": "", "is_active": True,
    }
    block_rec = {
        "kind": "block", "provider_id": "prov-1", "location_ids": [],
        "start": "2026-07-04T00:00:00", "end": "2026-07-04T23:59:59",
        "all_day": True, "reason": "Holiday",
    }
    rblock_rec = {
        "kind": "rblock", "provider_id": "prov-1", "location_ids": [],
        "weekly_schedule": {"monday": [{"start": "12:00", "end": "13:00"}]},
        "time_windows": [], "recurrence_frequency": "weekly", "recurrence_interval": 1,
        "reason": "Lunch", "hold_type": "none", "effective_start": None,
        "effective_end": None, "is_active": True,
    }
    handler = _handler(json_body={"records": [rule_rec, block_rec, rblock_rec]})

    with patch(CSV_MODULE + "._check_write_access", return_value=None), patch.multiple(
        CSV_MODULE,
        save_rule=DEFAULT,
        save_block=DEFAULT,
        save_recurring_block=DEFAULT,
        build_block_event_effects=DEFAULT,
        build_recurring_blocks_resync_effects=DEFAULT,
        sync_provider_availability=DEFAULT,
        build_provider_lead_time_effects=DEFAULT,
        get_rules_for_provider=DEFAULT,
        get_active_staff_ids=DEFAULT,
        get_all_rules=DEFAULT,
    ) as mocks:
        mocks["get_active_staff_ids"].return_value = {"prov-1"}
        mocks["get_all_rules"].return_value = []
        mocks["build_block_event_effects"].return_value = ["blk-eff"]
        mocks["build_recurring_blocks_resync_effects"].return_value = ["rb-eff"]
        mocks["sync_provider_availability"].return_value = ["sync-eff"]
        mocks["build_provider_lead_time_effects"].return_value = ["lead-eff"]
        mocks["get_rules_for_provider"].return_value = []
        result = handler.commit_records()

    body, _ = _parse(result[-1])
    assert body["created_rules"] == 1
    assert body["created_blocks"] == 1
    assert body["created_recurring_blocks"] == 1

    mocks["save_rule"].assert_called_once()
    mocks["save_block"].assert_called_once()
    mocks["save_recurring_block"].assert_called_once()
    # One provider touched -> synced exactly once
    mocks["sync_provider_availability"].assert_called_once_with("prov-1")

    # Effects from block, rblock, and provider sync are all forwarded
    assert "blk-eff" in result
    assert "rb-eff" in result
    assert "sync-eff" in result


def test_commit_refreshes_lead_time_for_active_rules():
    rule_rec = {
        "kind": "rule", "provider_id": "prov-1", "location_ids": [], "visit_types": [],
        "weekly_schedule": {"monday": [{"start": "09:00", "end": "12:00"}]}, "time_windows": [],
        "buffer_minutes": {"pre": 0, "post": 15},
        "booking_interval": {"min_lead_hours": 24, "slot_granularity_minutes": 15},
        "recurrence_frequency": "weekly", "recurrence_interval": 1,
        "effective_start": None, "effective_end": None, "reason": "", "is_active": True,
    }
    handler = _handler(json_body={"records": [rule_rec]})

    saved_rule = MagicMock()
    saved_rule.is_active = True
    saved_rule.booking_interval.min_lead_hours = 24

    with patch(CSV_MODULE + "._check_write_access", return_value=None), patch.multiple(
        CSV_MODULE,
        save_rule=DEFAULT,
        sync_provider_availability=DEFAULT,
        build_provider_lead_time_effects=DEFAULT,
        get_rules_for_provider=DEFAULT,
        get_active_staff_ids=DEFAULT,
        get_all_rules=DEFAULT,
    ) as mocks:
        mocks["get_active_staff_ids"].return_value = {"prov-1"}
        mocks["get_all_rules"].return_value = []
        mocks["sync_provider_availability"].return_value = []
        mocks["build_provider_lead_time_effects"].return_value = ["lead-eff"]
        mocks["get_rules_for_provider"].return_value = [saved_rule]
        result = handler.commit_records()

    mocks["build_provider_lead_time_effects"].assert_called_once_with("prov-1", [saved_rule])
    assert "lead-eff" in result


def _commit_handler(records):
    return _handler(json_body={"records": records})


_RULE = {
    "kind": "rule", "provider_id": "prov-1", "location_ids": [], "visit_types": [],
    "weekly_schedule": {"monday": [{"start": "09:00", "end": "12:00"}]}, "time_windows": [],
    "buffer_minutes": {"pre": 0, "post": 0},
    "booking_interval": {"min_lead_hours": 0, "slot_granularity_minutes": 15},
    "recurrence_frequency": "weekly", "recurrence_interval": 1,
    "effective_start": None, "effective_end": None, "reason": "", "is_active": True,
    "source_rows": [2],
}


def test_validate_rejects_two_overlapping_rows_in_one_file():
    """The second row claims the same Monday hours as the first; only the first survives."""
    first, second = dict(_RULE, source_rows=[2]), dict(_RULE, source_rows=[3])
    with patch(CSV_MODULE + ".get_all_rules", return_value=[]):
        from provider_availability.api.csv_import_api import _split_overlapping

        ok, errors = _split_overlapping([first, second])
    assert ok == [first]
    assert [e["row_number"] for e in errors] == [3]


def test_commit_rejects_inactive_provider_and_saves_nothing():
    handler = _commit_handler([dict(_RULE, provider_id="gone")])
    with patch(CSV_MODULE + "._check_write_access", return_value=None), \
         patch(CSV_MODULE + ".get_active_staff_ids", return_value={"prov-1"}), \
         patch(CSV_MODULE + ".save_rule") as mock_save:
        body, code = _parse(handler.commit_records()[-1])
    assert code == 400
    assert "not active staff" in body["error"]
    assert mock_save.mock_calls == []


def test_commit_rechecks_overlap_and_saves_nothing():
    handler = _commit_handler([_RULE])
    with patch(CSV_MODULE + "._check_write_access", return_value=None), \
         patch(CSV_MODULE + ".get_active_staff_ids", return_value={"prov-1"}), \
         patch(CSV_MODULE + ".get_all_rules", return_value=[]), \
         patch(CSV_MODULE + ".check_rule_overlap", return_value="Overlapping availability on Monday"), \
         patch(CSV_MODULE + ".save_rule") as mock_save:
        body, code = _parse(handler.commit_records()[-1])
    assert code == 400
    assert body["errors"][0]["errors"] == ["Overlapping availability on Monday"]
    assert mock_save.mock_calls == []


def test_validate_non_utf8_file_is_a_clear_400():
    handler = _handler()
    _set_upload(handler, "x")
    handler.request.form_data.return_value["file"].content = "caf\u00e9".encode("cp1252")
    with _patch_lookups():
        body, code = _parse(handler.validate_upload()[0])
    assert code == 400
    assert "UTF-8" in body["error"]


# -- facility rounds ---------------------------------------------------------

ROUND_HEADER = HEADER + ",facility,max_visits"
FAC_ID = "0d3c9f4e-5a2b-4c8d-9e1f-123456789abc"
_ROUND = dict(_RULE, facility_id=FAC_ID, facility_name="typed in the file", max_visits=6)


def _round_csv():
    return ROUND_HEADER + "\nround,1234567890,,,tuesday,08:00,12:00,,,,,,,,,weekly,1,2026-07-01,,,Sunrise Terrace,6\n"


def test_validate_reads_round_rows_while_rounds_are_on():
    from provider_availability.engine import settings

    settings.set_feature("facility_rounds", True)
    handler = _handler()
    _set_upload(handler, _round_csv())
    with _patch_lookups(), \
         patch(CSV_MODULE + ".get_active_facilities", return_value=[{"id": FAC_ID, "name": "Sunrise Terrace"}]), \
         patch(CSV_MODULE + ".check_rule_overlap", return_value=None):
        body, _ = _parse(handler.validate_upload()[0])
    assert (body["rule_count"], body["round_count"], body["error_count"]) == (1, 1, 0)
    assert body["records"][0]["facility_id"] == FAC_ID


def test_validate_rejects_round_rows_while_rounds_are_off():
    handler = _handler()
    _set_upload(handler, _round_csv())
    with _patch_lookups(), patch(CSV_MODULE + ".get_active_facilities") as facilities:
        body, _ = _parse(handler.validate_upload()[0])
    assert body["record_count"] == 0
    assert body["errors"][0]["errors"] == ["Facility rounds are turned off in Settings."]
    assert facilities.mock_calls == []


def test_commit_refuses_rounds_once_the_switch_is_off():
    handler = _commit_handler([_ROUND])
    with patch(CSV_MODULE + "._check_write_access", return_value=None), \
         patch(CSV_MODULE + ".get_active_staff_ids", return_value={"prov-1"}), \
         patch(CSV_MODULE + ".save_rule") as mock_save:
        body, code = _parse(handler.commit_records()[-1])
    assert code == 400
    assert body["error"] == "Facility rounds are turned off in Settings. Upload the file again."
    assert mock_save.mock_calls == []


def test_commit_saves_a_round_with_the_canvas_name_and_recounts_it():
    from provider_availability.engine import settings

    settings.set_feature("facility_rounds", True)
    handler = _commit_handler([dict(_ROUND)])
    with patch(CSV_MODULE + "._check_write_access", return_value=None), \
         patch(CSV_MODULE + ".get_active_staff_ids", return_value={"prov-1"}), \
         patch(CSV_MODULE + ".get_all_rules", return_value=[]), \
         patch("provider_availability.engine.facilities.active_facility_name", return_value="Sunrise Terrace"), \
         patch(CSV_MODULE + ".save_rule") as mock_save, \
         patch(CSV_MODULE + ".sync_provider_availability", return_value=[]), \
         patch(CSV_MODULE + ".get_rules_for_provider", return_value=[]), \
         patch(CSV_MODULE + ".build_provider_lead_time_effects", return_value=[]), \
         patch(CSV_MODULE + ".build_recurring_blocks_resync_effects", return_value=[]), \
         patch(CSV_MODULE + ".refresh_round_limits", return_value=["round-full"]) as refresh:
        result = handler.commit_records()
    (saved,) = [c.args[0] for c in mock_save.mock_calls]
    assert (saved.facility_id, saved.facility_name, saved.max_visits) == (FAC_ID, "Sunrise Terrace", 6)
    assert refresh.mock_calls == [call("prov-1")]
    assert "round-full" in result


def test_commit_ignores_sent_ids_and_block_facilities():
    """An import creates new records with ids of its own, and its blocks are always time off,
    whatever the browser sends."""
    block_rec = {
        "kind": "block", "provider_id": "prov-1", "location_ids": [], "id": 'x"),alert(1),("',
        "start": "2026-07-04T00:00:00", "end": "2026-07-04T23:59:59", "all_day": True, "reason": "Holiday",
        "facility_id": "0d3c9f4e-5a2b-4c8d-9e1f-123456789abc", "facility_name": "Anything",
    }
    rblock_rec = {
        "kind": "rblock", "provider_id": "prov-1", "location_ids": [], "id": "rb-1",
        "weekly_schedule": {"monday": [{"start": "12:00", "end": "13:00"}]},
        "time_windows": [], "recurrence_frequency": "weekly", "recurrence_interval": 1,
        "reason": "Lunch", "hold_type": "none", "effective_start": None, "effective_end": None, "is_active": True,
        "facility_id": "0d3c9f4e-5a2b-4c8d-9e1f-123456789abc", "facility_name": "Anything",
    }
    handler = _handler(json_body={"records": [block_rec, rblock_rec]})

    with patch(CSV_MODULE + "._check_write_access", return_value=None), patch.multiple(
        CSV_MODULE,
        save_block=DEFAULT,
        save_recurring_block=DEFAULT,
        build_block_event_effects=DEFAULT,
        build_recurring_blocks_resync_effects=DEFAULT,
        get_active_staff_ids=DEFAULT,
        get_all_rules=DEFAULT,
    ) as mocks:
        mocks["get_active_staff_ids"].return_value = {"prov-1"}
        mocks["get_all_rules"].return_value = []
        mocks["build_block_event_effects"].return_value = []
        mocks["build_recurring_blocks_resync_effects"].return_value = []
        handler.commit_records()

    block = mocks["save_block"].call_args.args[0]
    rblock = mocks["save_recurring_block"].call_args.args[0]
    assert (block.facility_id, block.facility_name, block.reason) == ("", "", "Holiday")
    assert (rblock.facility_id, rblock.facility_name) == ("", "")
    assert block.id != 'x"),alert(1),("' and len(block.id) == 36
    assert rblock.id != "rb-1"


# -- holds while the switch is off -------------------------------------------


def test_validate_rejects_hold_rows_while_holds_are_off():
    from provider_availability.engine import settings

    settings.set_feature("holds", False)
    handler = _handler()
    csv = (
        HEADER + "\n"
        + "rblock,1234567890,,,monday,08:00,12:00,,,Same-day hold,same_day,,,,,weekly,1,2026-07-01,,\n"
        + "rblock,1234567890,,,monday,12:00,13:00,,,Lunch,none,,,,,weekly,1,2026-07-01,,\n"
    )
    _set_upload(handler, csv)
    with _patch_lookups(), patch(CSV_MODULE + ".check_rule_overlap", return_value=None):
        body, _ = _parse(handler.validate_upload()[0])
    assert body["rblock_count"] == 1
    assert body["errors"][0]["errors"] == ["Holds are turned off in Settings."]


def test_commit_refuses_holds_once_the_switch_is_off():
    from provider_availability.engine import settings

    settings.set_feature("holds", False)
    hold = {
        "kind": "rblock", "provider_id": "prov-1", "location_ids": [],
        "weekly_schedule": {"monday": [{"start": "08:00", "end": "12:00"}]},
        "time_windows": [], "recurrence_frequency": "weekly", "recurrence_interval": 1,
        "reason": "Same-day hold", "hold_type": "same_day", "effective_start": None,
        "effective_end": None, "is_active": True,
    }
    handler = _commit_handler([hold])
    with patch(CSV_MODULE + "._check_write_access", return_value=None), \
         patch(CSV_MODULE + ".get_active_staff_ids", return_value={"prov-1"}), \
         patch(CSV_MODULE + ".save_recurring_block") as mock_save:
        body, code = _parse(handler.commit_records()[-1])
    assert code == 400
    assert body["error"] == "Holds are turned off in Settings. Upload the file again."
    assert mock_save.mock_calls == []

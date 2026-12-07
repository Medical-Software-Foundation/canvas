"""Staff-session API for bulk availability import from a CSV file.

Three endpoints power the upload UI:
- ``GET  /csv/template``  download a CSV template
- ``POST /csv/validate``  parse + validate an uploaded CSV, resolve names to
  IDs, run overlap checks, and return a preview (per-row errors + records)
- ``POST /csv/commit``    persist the previewed records and sync calendar events

Validation checks each ``staff_key`` against the set of active staff and
resolves location and visit-type names to Canvas IDs, in three batched lookups
(one per entity type) to avoid N+1 queries. Committing reuses the same
``save_*`` + calendar-sync path as the manual admin UI.
"""

from __future__ import annotations

from datetime import UTC, datetime
from http import HTTPStatus

from canvas_sdk.effects import Effect
from canvas_sdk.effects.simple_api import JSONResponse, Response
from canvas_sdk.handlers.simple_api import SimpleAPI, StaffSessionAuthMixin, api
from logger import log

from provider_availability.api.availability_api import _check_write_access
from provider_availability.engine.csv_import import (
    build_records,
    generate_template_csv,
    parse_csv,
)
from provider_availability.engine.event_sync import (
    build_block_event_effects,
    build_provider_lead_time_effects,
    build_recurring_blocks_resync_effects,
    sync_provider_availability,
)
from provider_availability.engine.facilities import check_round, get_active_facilities
from provider_availability.engine.lookups import (
    get_active_locations,
    get_active_staff_ids,
    get_scheduleable_visit_types,
)
from provider_availability.engine.models import (
    AdminBlock,
    ProviderAvailabilityRule,
    RecurringBlock,
)
from provider_availability.engine.overlap import check_rule_overlap
from provider_availability.engine.round_limits import refresh_provider as refresh_round_limits
from provider_availability.engine.settings import is_feature_on
from provider_availability.engine.storage import (
    get_all_rules,
    get_rules_for_provider,
    save_block,
    save_recurring_block,
    save_rule,
)


def _build_name_map(entries: list[dict]) -> dict[str, str]:
    """Lowercased name -> id for a list of {id, name} lookup dicts."""
    result: dict[str, str] = {}
    for e in entries:
        name = (e.get("name") or "").strip().lower()
        if name:
            result[name] = e["id"]
    return result


class CSVImportAPI(StaffSessionAuthMixin, SimpleAPI):
    """Bulk availability import endpoints."""

    PREFIX = "/csv"

    @api.get("/template")
    def download_template(self) -> list[Response | Effect]:
        """Return the CSV template as a downloadable file."""
        content = generate_template_csv()
        return [
            Response(
                content.encode("utf-8"),
                status_code=HTTPStatus.OK,
                headers={
                    "Content-Type": "text/csv",
                    "Content-Disposition": 'attachment; filename="availability_template.csv"',
                },
                content_type="text/csv",
            )
        ]

    @api.post("/validate")
    def validate_upload(self) -> list[Response | Effect]:
        """Parse and validate an uploaded CSV, returning a preview of records."""
        # Same check as commit: staff who can't load an import can't preview one.
        denied = _check_write_access(self.request, self.secrets)
        if denied:
            return denied
        form_data = self.request.form_data()
        file_part = form_data.get("file")
        if file_part is None or not file_part.is_file():
            return [
                JSONResponse(
                    {"error": "No CSV file provided. Upload a file with field name 'file'."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        try:
            content = file_part.content.decode("utf-8-sig")
        except UnicodeDecodeError:
            return [
                JSONResponse(
                    {"error": "The file isn't saved as UTF-8. In Excel, use Save As and pick \"CSV UTF-8\", then upload again."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        parsed = parse_csv(content)

        valid_staff_ids = get_active_staff_ids()
        location_map = _build_name_map(get_active_locations())
        visit_type_map = _build_name_map(get_scheduleable_visit_types())
        facility_map = _build_name_map(get_active_facilities()) if is_feature_on("facility_rounds") else None

        records, resolution_errors = build_records(
            parsed.valid_rows, valid_staff_ids, location_map, visit_type_map, facility_map,
            holds_on=is_feature_on("holds"),
        )

        ok_records, overlap_errors = _split_overlapping(records)

        errors = self._collect_errors(parsed.error_rows, resolution_errors, overlap_errors)

        rule_count = sum(1 for r in ok_records if r["kind"] == "rule")
        round_count = sum(1 for r in ok_records if r["kind"] == "rule" and r.get("facility_id"))
        block_count = sum(1 for r in ok_records if r["kind"] == "block")
        rblock_count = sum(1 for r in ok_records if r["kind"] == "rblock")

        log.info(
            "csv validate: %d rows, %d records (%d rule / %d block / %d rblock), %d errors",
            parsed.total_rows, len(ok_records), rule_count, block_count, rblock_count, len(errors),
        )

        return [
            JSONResponse(
                {
                    "total_rows": parsed.total_rows,
                    "record_count": len(ok_records),
                    "rule_count": rule_count,
                    "round_count": round_count,
                    "block_count": block_count,
                    "rblock_count": rblock_count,
                    "error_count": len(errors),
                    "errors": errors,
                    "records": ok_records,
                }
            )
        ]

    @api.post("/commit")
    def commit_records(self) -> list[Response | Effect]:
        """Persist previewed records and return calendar-sync effects."""
        denied = _check_write_access(self.request, self.secrets)
        if denied:
            return denied

        body = self.request.json()
        records = body.get("records", [])
        if not records:
            return [
                JSONResponse(
                    {"error": "No records provided."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # The preview can be stale or edited, so the checks run again before anything is saved.
        valid_staff_ids = get_active_staff_ids()
        unknown = sorted({str(r.get("provider_id", "")) for r in records} - valid_staff_ids)
        if unknown:
            return [
                JSONResponse(
                    {"error": f"{len(unknown)} provider(s) in this import are not active staff. Upload the file again."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        # Rounds are checked against Canvas again: the switch must still be on and
        # the facility still active, and the facility name comes from Canvas.
        rounds_on = is_feature_on("facility_rounds")
        holds_on = is_feature_on("holds")
        for rec in records:
            # An import always creates new records with ids of their own, and has no
            # facility block rows, so a block is always time off.
            rec.pop("id", None)
            if rec.get("kind") in ("block", "rblock"):
                rec.pop("facility_id", None)
                rec.pop("facility_name", None)
            if rec.get("kind") == "rule" and rec.get("facility_id"):
                problem = check_round(rec, rounds_on)
                if problem:
                    return [JSONResponse({"error": f"{problem} Upload the file again."}, status_code=HTTPStatus.BAD_REQUEST)]
            if rec.get("kind") == "rblock" and not holds_on and rec.get("hold_type") not in ("none", "", None):
                return [JSONResponse({"error": "Holds are turned off in Settings. Upload the file again."}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            _, overlap_errors = _split_overlapping(records)
        except (KeyError, TypeError, ValueError):
            return [JSONResponse({"error": "These records could not be read. Upload the file again."}, status_code=HTTPStatus.BAD_REQUEST)]
        if overlap_errors:
            return [
                JSONResponse(
                    {"error": "Some rules overlap saved availability or each other. Upload the file again to see which.", "errors": overlap_errors},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        effects: list[Effect] = []
        providers_touched: set[str] = set()
        providers_with_rounds: set[str] = set()
        new_rblocks: list[RecurringBlock] = []
        created = {"rule": 0, "block": 0, "rblock": 0}
        now = datetime.now(UTC).isoformat()

        for rec in records:
            kind = rec.get("kind")
            if kind == "rule":
                rec["updated_at"] = now
                rule = ProviderAvailabilityRule.from_dict(rec)
                save_rule(rule)
                providers_touched.add(rule.provider_id)
                if rule.is_round:
                    providers_with_rounds.add(rule.provider_id)
                created["rule"] = created["rule"] + 1
            elif kind == "block":
                block = AdminBlock.from_dict(rec)
                save_block(block)
                effects.extend(build_block_event_effects(block))
                created["block"] = created["block"] + 1
            elif kind == "rblock":
                rblock = RecurringBlock.from_dict(rec)
                save_recurring_block(rblock)
                new_rblocks.append(rblock)
                created["rblock"] = created["rblock"] + 1

        # Recurring blocks in one pass, so blocks sharing a reason or holds are drawn once each.
        effects.extend(build_recurring_blocks_resync_effects(new_rblocks))

        # Sync each touched provider's availability once, then refresh lead-time blocks.
        for pid in providers_touched:
            effects.extend(sync_provider_availability(pid))
            effects.extend(build_provider_lead_time_effects(pid, get_rules_for_provider(pid)))
        # Visits already booked in the new rounds' hours can fill them.
        for pid in providers_with_rounds:
            effects.extend(refresh_round_limits(pid))

        log.info(
            "csv commit: %d rules, %d blocks, %d recurring blocks",
            created["rule"], created["block"], created["rblock"],
        )

        return [
            *effects,
            JSONResponse(
                {
                    "message": "Import complete",
                    "created_rules": created["rule"],
                    "created_blocks": created["block"],
                    "created_recurring_blocks": created["rblock"],
                }
            ),
        ]

    @staticmethod
    def _collect_errors(
        structural: list,
        resolution: list,
        overlap: list[dict],
    ) -> list[dict]:
        """Merge the three error sources into one row-sorted list."""
        merged: list[dict] = []
        for e in structural:
            merged.append(
                {"row_number": e.row_number, "errors": e.errors, "data": e.raw_data}
            )
        for e in resolution:
            merged.append(
                {"row_number": e.row_number, "errors": e.errors, "data": e.raw_data}
            )
        merged.extend(overlap)
        merged.sort(key=lambda item: item["row_number"])
        return merged


def _split_overlapping(records: list[dict]) -> tuple[list[dict], list[dict]]:
    """Separate rule records that overlap saved rules, or earlier rules in the same file.

    Every saved rule is read once and grouped by provider. Each accepted rule
    joins its provider's list, so two rows in one file cannot both claim the
    same hours.
    """
    rules_by_provider: dict[str, list[ProviderAvailabilityRule]] = {}
    for existing in get_all_rules():
        rules_by_provider.setdefault(existing.provider_id, []).append(existing)

    ok_records: list[dict] = []
    overlap_errors: list[dict] = []
    for rec in records:
        if rec["kind"] == "rule":
            rule = ProviderAvailabilityRule.from_dict(rec)
            accepted = rules_by_provider.setdefault(rule.provider_id, [])
            conflict = check_rule_overlap(rule, existing_rules=accepted)
            if conflict:
                overlap_errors.append({"row_number": min(rec.get("source_rows") or [0]), "errors": [conflict]})
                continue
            accepted.append(rule)
        ok_records.append(rec)
    return ok_records, overlap_errors

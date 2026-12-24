provider-availability
=====================

## What it does

Provider availability engine for Canvas with rule-based scheduling, real-time slot calculation, and an admin configuration UI. It manages open appointment slots across providers, locations, and visit types - including one-off blocks, recurring blocks with same-day/next-day hold types, appointment buffers, and timezone-aware calendar sync. Availability, blocks, and holds can be configured one at a time in the admin UI or bulk-loaded for many staff at once from a CSV.

## Problem it solves

Defining when each provider is bookable - and keeping the Canvas calendar in sync as schedules change - is tedious to do by hand, especially across multiple locations, visit types, and many providers. Practices also need to block time (PTO, holidays, admin time) and reserve same-day or next-day slots without hand-editing calendars. This plugin centralizes all of that: a single admin panel to manage rules/blocks/holds, automatic Clinic/Administrative calendar sync, and a CSV bulk import to stand up or update an entire practice's schedule in one action.

## Who it's for

- **Practice administrators and schedulers** who manage provider open hours, blocked time, and same/next-day holds across locations and visit types.
- **Implementation teams** standing up a new Canvas instance who need to load many providers' (and non-provider staff's) schedules quickly via CSV rather than one rule at a time.

## How to install

Install the plugin with the Canvas CLI, targeting your instance:

```bash
uv run canvas install provider_availability --host <your-host>
```

The core admin UI and calculation engine work with no secrets. To enable the API-key-authenticated provisioning endpoints and restrict who can edit availability, set the secrets below under **Settings > Plugins > provider_availability** in your Canvas instance (see [Configuration options](#configuration-options)).

After install, open **Provider Availability** from the provider menu to manage schedules, or use **Settings > Bulk Import** to upload a CSV (see [Bulk CSV import](#bulk-csv-import)).

## Configuration options

### Secrets

| Secret | Purpose |
|--------|---------|
| `simpleapi-api-key` | API key for ProvisionAPI authentication |
| `allowed-staff-keys` | Comma-separated staff key UUIDs allowed to edit rules in the admin UI (and to commit a bulk import). Empty = allow all staff (bootstrap). |
| `namespace_read_write_access_key` | Access key for the plugin's custom-data schema. Canvas generates and fills it on first install; leave it as is. |

### Practice and provider timezones

Set a practice-level default timezone in the admin UI **Settings** tab, with optional per-provider overrides. All times are stored in UTC internally; changing a provider's timezone re-syncs all of their calendar events.

### Schedulable roles

Which staff can be scheduled is configurable per practice from the **Settings** tab under **Schedulable Roles**. Staff in a checked role get a Clinic calendar (on activation, plugin install, provisioning, and the daily cron) and appear in the provider pickers. Roles are matched by StaffRole **internal code** — always present, unlike the public abbreviation, so non-clinical roles (Care Coordinator, Office Manager, etc.) can be scheduled too. The checklist lists each role as `Name (CODE) — N staff` for every role active staff currently hold.

Until you save a list, every staff member with a Provider role type is schedulable, the same as before roles were configurable. The Settings tab shows those roles' codes as the current selection. A saved list that matches no active staff falls back to the Provider role type rather than making nobody bookable. The set can also be read/written via the API: `GET`/`PUT /api/roles` (staff session, write-gated by `allowed-staff-keys`) and `GET`/`PUT /provision/roles` (API key).

## Screenshots

**Availability overview** - at-a-glance view of every provider's rules, blocks, and holds:

![Availability overview](../screenshots/01-availability-overview.png)

**Recurring availability rule** - flexible recurrence with `Every N Week(s) / Day(s)` (bi-weekly, every 17 days, etc.):

![Recurring availability rule](../screenshots/02-recurring-rule.png)

**Multi-date holiday batch** - All-day toggle plus a chip picker to queue several dates and save them in one action:

![Multi-date holiday batch](../screenshots/03-holiday-batch.png)

## Features

- **Admin UI**: Configure availability rules, blocks, and recurring blocks via an in-app panel (provider menu item), with Availability / Add-Edit / Settings tabs. Bulk import is a section of Settings.
- **CSV Bulk Import**: Upload a CSV to load availability rules, one-off blocks, and recurring blocks for one or many staff at once, with per-row validation, overlap detection, and a preview before commit (see [Bulk CSV import](#bulk-csv-import)).
- **REST API**: Query available slots, list providers, and manage rules/blocks programmatically.
- **Calculation Engine**: Computes bookable time slots from weekly schedules, booking constraints, buffer times, and existing appointment conflicts.
- **Google Calendar busy time**: Busy time from native Google Calendar sync blocks slots at every location, with no appointment buffers added. Instances on an SDK older than 0.255.0 have no Google busy time to read.
- **Calendar Sync**: Syncs rules and blocks to Canvas Calendar Events (Clinic = available, Administrative = blocked).
- **Hold Types**: Recurring blocks with same-day or next-day hold release on a rolling 30-day window.
- **Your availability first**: The Availability tab shows the signed-in provider's own row in a "Your availability" section, above "Other providers". The provider filter and **Save as my view** apply only to other providers. The filter starts with every provider checked; **Select All** checks or unchecks everyone, and past 3 picks the field shows a count ("All providers", "12 of 15 providers"). Saving with everyone checked saves "everyone", so providers added later appear too. In every multi-select field, typing searches the list and **Select all matches** picks just the names showing; the provider, location and visit type fields show a count instead of one chip per name once more than 3 are picked. Expired rules, blocks, holds and date overrides are hidden until **Show expired** is clicked. Once items have been over for 30 days, a banner counts them for the providers the viewer can edit. **Review** opens a list of those items to pick from; **Remove selected** and **Ask again in 30 days** act on the ticked items, and the banner's **Ask again in 30 days** hides everything it counts. Anything that ends later still brings the banner back. Removing drops items from the plugin's lists; the calendar events they created stay in Canvas. Only bookable providers' items are offered: a provider who is no longer bookable keeps their expired rules, blocks and holds in storage.
- **Appointment Buffers**: Pre/post buffer events on Administrative calendars for each patient appointment, drawn from the availability rule covering that appointment's day, time, location, and visit type (a rule with no visit types covers every type). A rescheduled appointment's buffers move with it and follow the rule for its new day; a canceled or no-show appointment's buffers are removed (including a cancel that only changes the status, as the schedule does), and come back if it is restored. Saving, deleting or importing a rule (or adding or removing a date override) redraws the provider's buffers for upcoming appointments to match the new rules: buffers a rule no longer asks for are removed, and changed ones are resized. Other events (lunch, meetings, schedule events) never get buffers, even with a patient attached.
- **Multi-date blocks**: A block saved for several dates at once keeps the dates together as a group. Editing one of those dates changes only that date's time, reason and location; the other dates keep their own times. Adding a date in the edit form creates it with the times shown, and removing one deletes just that date. The date chips show only this provider's dates, and adding or removing one never changes another provider's dates. With **Apply to all** on a block made for several providers, the other providers' block on the edited date takes the same time and reason (and moves with it if the date changes); a provider who already has a block in the group on the new date is left as is. Groups saved before 0.23.31 are not changed: dates whose times were overwritten by an earlier edit keep those times until edited. The edit form says this when it opens a grouped date.
- **Timezone Support**: Practice-level default with per-provider overrides; all times stored UTC internally.
- **Configurable Schedulable Roles**: Choose which staff roles (by internal code, including non-clinical roles) can be scheduled, from the Settings tab. See [Schedulable roles](#schedulable-roles).
- **Custom-data Storage**: Rules, blocks and settings are rows in the plugin's own database schema, `canvas__provider_availability` (see [Storage](#storage)).

## Bulk CSV import

Open the **Provider Availability** admin (provider menu) and open **Settings**, then the **Bulk Import** section, to bulk-load availability from a spreadsheet. The flow is upload -> validate/preview -> commit. Download the template from that section (or `GET /csv/template`).

### How rows become records

Availability is nested (a rule has a weekly schedule of multiple day/time windows), so the CSV is flat: **one row per time window**. Rows are grouped into records server-side. Rows that share the same staff member and rule-level settings (location, visit type, buffer, booking, recurrence, effective dates) merge into a single rule whose weekly schedule accumulates each row's window. Set an explicit `group_key` to force rows to merge.

Example: staff member X, Main Clinic, Monday 9-12 and 1-5 = two `rule` rows that merge into one rule with two Monday windows.

Rows are keyed by `staff_key` (the Canvas Staff UUID), not NPI - so availability can be loaded for providers, non-provider staff, and any schedulable staff record. The staff key is the same identifier used by the `allowed-staff-keys` secret.

### Row types (`type` column)

| Type | Meaning | Key columns |
|---|---|---|
| `rule` | A bookable availability window | `day`, `start`, `end`, `location`, `visit_type`, buffer/booking columns |
| `block` | A one-off unavailable date or range | `date`, `all_day`, `start`, `end`, `reason` |
| `rblock` | A recurring unavailable window (incl. holds) | `day`, `start`, `end`, `reason`, `hold_type` |

### Columns

| Column | Applies to | Notes |
|---|---|---|
| `type` | all | `rule`, `block`, or `rblock` |
| `staff_key` | all | Canvas Staff UUID. Validated against active staff. Works for providers and non-provider staff. |
| `location` | rule, block, rblock | Location name (not ID). Blank = all locations. `\|`-separate for multiple. |
| `visit_type` | rule | Visit-type name. Blank = all types. `\|`-separate for multiple. |
| `day` | rule, rblock (weekly) | `monday`..`sunday`. Ignored when `recurrence_frequency=daily`. |
| `start`, `end` | rule, rblock, timed block | `HH:MM` 24-hour; `start` must be before `end` |
| `all_day` | block | `true`/`false`. When true, `start`/`end` are ignored. |
| `date` | block | `YYYY-MM-DD` |
| `reason` | block, rblock | Free text |
| `hold_type` | rblock | `none`, `same_day`, or `next_day` (default `none`) |
| `buffer_pre`, `buffer_post` | rule | Minutes (default 0 / 15) |
| `min_lead_hours`, `slot_minutes` | rule | Default 24 / 15 |
| `recurrence_frequency` | rule, rblock | `weekly` (default) or `daily` |
| `recurrence_interval` | rule, rblock | Integer >= 1 (default 1) |
| `effective_start` | rule, rblock | `YYYY-MM-DD`, required |
| `effective_end` | rule, rblock | `YYYY-MM-DD`, optional |
| `group_key` | rule, rblock | Optional; forces rows to merge into one record |

### Validation

Each row is validated for format and required fields, then the staff key is checked against active staff and location/visit-type names are resolved to Canvas IDs (unknown staff keys or unresolved location/visit-type names become row errors). New rules are checked against existing saved rules for overlap; overlapping windows within one group are also flagged. Only clean records are committed. Cross-record overlaps within the same upload for the same provider are evaluated against saved rules once committed.

## Architecture

| Component | Handler Type | Description |
|-----------|-------------|-------------|
| `ProviderAvailabilityApp` | Application | Provider menu item that opens the admin UI (bulk import is under Settings) |
| `AvailabilityAPI` | SimpleAPI | REST endpoints for availability queries, rule/block CRUD, and admin UI/asset serving |
| `CSVImportAPI` | SimpleAPI | Staff-session endpoints for the CSV bulk import (validate / commit / template) |
| `ProvisionAPI` | SimpleAPI | API key-authenticated provisioning and practice-timezone management |
| `CacheRefreshTask` | CronTask | Every 5 minutes: lead-time blocks, Clinic calendars for newly bookable staff, and re-syncing anyone who gained or lost bookability. Once a day: hold-block rolling window and rules starting or ending. On its first run after an upgrade from a cache-backed version, copies the plugin cache into custom data before anything else |
| `OnStaffActivated` | Protocol | Creates Clinic calendar when a provider is activated |
| `OnStaffDeactivated` | Protocol | Cleans up rules and calendar events when a provider is deactivated |
| `OnPluginInstalled` | Protocol | Runs on first install and on every update. Creates missing Clinic calendars; on first install, or when the way events are drawn changes (`EVENT_LAYOUT_VERSION`), re-syncs all rules and blocks to Calendar Events. Other updates skip the re-sync |
| `OnAppointmentCreated` | Protocol | Creates buffer events on Administrative calendar |
| `OnAppointmentRescheduled` | Protocol | Updates buffer events when appointment is rescheduled |
| `OnAppointmentCanceled` | Protocol | Removes buffer events when appointment is canceled |
| `OnAppointmentRestored` | Protocol | Redraws buffer events when a canceled appointment is restored |
| `OnAppointmentNoShowed` | Protocol | Removes buffer events when appointment is marked a no-show |
| `OnAppointmentUpdated` | Protocol | Removes buffer events when an update sets status to canceled or no-show; other updates do nothing |

### When something fails in the background

The 5-minute job and install keep going when one step or one provider fails, so everyone else still gets their updates. Every such failure logs one line in the same shape, `PA_JOB_FAILED <step> <provider id or "all">`, with the error below it. To find them in Elastic:

```
FROM logstash-* | WHERE @timestamp >= NOW() - 24 hours AND MATCH(syslog5424_msg, "PA_JOB_FAILED") | KEEP @timestamp, syslog5424_app, syslog5424_msg | LIMIT 50
```

## API Endpoints

### AvailabilityAPI (session-authenticated)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/available-slots` | Query available slots for a provider and date range |
| GET | `/available-providers` | Find providers with availability for a date/visit type |
| GET | `/providers/list` | List all active providers |
| GET | `/providers/search` | Search providers by name/ID |
| GET | `/locations` | List all active locations |
| GET | `/visit-types` | List all scheduleable visit types |
| GET | `/overview` | Aggregate overview of all providers with rules/blocks |
| GET | `/rules` | List all rules |
| GET | `/rules/<provider_id>` | Get rules for a specific provider |
| POST | `/rules` | Create an availability rule |
| PUT | `/rules` | Update an availability rule |
| DELETE | `/rules/<provider_id>/<rule_id>` | Delete a single rule |
| DELETE | `/rules/<provider_id>` | Delete all rules for a provider |
| GET | `/rules/<provider_id>/<rule_id>/overrides` | List a rule's date overrides |
| POST | `/rules/<provider_id>/<rule_id>/overrides` | Add or replace a date override (rejected if it overlaps another rule that day) |
| DELETE | `/rules/<provider_id>/<rule_id>/overrides/<date>` | Remove a date override |
| GET | `/blocks/<provider_id>` | Get one-off blocks for a provider |
| POST | `/blocks` | Create a one-off block |
| PUT | `/blocks` | Update a one-off block |
| DELETE | `/blocks/<provider_id>/<block_id>` | Delete a block |
| GET | `/recurring-blocks/<provider_id>` | Get recurring blocks for a provider |
| POST | `/recurring-blocks` | Create a recurring block |
| PUT | `/recurring-blocks` | Update a recurring block |
| DELETE | `/recurring-blocks/<provider_id>/<block_id>` | Delete a recurring block |
| GET | `/timezone` | Get practice timezone and available options |
| PUT | `/timezone` | Set practice timezone (re-syncs all rules/blocks) |
| GET | `/provider-timezone?provider_id=` | Get provider-specific timezone |
| GET | `/provider-timezones/all` | Get all provider timezone overrides |
| PUT | `/provider-timezone` | Set a provider timezone (re-syncs all their rules, blocks, and recurring blocks) |
| PUT | `/provider-timezones/bulk` | Set timezones for multiple providers at once |
| DELETE | `/provider-timezone/<provider_id>` | Clear a provider timezone so the practice default applies |
| GET | `/roles` | Get the schedulable role codes and the roles to pick from |
| PUT | `/roles` | Save schedulable role codes (re-syncs availability) |
| GET | `/my-view` | Get the signed-in user's saved provider filter |
| PUT | `/my-view` | Save the signed-in user's provider filter |
| GET | `/expired-summary` | Items that ended over 30 days ago, for providers the viewer can edit |
| POST | `/expired/remove` | Remove picked expired items from the plugin's lists (calendar history stays) |
| POST | `/expired/snooze` | Hide picked expired items for 30 days |
| GET | `/availability-admin` | Serve admin UI HTML with preloaded data |
| POST | `/form-action` | CSP-compliant form dispatch for admin UI writes |
| GET | `/admin.css` | Admin UI stylesheet |
| GET | `/admin.js` | Admin UI JavaScript |
| GET | `/tokens.css`, `/typography.css`, `/canvas-components.js` | Canvas design-system static assets |

### CSVImportAPI (session-authenticated)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/csv/template` | Download the CSV template |
| POST | `/csv/validate` | Upload a CSV (multipart `file`), returns per-row errors and previewed records |
| POST | `/csv/commit` | Persist previewed records and sync calendar events (gated by `allowed-staff-keys`) |

### ProvisionAPI (API key-authenticated)

| Method | Path | Description |
|--------|------|-------------|
| POST | `/provision/run` | Create Clinic calendars and Available events for all active providers |
| GET | `/provision/timezone` | Get practice timezone |
| PUT | `/provision/timezone` | Set practice timezone |

## Data Model

### Secrets

| Secret | Purpose |
|--------|---------|
| `simpleapi-api-key` | API key for ProvisionAPI authentication |
| `allowed-staff-keys` | Comma-separated staff UUIDs allowed to open the admin UI and edit rules. Dashed or undashed UUIDs both work. Leave empty/unset to allow any logged-in Canvas staff member (bootstrap). |
| `namespace_read_write_access_key` | Access key for the `canvas__provider_availability` schema, generated by Canvas on first install |

### Data Model

**ProviderAvailabilityRule** — Defines when a provider is available:
- Weekly schedule (time windows per day), location/visit type filters
- Booking interval (min lead hours, slot granularity)
- Buffer times (pre/post appointment minutes)
- Effective date range, group ID for bulk edits

**AdminBlock** - One-off time block when a provider is unavailable:
- Start/end datetime, reason, location filter
- Group ID for bulk edits

**RecurringBlock** - Weekly or daily recurring block with optional hold:
- Weekly schedule, reason, location filter, effective date range
- Hold type: `none` (immediate block), `same_day` (releases day-of), `next_day` (releases day before)

### Storage

Everything the plugin stores lives in the `canvas__provider_availability` Postgres schema:

| Table | One row per | Holds |
|-------|-------------|-------|
| `rulerecord` | availability rule | `rule_id`, `provider_id`, `group_id`, and the full rule as JSON in `data` |
| `blockmetadatarecord` | one-off block | `block_id`, `provider_id`, `group_id`, and the full block in `data` |
| `recurringblockmetadatarecord` | recurring block or hold | `block_id`, `provider_id`, `group_id`, `hold_type`, and the full block in `data` |
| `settingrecord` | setting | `key` and a JSON `value`: practice timezone, `provider_timezone:<staff key>`, schedulable roles, expired-item snoozes, and the install and sync markers |
| `savedviewrecord` | staff member | `staff_id` and the provider ids they saved as their default view |
| `pluginconfigrecord` | (one row) | settings written by other copies of this plugin; read only by the one-time copy below |

#### Moving from another copy of this plugin

Copies that keep their data in `canvas__provider_availability` use the same rule and block tables and keep their settings in one `pluginconfigrecord` row. Installing this version over one of them keeps its rules and blocks in place, and the one-time copy below carries over its practice and provider timezones, install marker and last sync date. Because those copies record no event layout version, the first install redraws every event once.

The include-nonproviders copy (`provider_availability_include_nonproviders`) keeps its data in `canvas__provider_availability_include_nonproviders`. A plugin reads only the namespace its manifest declares, so this plugin cannot read that data. What that copy adds, booking staff in non-provider roles, is the [Schedulable roles](#schedulable-roles) setting here. To move an instance from it, install this plugin, set Schedulable roles to the roles the instance books, and recreate its rules, blocks and recurring blocks with the [Bulk CSV import](#bulk-csv-import) or the REST API.

#### The one-time copy

Versions up to 0.23 kept the same data in the plugin cache. The first install or cron run of a custom-data version copies the `pluginconfigrecord` settings and whatever is still in the cache into these tables, then records `migration_complete` in `settingrecord` and never reads either again. Rows already in the tables win over both sources, and `pluginconfigrecord` settings win over cached ones. When `pluginconfigrecord` records that its own copy already ran, the cache is skipped, since those copies stopped renewing it.

A cached entry that cannot be read is logged by its cache key and skipped, and the rest are copied. Until the copy succeeds, the install re-sync and the 5-minute job do nothing and log `PA_JOB_FAILED cache_migration all`, the 5-minute job renews the cache's 14-day TTLs so nothing lapses meanwhile, and the next run retries.

## Calendar Integration

- **Clinic calendars**: Events define when a provider IS available for booking
- **Administrative calendars**: Events define when a provider is NOT available
- Buffer and blocking events are placed on Administrative calendars
- Hold blocks are dynamically created/released on a rolling 30-day window

## Info

*This plugin was developed and contributed by [Vicert](https://vicert.com).*
Contact: engineering@vicert.com

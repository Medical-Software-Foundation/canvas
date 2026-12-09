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
| `allowed-staff-keys` | Comma-separated staff key UUIDs who are always admins, on top of the admins picked in Settings. Use it to get back into Settings. Until admins are picked, only these staff and Canvas Support are admins. |

### Access control

Set in **Settings → Access control**. Any signed-in staff member can open the app; what they can see and change follows these rules, checked on every write:

1. **Admins** edit every provider and change Settings. Admins are the active staff holding a Canvas role picked in Settings, the active people picked in Settings, anyone in the `allowed-staff-keys` secret, and Canvas Support, which is always an admin so a practice is never locked out. Until admins are saved, or if none of the saved admins is active, only the secret and Canvas Support are admins. On a new install, Canvas Support or someone in the secret names the first admins. Settings warns when an admin role has no active staff or an admin is deactivated, and refuses admins that leave out the person saving.
2. **Every provider** can view their own availability, and edit it unless default access is No access.
3. **Editing groups** are made in the app: a group's schedulers can edit only that group's providers (they can still view others unless default access is No access). The group form can add everyone at a primary practice location at once.
4. **Everyone else** (staff who aren't admins or in a group) gets one level: Full access (view and edit every provider, the starting value), View only, or No access (view only their own, with no editing).

A practice that restricted the plugin with the `allowed-staff-keys` secret starts at **No access** until someone saves a default access level, so staff the secret left out do not gain access when this version installs. Reads follow the same rules: staff only get rules, blocks, holds, timezones and open times (available slots and available providers) for providers they can view, so No access staff see only their own. Practice timezone, schedulable roles, bulk timezones and bulk import are admin only.

### Scheduling features

**Settings → Scheduling** has a switch for each of facility rounds, facility blocks, appointment buffers, lead time, same-day and next-day holds, date overrides, and provider timezones. Facility rounds and facility blocks start off; the rest start on. Turning one off stops new events at once and asks what to do with the ones already on calendars, with a "View affected items" list by provider:

| Feature | Choices when turned off |
|---------|-------------------------|
| Facility rounds | Keep saved rounds bookable (no new ones), or remove them from calendars. The rounds stay saved, so turning the switch back on draws them again; removed rounds still keep new hours from overlapping them |
| Facility blocks | Saved facility blocks stay on calendars and can still be edited or deleted; no new ones |
| Appointment buffers | Keep each buffer until its appointment ends, or remove them now |
| Lead time | Keep blocks until they expire (within a day), or remove them now |
| Holds | Keep existing holds working (each still opens its days for booking as they arrive; no new ones), or remove them now. The Hold rule type is hidden |
| Date overrides | Keep applying existing overrides (no new ones), or stop applying them (those dates go back to regular hours) |
| Provider timezones | Every provider moves to the practice timezone and their events are redrawn |

While a feature is off the API refuses new holds, new overrides, new provider timezones, new facility rounds and new facility blocks. **New rule defaults** (pre- and post-appointment buffer, minimum lead time) pre-fill the Add form; they start at 0.

### Facility rounds and facility blocks

For practices whose providers visit patients at facilities (assisted living, skilled nursing, memory care). Facilities come from Canvas's own facility list.

- **Facility round**: bookable time at a facility. In the Add form, set **Where** to **Facility** on an Available rule. The round is drawn on the provider's Clinic calendar at their primary practice location, titled `Facility round: <facility>`. Visits booked inside a round's hours get the facility as an appointment label (when the visit has fewer than Canvas's 3 labels). **Visits per round** is optional: when a round reaches it, a `Round full` block covers the rest of that round, and it comes off when a visit is canceled or moved.
- **Facility block**: time at a facility that isn't bookable. Set **What** to **Facility** on a Blocked rule. It is an Administrative event titled `<facility name> Visit`, which Canvas shows on the schedule as its facility block, with the facility's address and a link to its patient list. A facility block covers every location.
- **Provider facilities**: **Settings → Providers → Timezones and facilities** sets the facilities each provider rounds at. They are listed first in the form's **Facility** list. Suggestions come from the facilities on the charts of the provider's patients (a visit in the last 365 days or upcoming).

On Canvas's own schedule, round time looks like any other open time, so the facility shows only once a visit is booked, on its label. Canvas's booking window doesn't tell plugins which patient is being booked when it lists times, so it can't narrow times to the patient's facility; a custom schedule view can.

### Practice and provider timezones

Set a practice-level default timezone in the admin UI **Settings** tab, with optional per-provider overrides. All times are stored in UTC internally; changing a provider's timezone re-syncs all of their calendar events.

### Schedulable roles

Which staff can be scheduled is configurable per practice from the **Settings** tab under **Schedulable Roles**. Staff in a checked role get a Clinic calendar (on activation, plugin install, provisioning, and the daily cron) and appear in the provider pickers. Roles are matched by StaffRole **internal code** — always present, unlike the public abbreviation, so non-clinical roles (Care Coordinator, Office Manager, etc.) can be scheduled too. The checklist lists each role as `Name (CODE) — N staff` for every role active staff currently hold.

Until you save a list, every staff member with a Provider role type is schedulable, the same as before roles were configurable. The Settings tab shows those roles' codes as the current selection. A saved list that matches no active staff falls back to the Provider role type rather than making nobody bookable. The set can also be read/written via the API: `GET`/`PUT /api/roles` (staff session, admins only) and `GET`/`PUT /provision/roles` (API key).

## Screenshots

**Availability overview** - at-a-glance view of every provider's rules, blocks, and holds:

![Availability overview](../screenshots/01-availability-overview.png)

**Recurring availability rule** - flexible recurrence with `Every N Week(s) / Day(s)` (bi-weekly, every 17 days, etc.):

![Recurring availability rule](../screenshots/02-recurring-rule.png)

**Multi-date holiday batch** - "+ Add to list" queues several dates, each with its own times or All day, and saves them in one action. Saved together, they edit together later:

![Multi-date holiday batch](../screenshots/03-holiday-batch.png)

## Features

- **Admin UI**: Configure availability rules, blocks, and recurring blocks via an in-app panel (provider menu item), with Availability / Add-Edit / Settings tabs. Bulk import is a section of Settings.
- **CSV Bulk Import**: Upload a CSV to load availability rules, one-off blocks, and recurring blocks for one or many staff at once, with per-row validation, overlap detection, and a preview before commit (see [Bulk CSV import](#bulk-csv-import)).
- **REST API**: Query available slots, list providers, and manage rules/blocks programmatically.
- **Calculation Engine**: Computes bookable time slots from weekly schedules, booking constraints, buffer times, and existing appointment conflicts.
- **Calendar Sync**: Syncs rules and blocks to Canvas Calendar Events (Clinic = available, Administrative = blocked).
- **Hold Types**: Recurring blocks with same-day or next-day hold release on a rolling 30-day window.
- **My availability first**: The Availability tab shows the signed-in provider's own row in a "My availability" section, above "Other providers". The provider filter and **Save as my view** apply only to other providers. The filter starts with every provider checked; **Select All** checks or unchecks everyone, and past 3 picks the field shows a count ("All providers", "12 of 15 providers"). Saving with everyone checked saves "everyone", so providers added later appear too. In every multi-select field, typing searches the list and **Select all matches** picks just the names showing; the provider, location and visit type fields show a count instead of one chip per name once more than 3 are picked. Expired rules, blocks, holds and date overrides are hidden until **Show expired** is clicked. Once items have been over for 30 days, a banner counts them for the providers the viewer can edit. **Review** opens a list of those items to pick from; **Remove selected** and **Ask again in 30 days** act on the ticked items, and the banner's **Ask again in 30 days** hides everything it counts. Anything that ends later still brings the banner back. Removing drops items from the plugin's lists; the calendar events they created stay in Canvas. Only bookable providers' items are offered: a provider who is no longer bookable keeps their expired rules, blocks and holds in storage.
- **Appointment Buffers**: Pre/post buffer events on Administrative calendars for each patient appointment, drawn from the availability rule covering that appointment's day, time, and location. A rescheduled appointment's buffers move with it and follow the rule for its new day; a canceled appointment's buffers are removed, and come back if it is restored. Other events (lunch, meetings, schedule events) never get buffers, even with a patient attached.
- **Timezone Support**: Practice-level default with per-provider overrides; all times stored UTC internally.
- **Configurable Schedulable Roles**: Choose which staff roles (by internal code, including non-clinical roles) can be scheduled, from the Settings tab. See [Schedulable roles](#schedulable-roles).
- **Storage**: Rules, blocks and holds are kept in the plugin cache, renewed every 6 hours; the cache deletes anything not renewed within 14 days. Settings (admins, access, feature switches, rule defaults, practice timezone, schedulable roles) are also kept in a custom data table (namespace `canvas_medical__provider_availability`), so they are never lost that way. Installing 0.28.0 copies settings saved by earlier versions into the table.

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
| `round` | A facility round (needs the Facility rounds switch on) | `facility`, `max_visits`, and the `rule` columns except `location` |

### Columns

| Column | Applies to | Notes |
|---|---|---|
| `type` | all | `rule`, `block`, `rblock`, or `round` |
| `staff_key` | all | Canvas Staff UUID. Validated against active staff. Works for providers and non-provider staff. |
| `location` | rule, block, rblock | Location name (not ID). Blank = all locations. `\|`-separate for multiple. Must be blank on a round row: rounds book at the provider's primary location. |
| `facility` | round | One active facility, by name |
| `max_visits` | round | Optional visit limit, a whole number of 1 or more |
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
| `CacheRefreshTask` | CronTask | Every 5 minutes: lead-time blocks, Clinic calendars for newly bookable staff, and re-syncing anyone who gained or lost bookability. Once a day: hold-block rolling window and rules starting or ending. Every 6 hours: cache TTL refresh |
| `OnStaffActivated` | Protocol | Creates Clinic calendar when a provider is activated |
| `OnStaffDeactivated` | Protocol | Cleans up rules and calendar events when a provider is deactivated |
| `OnPluginInstalled` | Protocol | Runs on first install and on every update. Creates missing Clinic calendars; on first install, or when the way events are drawn changes (`EVENT_LAYOUT_VERSION`), re-syncs all rules and blocks to Calendar Events. Other updates skip the re-sync |
| `OnAppointmentCreated` | Protocol | Creates buffer events on Administrative calendar |
| `OnAppointmentRescheduled` | Protocol | Updates buffer events when appointment is rescheduled |
| `OnAppointmentCanceled` | Protocol | Removes buffer events when appointment is canceled |
| `OnAppointmentRestored` | Protocol | Redraws buffer events when a canceled appointment is restored |
| `CopySettingsOnInstall` | Protocol | On install and update, copies settings saved only in the cache (before 0.28.0) into the custom data table. It writes the plugin's own table directly, since custom data has no effect to write through |
| `OnRoundVisitCreated` | Protocol | Labels a visit booked in a facility round, and blocks the round with `Round full` when it reaches its visit limit |
| `OnRoundVisitRescheduled` | Protocol | Recounts the round a visit left and the round it moved to |
| `OnRoundVisitCanceled` | Protocol | Removes `Round full` when a canceled visit frees a place |
| `OnRoundVisitRestored` | Protocol | Recounts a round when a canceled visit is restored |
| `OnRoundVisitUpdated` | Protocol | Recounts rounds when a visit is edited in place or entered in error |
| `SlotAvailabilityProvider` | Protocol | Turned off: returns no slots. Slot search results can only add slots, so buffers are enforced by blocking events instead |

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
| GET | `/facility-patient-counts` | Patients per active facility, for a facility block's details |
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
| GET | `/settings` | Everything the Settings tab shows (admins only) |
| PUT | `/settings/features` | Turn a Scheduling feature on or off, with the keep/remove choice (admins only) |
| GET | `/settings/affected/<feature>` | What turning a feature off would affect, by provider (admins only) |
| PUT | `/settings/rule-defaults` | Save new rule defaults (admins only) |
| PUT | `/settings/provider-facilities` | Save the facilities one provider rounds at (admins only) |
| GET | `/settings/facility-suggestions/<provider_id>` | Facilities on the charts of a provider's patients, with patient counts (admins only) |
| PUT | `/settings/access` | Set the admin roles and people (`admin_role_codes`, `admin_staff_ids`) and/or default access (admins only) |
| POST | `/settings/groups` | Create an editing group (admins only) |
| PUT | `/settings/groups/<group_id>` | Replace an editing group (admins only) |
| DELETE | `/settings/groups/<group_id>` | Delete an editing group (admins only) |
| GET | `/availability-admin` | Serve admin UI HTML with preloaded data |
| POST | `/form-action` | CSP-compliant form dispatch for admin UI writes |
| GET | `/admin.css`, `/theme.css` | Admin UI stylesheets (theme.css is the Dot Phrases admin look, layered on admin.css) |
| GET | `/admin.js`, `/settings.js` | Admin UI JavaScript (settings.js runs the Settings tab) |
| GET | `/tokens.css`, `/typography.css`, `/canvas-components.js` | Canvas design-system static assets |

### CSVImportAPI (session-authenticated)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/csv/template` | Download the CSV template |
| POST | `/csv/validate` | Upload a CSV (multipart `file`), returns per-row errors and previewed records |
| POST | `/csv/commit` | Persist previewed records and sync calendar events (admins only) |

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
| `allowed-staff-keys` | Comma-separated staff UUIDs who are always admins, on top of the admins picked in Settings. Dashed or undashed UUIDs both work. Until admins are picked in Settings, only these staff and Canvas Support are admins. See Access control. |

### Data Model

**ProviderAvailabilityRule** — Defines when a provider is available:
- Weekly schedule (time windows per day), location/visit type filters
- Booking interval (min lead hours, slot granularity)
- Buffer times (pre/post appointment minutes)
- Effective date range, group ID for bulk edits
- For a facility round: facility ID and name, and an optional visit limit

**AdminBlock** - One-off time block when a provider is unavailable:
- Start/end datetime, reason, location filter
- Group ID for bulk edits
- For a facility block: facility ID and name; the reason is `<facility name> Visit`

**RecurringBlock** - Weekly or daily recurring block with optional hold:
- Weekly schedule, reason, location filter, effective date range
- Hold type: `none` (immediate block), `same_day` (releases day-of), `next_day` (releases day before)
- For a facility block: facility ID and name, as on AdminBlock

## Calendar Integration

- **Clinic calendars**: Events define when a provider IS available for booking
- **Administrative calendars**: Events define when a provider is NOT available
- Buffer and blocking events are placed on Administrative calendars
- Hold blocks are dynamically created/released on a rolling 30-day window
- Facility rounds are Clinic events titled `Facility round: <facility>`; a full round gets a `Round full` Administrative event
- Facility blocks are Administrative events titled `<facility name> Visit`, which Canvas shows as its facility block

## Info

*This plugin was developed and contributed by [Vicert](https://vicert.com).*
Contact: engineering@vicert.com

# Roborock Intelligent Cleaning

A custom Home Assistant integration that reads cleaning history and map diagnostics using the active native Roborock connection. It can record a shadow cleaning ledger without issuing movement commands.

## Install with HACS

1. Open [Roborock Intelligent Cleaning in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=CantBeCorrect&repository=roborock_planning_integration&category=integration). You can also add this repository under **HACS → ⋮ → Custom repositories** with the **Integration** type.
2. Select **Download** in HACS and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration**, select **Roborock Intelligent Cleaning**, and choose the vacuum already set up in the built-in Roborock integration.

Home Assistant compatibility was validated with Home Assistant Core 2026.12.0 and the python-roborock version bundled with it. Keep the built-in Roborock integration enabled. The custom integration reuses its local connection and supports historical map diagnostics when its existing MQTT broker is on the LAN.

## Refresh the live map faster

Open **Settings → Devices & services → Roborock Intelligent Cleaning → Configure → Live map and V9 settings** and enable **Fast live map refresh** for the vacuum. While it is moving, the integration requests a fresh frame from the existing LAN MQTT connection about every two seconds and updates the active floor's Home Assistant map when a new frame arrives. The switch is off by default.

The native Roborock and Roborock Custom Map image entities both use these frames. Keep your existing map card and calibration. The local server sends map frames in response to requests, so the visible refresh rate depends on how quickly the robot responds.

Enable **High-contrast map trail** in the same options to draw the vacuum route in ivory with a thin charcoal outline. It works with the native map and with Roborock Custom Map when it uses the standard floor image. A custom floor plan can render its own trail.

## Show a historical route

Download the latest integration from HACS and restart Home Assistant. In **Developer Tools → Actions**, run `roborock_intelligent_cleaning.get_clean_record_map` with the vacuum entity, a record ID from `get_clean_summary`, and `show_image: true`.

When the response says `image_updated: true`, the **Roborock Intelligent Cleaning historical route** image entity shows that run on its archived map. Its attributes identify the record and report route and mop-path point counts. Add a Picture card using that image entity to view it alongside the live map. The route can include transit and dock travel. Position-aware cleaning continuation remains a separate feature.

## Browse history and preview the planned area

The **Roborock Intelligent Cleaning run history** selector lists recent records. Selecting a run loads its metadata and displays its recorded map when a route is available. The selector's `view_status` attribute reports conditions such as `no_recorded_path`, `broker_disconnected`, or `broker_outside_lan`. Run `roborock_intelligent_cleaning.get_clean_summary` to refresh the list on demand.

Use **Roborock Intelligent Cleaning preview floor** and **preview room** to browse the named floors and rooms in the native cache. Add both selectors and the **planned area** image to a dashboard. The pickers start with the combined vacuum and mop display and reuse the latest preview's mode.

The `roborock_intelligent_cleaning.show_planned_area` action accepts a cached floor name or `map_flag`, a cleaning mode, and a `plan_key` to identify the request. Use `get_cached_floors` to look up flags and named segments. Omit `segments` and `zones` to preview the entire floor, or supply either room IDs or rectangles. Each rectangle is `[x1, y1, x2, y2, repetitions]` in robot millimetres. Shading and zone outlines show the requested scope. The native robot applies its configured restrictions when it cleans.

## Use the V9 automation package

The optional V9 workflow uses one merged `roborock_automation_v9.yaml` package for the writable helpers, scripts, and automations. The integration owns the nine `sensor.rr_*` entities for cleaning observation, execution status, today's program, the cleaning plan, forecasts, and live timing. The calendar automation reads the configured calendar and sends the forecast to the integration. The dashboard scripts and map refresh automation are included in the merged package.

1. While the robot is idle, turn off `input_boolean.rr_enabled` for the switch. Update the integration, replace the old `roborock_automation_v9.yaml` with the merged package, and remove `roborock_dashboard_support.yaml` from the loaded packages. Update any explicit package includes and restart Home Assistant.
2. Open **Settings → Devices & services → Roborock Intelligent Cleaning → Configure → Live map and V9 settings** for the vacuum used by the package. Enter the package's floor name, `First Floor` in the supplied configuration. Only one vacuum can provide the V9 sensors.
3. Check that the existing `sensor.rr_*` entities are provided by Roborock Intelligent Cleaning, then re-enable the schedule if you were using it. The integration adopts the old YAML sensors' registry entries so existing entity IDs and dashboard references carry over.

The YAML package retains its vacuum, calendar, presence, map, and notification references. For the integration's history, map previews, and coverage features on their own, leave the V9 floor name blank.

### Configure the cleaning cycle

With the V9 floor configured, open **Configure → Cleaning cycle**. Choose a length from 1 to 366 days and assign **Vacuum and mop in one pass**, **Vacuum only**, or **Rest** to each day. The default uses the existing `input_datetime.rr_cycle_anchor` helper and 14-day pattern. Even days vacuum only. Odd days, including the former deep-clean days 3, 7, and 13, use a single combined pass.

Choose a fixed date or a monthly start such as the second of each month or the first Thursday. You can also choose the last occurrence of a weekday. Day 1 starts at each matching date. The sequence repeats every configured number of days between monthly starts. If there is no match in a month, such as the 31st in April, the cycle continues from the most recent matching date.

Combined runs use a window that fits the full pass. Dog tracker readings that are missing, uncertain, or clear of the cleaning floor do not block an automatic start. A confirmed downstairs reading still requires approval for a run that includes mopping. The planner can finish a legacy follow-up mop that was already queued before the update.

### Edit the cycle from a dashboard

Add these entities to a dashboard after configuring the V9 floor. They use the same saved schedule as **Configure → Cleaning cycle**. Changes apply immediately.

| Entity | Use |
| --- | --- |
| `number.rr_cycle_length` | Set the number of days in the cycle. Newly added days default to **Rest**. |
| `number.rr_cycle_edit_day` | Choose which day to edit. |
| `select.rr_cycle_program` | Set the program for the chosen day. Its `programs` attribute lists the full cycle in order. |
| `select.rr_cycle_anchor_type` | Choose the existing helper, a fixed date, a day of the month, or a monthly weekday occurrence. |
| `date.rr_cycle_start_date` | Set the fixed start date. |
| `number.rr_cycle_month_day` | Set the day of the month. |
| `select.rr_cycle_weekday` and `select.rr_cycle_ordinal` | Set the monthly weekday and occurrence, for example **Thursday** and **First**. |

### Set the earliest start and postpone a run

Use **RR Earliest start** (`time.rr_earliest_start`) to set the earliest automatic start in Home Assistant's local time zone. It defaults to 08:00 and saves changes across restarts. Add it to the dashboard alongside the nightly cutoff. The planner uses it for both today's schedule and tomorrow's forecast, including when there is no suitable calendar absence.

Add the integration's button entities directly to your dashboard.

- **RR Postpone 30 minutes** (`button.rr_postpone_30_minutes`)
- **RR Postpone 60 minutes** (`button.rr_postpone_60_minutes`)
- **RR Reset postponement** (`button.rr_reset_postponement`)

If the next run is forecast for tomorrow at 08:00, pressing **RR Postpone 60 minutes** moves it to 09:00. Additional presses add to the postponed start. **RR Reset postponement** clears the delay and recalculates the start. The buttons use the V9 package's existing `input_datetime.rr_postpone_until` helper.

Scripts and automations can also call `roborock_intelligent_cleaning.postpone_next_run` with a `minutes` value or call `roborock_intelligent_cleaning.reset_postponement`.

## Preview remaining coverage

For live collection, run `roborock_intelligent_cleaning.start_coverage_collection` before cleaning. Choose `vacuum` or `mop` and supply the conservative cleaning radius, position error, zone limit, and minimum zone side in millimetres where applicable. Start the vacuum using your usual controls. The integration observes one run on the active floor and updates the **remaining coverage** image when the run finishes. Use `get_coverage_collection` to see the status and accepted sample count, or `stop_coverage_collection` to preview the samples collected so far.

Live collection uses native V1 telemetry. It requires fresh map frames near the live pose, a steady reported cleaning state and mode, and an increase in the device's reported cleaned area. Mop samples also require a matching point in the robot's mop path. The collector adds a 50 mm alignment allowance to the supplied position error. Gaps remain unobserved, and a model that lacks the required data can finish with `no_samples`. Collection stops when the observed floor or map revision changes. Live observations are held in memory and a Home Assistant restart ends the collection.

### Tracked coverage contract in 0.3.1

You can optionally pass the ID of an active shadow pass as `run_id`. Capture the pass as `entire_floor` with the intended `map_flag` and `map_revision` from `show_planned_area`. The selected mode, active floor and revision must match. A successful response includes `run_id`, `floor`, `map_flag`, `map_revision`, `mode`, `status` and `sample_count`. Repeating a successful request with the same run and settings returns the existing observation. Pass that `run_id` to `get_coverage_collection` and `stop_coverage_collection` to scope those calls.

Unsupported or incompatible tracked observations return `status: unavailable` with a `reason`. Common reasons include `planned_map_unverified`, `combined_mode_unsupported`, `scope_unsupported`, `map_mismatch` and `collection_conflict`. Set `automatic_restart` to `false` or omit it. Keeping pass history and starting an approved cleaning pass are separate from collecting coverage. Zone continuation remains unavailable.

The `roborock_intelligent_cleaning.show_remaining_coverage` action accepts a floor's `map_flag` and `map_revision` from the planned area action. Capture them when collecting the evidence. Run the coverage action separately for vacuuming and mopping with samples that have verified positions and active cleaning mode. Each `verified_samples` entry contains `x_mm`, `y_mm`, a conservative cleaning `radius_mm`, and `position_error_mm`. Leave out transit, dock travel, and ambiguous samples. Archived route images alone cannot provide this evidence.

Supply your model's `zone_limit` and `minimum_side_mm`. The **remaining coverage** image shows observed coverage in blue, the remaining eligible floor in green, and suggested rectangles with yellow outlines. The action returns the rectangles and the count of remaining cells outside them. It rejects evidence captured on a different revision. It reads cached data and issues no movement commands.

## Recheck a late history record

Run `roborock_intelligent_cleaning.recheck_pass_history` with the vacuum and the original `run_id`. The action checks history again using the saved start, end and baseline. The ledger records the latest recheck result and time in `history_recheck`, including a match, no match, ambiguous matches, or a read failure. A timestamp match remains diagnostic evidence about an unverified pass.

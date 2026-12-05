# Roborock Intelligent Cleaning

A custom Home Assistant integration that reads cleaning history and map diagnostics using the active native Roborock connection. It can record a shadow cleaning ledger without issuing movement commands.

## Install with HACS

1. Open [Roborock Intelligent Cleaning in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=CantBeCorrect&repository=roborock_planning_integration&category=integration). You can also add this repository under **HACS → ⋮ → Custom repositories** with the **Integration** type.
2. Select **Download** in HACS and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration**, select **Roborock Intelligent Cleaning**, and choose the vacuum already set up in the built-in Roborock integration.

Home Assistant compatibility was validated with Home Assistant Core 2026.12.0 and the python-roborock version bundled with it. Keep the built-in Roborock integration enabled. The custom integration reuses its local connection and supports historical map diagnostics when its existing MQTT broker is on the LAN.

## Show a historical route

Download the latest integration from HACS and restart Home Assistant. In **Developer Tools → Actions**, run `roborock_intelligent_cleaning.get_clean_record_map` with the vacuum entity, a record ID from `get_clean_summary`, and `show_image: true`.

When the response says `image_updated: true`, the **Roborock Intelligent Cleaning historical route** image entity shows that run on its archived map. Its attributes identify the record and report route and mop-path point counts. Add a Picture card using that image entity to view it alongside the live map. The route can include transit and dock travel. Position-aware cleaning continuation remains a separate feature.

## Browse history and preview the planned area

The **Roborock Intelligent Cleaning run history** selector lists recent records. Selecting a run reads only that run and displays its recorded map in the historical route image entity when the robot has retained a path. Run `roborock_intelligent_cleaning.get_clean_summary` to refresh the list on demand.

The `roborock_intelligent_cleaning.show_planned_area` action previews a requested floor or list of room segments in the **Roborock Intelligent Cleaning planned area** image entity. Supply the verified cached floor name, cleaning mode and a plan key that identifies the displayed request. This action reads the native cache and issues no movement command. The shaded area represents the requested scope. The native robot applies its configured restrictions when it cleans.

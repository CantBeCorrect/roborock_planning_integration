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

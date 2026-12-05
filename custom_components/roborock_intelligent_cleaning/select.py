"""Browse recorded runs and choose a cached floor or room."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from roborock.exceptions import RoborockException

from .const import SIGNAL_HISTORICAL_ROUTE, SIGNAL_PLANNED_AREA, SIGNAL_RUN_HISTORY
from .planned_area import cached_map_options
from .records import summary_ids

_MAX_RECENT_RUNS = 30


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            CleaningRunSelect(entry),
            PlanSelect(entry, "floor"),
            PlanSelect(entry, "room"),
        ],
        update_before_add=True,
    )


class CachedOptionsSelect(SelectEntity):
    _attr_should_poll = True
    signals: tuple[str, ...]

    def __init__(self, entry, suffix):
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._options_by_label = {}

    @property
    def options(self):
        return list(self._options_by_label)

    async def async_added_to_hass(self):
        for signal in self.signals:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, signal.format(self._entry.entry_id), self._changed
                )
            )
        self._changed()

    async def async_update(self):
        self._refresh_options()

    @callback
    def _changed(self):
        self._refresh_options()
        self.async_write_ha_state()


def _run_label(record_id):
    return dt_util.as_local(datetime.fromtimestamp(record_id, tz=UTC)).strftime(
        "%d %b %Y, %H:%M:%S %Z%z"
    )


class CleaningRunSelect(CachedOptionsSelect):
    _attr_name = "Roborock Intelligent Cleaning run history"
    _attr_icon = "mdi:history"
    signals = (SIGNAL_RUN_HISTORY, SIGNAL_HISTORICAL_ROUTE)

    def __init__(self, entry):
        super().__init__(entry, "run_history")

    @property
    def extra_state_attributes(self):
        view = self._entry.runtime_data.history_view
        if view is None:
            return {"view_status": "choose_run"}
        attrs = {"record_id": view.record_id, "view_status": view.status}
        if view.record is not None:
            attrs.update(
                {
                    key: view.record[key]
                    for key in ("outcome", "duration_seconds", "area_m2")
                }
            )
        return attrs

    def _refresh_options(self):
        runtime = self._entry.runtime_data
        try:
            records = runtime.client.resolve().properties_api.clean_summary.records
            cached = summary_ids({"records": records}) if records else []
        except (HomeAssistantError, AttributeError, ValueError):
            cached = []
        ids = sorted(set(cached) | set(runtime.history_ids), reverse=True)[
            :_MAX_RECENT_RUNS
        ]
        view = runtime.history_view
        self._attr_current_option = _run_label(view.record_id) if view else None
        if view and view.record_id not in ids:
            ids.append(view.record_id)
        self._options_by_label = {_run_label(record_id): record_id for record_id in ids}

    async def async_select_option(self, option: str) -> None:
        record_id = self._options_by_label.get(option)
        if record_id is None:
            raise HomeAssistantError("This cleaning record is no longer listed")
        runtime = self._entry.runtime_data
        async with runtime.lock:
            try:
                await runtime.show_history(
                    self.hass, self._entry.entry_id, record_id, include_record=True
                )
            except (
                TimeoutError,
                RoborockException,
                HomeAssistantError,
                ValueError,
                AttributeError,
                TypeError,
            ):
                # The shared history view reports why the selected image is unavailable.
                pass


class PlanSelect(CachedOptionsSelect):
    signals = (SIGNAL_PLANNED_AREA,)

    def __init__(self, entry, kind):
        super().__init__(entry, f"planned_{kind}")
        self._kind = kind
        self._attr_name = f"Roborock Intelligent Cleaning preview {kind}"
        self._attr_icon = "mdi:floor-plan"

    def _refresh_options(self):
        runtime = self._entry.runtime_data
        try:
            maps = cached_map_options(runtime.client.resolve())
        except (HomeAssistantError, AttributeError):
            maps = {}
        area = runtime.planned_area
        flag = area.map_flag if area else None
        if self._kind == "floor":
            options = {
                f"{name} (map {map_flag})": map_flag
                for map_flag, (name, _) in maps.items()
            }
            current = flag
        else:
            options = {}
            if flag in maps:
                options = {"Entire floor": None}
                options.update(
                    {
                        f"{name} (room {segment})": segment
                        for segment, name in maps[flag][1].items()
                    }
                )
            current = None
            if area and not area.entire_floor:
                current = area.segment_ids[0] if len(area.segment_ids) == 1 else None
        self._options_by_label = options
        self._attr_current_option = next(
            (
                label
                for label, value in options.items()
                if value == current
                and (current is not None or (area and area.entire_floor))
            ),
            None,
        )

    async def async_select_option(self, option: str) -> None:
        runtime = self._entry.runtime_data
        area = runtime.planned_area
        requested_flag = area.map_flag if area else None
        try:
            async with asyncio.timeout(55), runtime.lock:
                self._refresh_options()
                area = runtime.planned_area
                if option not in self._options_by_label or (
                    self._kind == "room"
                    and (area is None or area.map_flag != requested_flag)
                ):
                    raise HomeAssistantError(
                        "This floor or room is no longer available"
                    )
                value = self._options_by_label[option]
                if self._kind == "floor":
                    flag, segments = value, None
                else:
                    flag, segments = (
                        requested_flag,
                        (value,) if value is not None else None,
                    )
                await runtime.show_plan(
                    self.hass,
                    self._entry.entry_id,
                    map_flag=flag,
                    plan_key=f"picker:{flag}:{value if segments else 'floor'}",
                    mode=area.mode if area else "vac_and_mop",
                    segments=segments,
                )
        except TimeoutError:
            raise HomeAssistantError("Roborock preview timed out") from None
        except (ValueError, IndexError, AttributeError, TypeError):
            raise HomeAssistantError(
                "Could not read the cached Roborock floor map"
            ) from None

"""Select a recent cleaning run and load its image on demand."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from functools import partial

from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from roborock.exceptions import RoborockException

from .const import SIGNAL_RUN_HISTORY
from .map_probe import probe
from .records import summary_ids

_MAX_RECENT_RUNS = 30


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([CleaningRunSelect(entry)], update_before_add=True)


class CleaningRunSelect(SelectEntity):
    """List timestamps locally and fetch record details only on selection."""

    _attr_name = "Roborock Intelligent Cleaning run history"
    _attr_icon = "mdi:history"
    _attr_should_poll = True

    def __init__(self, entry):
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_run_history"
        self._options_by_label = {}
        self._selected = {}
        self._selected_status = "choose_run"

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_RUN_HISTORY.format(self._entry.entry_id),
                self._history_updated,
            )
        )
        self._history_updated()

    @property
    def options(self):
        return list(self._options_by_label)

    @property
    def extra_state_attributes(self):
        return {**self._selected, "view_status": self._selected_status}

    async def async_update(self):
        self._refresh_options()

    @callback
    def _history_updated(self):
        self._refresh_options()
        self.async_write_ha_state()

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
        options = {
            dt_util.as_local(datetime.fromtimestamp(record_id, tz=UTC)).strftime(
                "%d %b %Y, %H:%M:%S %Z"
            ): record_id
            for record_id in ids
        }
        if self._attr_current_option and self._selected.get("record_id") is not None:
            options.setdefault(self._attr_current_option, self._selected["record_id"])
        self._options_by_label = options

    async def async_select_option(self, option: str) -> None:
        record_id = self._options_by_label.get(option)
        if record_id is None:
            raise HomeAssistantError("This cleaning record is no longer listed")
        runtime = self._entry.runtime_data
        entry_id = self._entry.entry_id
        async with runtime.lock:
            self._attr_current_option = option
            self._selected = {"record_id": record_id}
            self._selected_status = "loading"
            runtime.publish_route(self.hass, entry_id, None)
            self.async_write_ha_state()
            try:
                async with asyncio.timeout(55):
                    record = await runtime.client.record(record_id)
                    self._selected.update(
                        {
                            key: record[key]
                            for key in ("outcome", "duration_seconds", "area_m2")
                        }
                    )
                    raw = await runtime.client.historical_map(record_id)
                    result = await probe(
                        self.hass,
                        entry_id,
                        record_id,
                        raw,
                        False,
                        show_image=partial(runtime.publish_route, self.hass, entry_id),
                    )
                    self._selected_status = (
                        "map_ready" if result["image_updated"] else "map_unavailable"
                    )
            except (
                TimeoutError,
                RoborockException,
                HomeAssistantError,
                ValueError,
                AttributeError,
                TypeError,
            ):
                self._selected_status = (
                    "map_unavailable"
                    if "outcome" in self._selected
                    else "record_unavailable"
                )
            finally:
                self.async_write_ha_state()

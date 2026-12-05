"""Local diagnostics using the native Roborock integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
from typing import Any

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from roborock.exceptions import RoborockException

from .client import HistoryClient
from .const import (
    CONF_REGISTRY_ID,
    CONF_VACUUM,
    DOMAIN,
    SIGNAL_HISTORICAL_ROUTE,
    SIGNAL_PLANNED_AREA,
    SIGNAL_RUN_HISTORY,
)
from .ledger import PassLedger
from .ledger import schemas as ledger_schemas
from .map_probe import HistoricalRoute, probe
from .native import resolve, vacuum_entry
from .planned_area import PlannedArea, cached_map, render_planned_area
from .records import MAX_SUMMARY_IDS, timestamp

PLATFORMS = [Platform.SENSOR, Platform.IMAGE, Platform.SELECT]
_SERVICE_TIMEOUT = 55


@dataclass
class Runtime:
    """Track one configured device by its stable registry identity."""

    registry_id: str
    native_entry_id: str
    client: HistoryClient
    lock: asyncio.Lock
    ledger: PassLedger
    historical_route: HistoricalRoute | None = None
    planned_area: PlannedArea | None = None
    history_ids: tuple[int, ...] = ()

    @callback
    def publish_route(
        self, hass: HomeAssistant, entry_id: str, route: HistoricalRoute | None
    ) -> None:
        self.historical_route = route
        async_dispatcher_send(hass, SIGNAL_HISTORICAL_ROUTE.format(entry_id))

    @callback
    def publish_plan(
        self, hass: HomeAssistant, entry_id: str, area: PlannedArea | None
    ) -> None:
        self.planned_area = area
        async_dispatcher_send(hass, SIGNAL_PLANNED_AREA.format(entry_id))


def _timestamp(value: Any) -> int:
    try:
        return timestamp(value)
    except ValueError as err:
        raise vol.Invalid(str(err)) from None


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    runtimes: dict[str, str] = hass.data.setdefault(DOMAIN, {})
    required = {vol.Required(CONF_VACUUM): cv.entity_id}
    record = {**required, vol.Required("record_id"): _timestamp}
    schemas = {
        "get_clean_summary": required,
        "get_clean_record": record,
        "get_clean_detail": record,
        "get_room_mapping": required,
        "get_clean_record_map": {
            **record,
            vol.Optional("save_raw", default=False): cv.boolean,
            vol.Optional("show_image", default=False): cv.boolean,
        },
        "show_planned_area": {
            **required,
            vol.Required("floor"): vol.All(str, vol.Length(min=1, max=64)),
            vol.Required("plan_key"): vol.All(str, vol.Length(min=1, max=255)),
            vol.Required("mode"): vol.In(("vacuum", "mop", "vac_and_mop")),
            vol.Optional("segments"): vol.All(
                [vol.All(vol.Coerce(int), vol.Range(min=1, max=31))],
                vol.Length(min=1, max=31),
            ),
        },
        "verify_pass": {
            **required,
            vol.Required("started_at"): _timestamp,
            vol.Required("ended_at"): _timestamp,
            vol.Required("baseline_ids"): vol.All(
                [_timestamp], vol.Length(max=MAX_SUMMARY_IDS)
            ),
        },
    }

    schemas.update(ledger_schemas(required, _timestamp))

    async def handle(call: ServiceCall) -> dict:
        data = call.data
        entity = vacuum_entry(hass, data[CONF_VACUUM])
        entry_id = runtimes.get(entity.id)
        entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
        runtime = getattr(entry, "runtime_data", None)
        if not isinstance(runtime, Runtime):
            raise HomeAssistantError(
                "Add the vacuum to Roborock Intelligent Cleaning first"
            )
        client = runtime.client
        try:
            async with asyncio.timeout(_SERVICE_TIMEOUT), runtime.lock:
                if runtimes.get(entity.id) != entry_id:
                    raise HomeAssistantError(
                        "Roborock Intelligent Cleaning entry was unloaded"
                    )
                if call.service == "capture_pass":
                    return await runtime.ledger.capture(data)
                if call.service == "acknowledge_pass":
                    if (
                        state := hass.states.get(entity.entity_id)
                    ) is None or state.state != "cleaning":
                        raise HomeAssistantError(
                            "The native vacuum is not reporting cleaning"
                        )
                    return await runtime.ledger.acknowledge(
                        data["run_id"], data["started_at"]
                    )
                if call.service == "end_pass":
                    return await runtime.ledger.end(
                        data["run_id"], data["ended_at"], data["reason"]
                    )
                if call.service == "get_pass_ledger":
                    return runtime.ledger.get(data.get("run_id"))
                if call.service == "get_clean_summary":
                    summary = await client.summary()
                    runtime.history_ids = tuple(summary["record_ids"])
                    async_dispatcher_send(hass, SIGNAL_RUN_HISTORY.format(entry_id))
                    return summary
                if call.service == "get_clean_record":
                    return await client.record(data["record_id"])
                if call.service == "get_clean_detail":
                    return await client.detail(data["record_id"])
                if call.service == "get_room_mapping":
                    return await client.room_mapping()
                if call.service == "verify_pass":
                    return await client.verify(
                        data["started_at"], data["ended_at"], data["baseline_ids"]
                    )
                if call.service == "get_clean_record_map":
                    raw = await client.historical_map(data["record_id"])
                    return await probe(
                        hass,
                        entry_id,
                        data["record_id"],
                        raw,
                        data["save_raw"],
                        show_image=partial(runtime.publish_route, hass, entry_id)
                        if data["show_image"]
                        else None,
                    )
                if call.service == "show_planned_area":
                    try:
                        flag, raw = cached_map(client.resolve(), data["floor"])
                        area = await hass.async_add_executor_job(
                            render_planned_area,
                            raw,
                            flag,
                            data["floor"],
                            data["plan_key"],
                            tuple(data["segments"]) if "segments" in data else None,
                            data["mode"] != "vacuum",
                        )
                    except (HomeAssistantError, AttributeError, IndexError, ValueError):
                        runtime.publish_plan(hass, entry_id, None)
                        raise
                    runtime.publish_plan(hass, entry_id, area)
                    return {
                        "floor": area.floor,
                        "map_flag": area.map_flag,
                        "scope": "entire_floor" if area.entire_floor else "segments",
                        "segment_ids": list(area.segment_ids),
                    }
        except TimeoutError:
            raise HomeAssistantError("Roborock history request timed out") from None
        except ValueError:
            # Protocol validation raises fixed messages. Keep library errors private.
            raise HomeAssistantError(
                "Roborock history response or request was invalid"
            ) from None
        except RoborockException:
            raise HomeAssistantError(
                "Roborock history RPC failed over the local connection"
            ) from None
        except (AttributeError, TypeError):
            raise HomeAssistantError(
                "Native Roborock client is incompatible with the history adapter"
            ) from None
        raise HomeAssistantError("Unsupported history action")

    for name, schema in schemas.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handle,
            schema=vol.Schema(schema),
            supports_response=SupportsResponse.ONLY,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry[Runtime]) -> None:
    try:
        entity = vacuum_entry(
            hass, entry.data.get(CONF_REGISTRY_ID) or entry.data[CONF_VACUUM]
        )
        resolve(hass, entity.id)
    except HomeAssistantError as err:
        raise ConfigEntryNotReady(str(err)) from None

    runtimes = hass.data[DOMAIN]
    if entity.id in runtimes:
        raise ConfigEntryNotReady("This vacuum is already configured")
    if CONF_REGISTRY_ID not in entry.data:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REGISTRY_ID: entity.id}
        )
    client = HistoryClient(partial(resolve, hass, entity.id))
    lock = asyncio.Lock()
    ledger = PassLedger(hass, entry, client, lock)
    await ledger.load()
    entry.runtime_data = Runtime(
        entity.id, entity.config_entry_id, client, lock, ledger
    )
    runtimes[entity.id] = entry.entry_id
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        runtimes.pop(entity.id)
        raise
    ledger.resume()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry[Runtime]) -> None:
    runtime = entry.runtime_data
    async with runtime.lock:
        await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
        hass.data[DOMAIN].pop(runtime.registry_id, None)
    await runtime.ledger.stop()

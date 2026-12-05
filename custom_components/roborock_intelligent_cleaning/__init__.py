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
    SIGNAL_REMAINING_COVERAGE,
    SIGNAL_RUN_HISTORY,
)
from .coverage import Zone
from .coverage_collection import MAX_SAMPLES, CollectionSettings, CoverageCollection
from .coverage_preview import CoveragePreview, render_remaining_coverage
from .ledger import ZONES_SCHEMA, PassLedger
from .ledger import schemas as ledger_schemas
from .map_probe import HistoricalRoute, probe
from .native import BrokerUnavailable, resolve, vacuum_entry
from .planned_area import (
    PlannedArea,
    cached_map,
    cached_map_options,
    map_layout,
    render_planned_area,
)
from .records import MAX_SUMMARY_IDS, timestamp

PLATFORMS = [Platform.SENSOR, Platform.IMAGE, Platform.SELECT]
_SERVICE_TIMEOUT = 55


@dataclass
class HistoryView:
    record_id: int
    status: str
    record: dict[str, Any] | None = None
    route: HistoricalRoute | None = None


@dataclass
class Runtime:
    """Track one configured device by its stable registry identity."""

    registry_id: str
    native_entry_id: str
    client: HistoryClient
    lock: asyncio.Lock
    ledger: PassLedger
    history_view: HistoryView | None = None
    planned_area: PlannedArea | None = None
    coverage_preview: CoveragePreview | None = None
    coverage_collection: CoverageCollection | None = None
    history_ids: tuple[int, ...] = ()

    @property
    def historical_route(self) -> HistoricalRoute | None:
        return self.history_view.route if self.history_view else None

    async def show_history(
        self,
        hass: HomeAssistant,
        entry_id: str,
        record_id: int,
        *,
        save_raw: bool = False,
        include_record: bool = False,
    ) -> dict[str, Any]:
        signal = SIGNAL_HISTORICAL_ROUTE.format(entry_id)
        view = self.history_view = HistoryView(record_id, "loading")
        async_dispatcher_send(hass, signal)
        try:
            if include_record:
                try:
                    async with asyncio.timeout(22):
                        view.record = await self.client.record(record_id)
                except (
                    TimeoutError,
                    RoborockException,
                    HomeAssistantError,
                    ValueError,
                    AttributeError,
                    TypeError,
                ):
                    pass
            async with asyncio.timeout(30):
                raw = await self.client.historical_map(record_id)
                result, view.route = await probe(
                    hass, entry_id, record_id, raw, save_raw, show_image=True
                )
            if view.route is not None:
                view.status = "map_ready"
            elif not result["parsed"]:
                view.status = "map_parse_failed"
            elif not result["has_path"]:
                view.status = "no_recorded_path"
            else:
                view.status = "map_image_unavailable"
            return result
        except BrokerUnavailable as err:
            view.status = err.status
            raise
        except TimeoutError:
            view.status = "map_timed_out"
            raise
        finally:
            if view.status == "loading":
                view.status = "map_unavailable"
            async_dispatcher_send(hass, signal)

    @callback
    def publish_plan(
        self, hass: HomeAssistant, entry_id: str, area: PlannedArea | None
    ) -> None:
        self.planned_area = area
        async_dispatcher_send(hass, SIGNAL_PLANNED_AREA.format(entry_id))

    async def show_plan(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        plan_key: str,
        mode: str = "vac_and_mop",
        map_flag: int | None = None,
        floor: str | None = None,
        segments: tuple[int, ...] | None = None,
        zones: tuple[Zone, ...] = (),
    ) -> PlannedArea:
        self.publish_plan(hass, entry_id, None)
        if segments is not None and zones:
            raise HomeAssistantError("Specify room segments or zones for one preview")
        flag, name, raw = cached_map(self.client.resolve(), floor, map_flag)
        area = await hass.async_add_executor_job(
            render_planned_area, raw, flag, name, plan_key, segments, mode, zones
        )
        self.publish_plan(hass, entry_id, area)
        return area

    @callback
    def publish_coverage(
        self, hass: HomeAssistant, entry_id: str, preview: CoveragePreview | None
    ) -> None:
        self.coverage_preview = preview
        async_dispatcher_send(hass, SIGNAL_REMAINING_COVERAGE.format(entry_id))

    async def start_coverage(
        self, hass: HomeAssistant, entry_id: str, settings: CollectionSettings
    ) -> dict[str, Any]:
        if self.coverage_collection is not None and self.coverage_collection.running:
            raise HomeAssistantError("A coverage collection is already in progress")
        coordinator = self.client.resolve()
        status = coordinator.properties_api.status
        flag = status.current_map
        if flag is None:
            raise HomeAssistantError(
                "Coverage collection requires a known active floor"
            )
        _, name, raw = cached_map(coordinator, None, flag)
        revision, _ = await hass.async_add_executor_job(map_layout, raw)
        if status.current_map != flag:
            raise HomeAssistantError(
                "The active floor changed while starting coverage collection"
            )
        self.coverage_collection = CoverageCollection(
            hass,
            coordinator,
            flag,
            name,
            revision,
            raw,
            settings,
            partial(self.publish_coverage, hass, entry_id),
        )
        self.publish_coverage(hass, entry_id, None)
        return self.coverage_collection.result()


def _timestamp(value: Any) -> int:
    try:
        return timestamp(value)
    except ValueError as err:
        raise vol.Invalid(str(err)) from None


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    runtimes: dict[str, str] = hass.data.setdefault(DOMAIN, {})
    required = {vol.Required(CONF_VACUUM): cv.entity_id}
    record = {**required, vol.Required("record_id"): _timestamp}
    flag = vol.All(int, vol.Range(min=0, max=2**31 - 1))
    radius = vol.All(vol.Coerce(float), vol.Range(min=1, max=500))
    position_error = vol.All(vol.Coerce(float), vol.Range(min=0, max=500))
    coverage_settings = {
        vol.Required("mode"): vol.In(("vacuum", "mop")),
        vol.Required("zone_limit"): vol.All(int, vol.Range(min=1, max=5)),
        vol.Required("minimum_side_mm"): vol.All(int, vol.Range(min=1, max=5000)),
    }
    sample = {
        vol.Required("x_mm"): vol.All(
            vol.Coerce(float), vol.Range(min=-100_000, max=100_000)
        ),
        vol.Required("y_mm"): vol.All(
            vol.Coerce(float), vol.Range(min=-100_000, max=100_000)
        ),
        vol.Required("radius_mm"): radius,
        vol.Required("position_error_mm"): position_error,
    }
    schemas = {
        "get_clean_summary": required,
        "get_clean_record": record,
        "get_clean_detail": record,
        "get_room_mapping": required,
        "get_cached_floors": required,
        "get_clean_record_map": {
            **record,
            vol.Optional("save_raw", default=False): cv.boolean,
            vol.Optional("show_image", default=False): cv.boolean,
        },
        "show_planned_area": {
            **required,
            vol.Optional("floor"): vol.All(str, vol.Length(min=1, max=64)),
            vol.Optional("map_flag"): flag,
            vol.Required("plan_key"): vol.All(str, vol.Length(min=1, max=255)),
            vol.Required("mode"): vol.In(("vacuum", "mop", "vac_and_mop")),
            vol.Optional("segments"): vol.All(
                [vol.All(vol.Coerce(int), vol.Range(min=1, max=31))],
                vol.Length(min=1, max=31),
            ),
            vol.Optional("zones"): ZONES_SCHEMA,
        },
        "show_remaining_coverage": {
            **required,
            **coverage_settings,
            vol.Required("map_flag"): flag,
            vol.Required("map_revision"): vol.Match(r"^[a-f0-9]{64}$"),
            vol.Required("verified_samples"): vol.All(
                [sample], vol.Length(max=MAX_SAMPLES)
            ),
        },
        "start_coverage_collection": {
            **required,
            **coverage_settings,
            vol.Required("radius_mm"): radius,
            vol.Required("position_error_mm"): position_error,
        },
        "stop_coverage_collection": required,
        "get_coverage_collection": required,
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
                    state = hass.states.get(entity.entity_id)
                    return await runtime.ledger.acknowledge(
                        data["run_id"],
                        data["started_at"],
                        cleaning=state is not None and state.state == "cleaning",
                    )
                if call.service == "end_pass":
                    return await runtime.ledger.end(
                        data["run_id"], data["ended_at"], data["reason"]
                    )
                if call.service == "get_pass_ledger":
                    return runtime.ledger.get(data.get("run_id"))
                if call.service == "recheck_pass_history":
                    return await runtime.ledger.recheck_history(data["run_id"])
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
                if call.service == "get_cached_floors":
                    maps = cached_map_options(client.resolve())
                    return {
                        "floors": [
                            {
                                "map_flag": flag,
                                "name": name,
                                "rooms": [
                                    {"segment_id": segment, "name": room}
                                    for segment, room in sorted(rooms.items())
                                ],
                            }
                            for flag, (name, rooms) in maps.items()
                        ]
                    }
                if call.service == "verify_pass":
                    return await client.verify(
                        data["started_at"], data["ended_at"], data["baseline_ids"]
                    )
                if call.service == "get_clean_record_map":
                    if data["show_image"]:
                        return await runtime.show_history(
                            hass, entry_id, data["record_id"], save_raw=data["save_raw"]
                        )
                    raw = await client.historical_map(data["record_id"])
                    result, _ = await probe(
                        hass,
                        entry_id,
                        data["record_id"],
                        raw,
                        data["save_raw"],
                    )
                    return result
                if call.service == "show_planned_area":
                    area = await runtime.show_plan(
                        hass,
                        entry_id,
                        floor=data.get("floor"),
                        map_flag=data.get("map_flag"),
                        plan_key=data["plan_key"],
                        segments=tuple(data["segments"])
                        if "segments" in data
                        else None,
                        mode=data["mode"],
                        zones=tuple(tuple(zone) for zone in data.get("zones", ())),
                    )
                    return {
                        "floor": area.floor,
                        "map_flag": area.map_flag,
                        "map_revision": area.map_revision,
                        "scope": area.scope,
                        "segment_ids": list(area.segment_ids),
                        "zones": [list(zone) for zone in area.zones],
                    }
                if call.service == "show_remaining_coverage":
                    runtime.publish_coverage(hass, entry_id, None)
                    flag, name, raw = cached_map(
                        client.resolve(), None, data["map_flag"]
                    )
                    preview = await hass.async_add_executor_job(
                        render_remaining_coverage,
                        raw,
                        flag,
                        name,
                        data["map_revision"],
                        data["mode"],
                        data["verified_samples"],
                        data["zone_limit"],
                        data["minimum_side_mm"],
                    )
                    runtime.publish_coverage(hass, entry_id, preview)
                    return dict(preview.attributes)
                if call.service == "start_coverage_collection":
                    settings = CollectionSettings(
                        mode=data["mode"],
                        radius_mm=data["radius_mm"],
                        position_error_mm=data["position_error_mm"],
                        zone_limit=data["zone_limit"],
                        minimum_side_mm=data["minimum_side_mm"],
                    )
                    return await runtime.start_coverage(hass, entry_id, settings)
                if call.service == "stop_coverage_collection":
                    collection = runtime.coverage_collection
                    return await collection.stop() if collection else {"status": "idle"}
                if call.service == "get_coverage_collection":
                    collection = runtime.coverage_collection
                    return collection.result() if collection else {"status": "idle"}
        except TimeoutError:
            raise HomeAssistantError("Roborock request timed out") from None
        except (ValueError, IndexError):
            # Protocol validation raises fixed messages. Keep library errors private.
            raise HomeAssistantError(
                "Roborock response or request was invalid"
            ) from None
        except RoborockException:
            raise HomeAssistantError(
                "Roborock history RPC failed over the local connection"
            ) from None
        except (AttributeError, TypeError):
            raise HomeAssistantError(
                "Native Roborock client is incompatible with the history adapter"
            ) from None
        raise HomeAssistantError("Unsupported Roborock action")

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
    if runtime.coverage_collection is not None:
        await runtime.coverage_collection.async_close()

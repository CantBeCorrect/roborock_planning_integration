"""Exercise the local adapter and Home Assistant actions without a robot."""

import asyncio
import struct
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import probatio as vol
import yaml
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from PIL import Image
from roborock.data.v1.v1_code_mappings import RoborockStateCode as State
from roborock.devices.traits.v1.clean_summary import CleanRecordConverter
from roborock.devices.traits.v1.home import HomeTrait
from roborock.devices.traits.v1.map_content import MapContentTrait
from roborock.roborock_typing import RoborockCommand
from vacuum_map_parser_roborock.map_data_parser import RoborockBlockType

from custom_components import roborock_intelligent_cleaning as component
from custom_components.roborock_intelligent_cleaning import (
    client,
    ledger,
    map_probe,
    map_trail,
    native,
)
from custom_components.roborock_intelligent_cleaning.coverage import (
    Coverage,
    Grid,
    Layout,
    remaining_zones,
)
from custom_components.roborock_intelligent_cleaning.planned_area import (
    map_layout,
    parse_floor,
)
from custom_components.roborock_intelligent_cleaning.records import (
    match_record,
    normalize_record,
)
from custom_components.roborock_intelligent_cleaning.select import (
    CleaningRunSelect,
    PlanSelect,
)

RECORD_ID = 1_700_000_000
VACUUM = "vacuum.test"
COVERAGE_REQUEST = {
    "mode": "vacuum",
    "radius_mm": 120,
    "position_error_mm": 25,
    "zone_limit": 1,
    "minimum_side_mm": 500,
}


def block(kind, payload, extra=b""):
    return (
        struct.pack("<HHI", kind.value, 8 + len(extra), len(payload)) + extra + payload
    )


def floor_map(*, pose=False, restricted=False):
    header = bytearray(20)
    struct.pack_into("<H", header, 2, 20)
    raster = bytes([15] * 16 + [23] * 16)
    raw = bytes(header) + block(
        RoborockBlockType.IMAGE, raster, struct.pack("<IIII", 4, 2, 4, 8)
    )
    if pose:
        raw += block(RoborockBlockType.ROBOT_POSITION, struct.pack("<II", 130, 230))
    if restricted:
        area = struct.pack("<HHHHHHHH", 100, 200, 200, 200, 200, 300, 100, 300)
        raw += block(RoborockBlockType.NO_MOPPING_AREAS, area, struct.pack("<I", 1))
    return raw


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.hass = HomeAssistant(config.name)
        self.entry = SimpleNamespace(entry_id="entry")
        self.raw = floor_map()
        self.rooms = [
            SimpleNamespace(segment_id=1, name="Kitchen"),
            SimpleNamespace(segment_id=2, name="Hall"),
        ]
        home = SimpleNamespace(
            home_map_info={
                key: SimpleNamespace(name="Floor", rooms=self.rooms) for key in (0, 1)
            },
            home_map_content={
                key: SimpleNamespace(raw_api_response=self.raw) for key in (0, 1)
            },
        )
        self.home = home
        self.native_status = SimpleNamespace(
            state=State.idle,
            current_map=0,
            in_cleaning=0,
            clean_area=0,
            current_cleaning_mode_name="vacuum",
            is_locating=0,
            error_code=0,
            in_returning=0,
        )
        self.native_listener = None
        coordinator = SimpleNamespace(
            properties_api=SimpleNamespace(
                home=home,
                status=self.native_status,
                clean_summary=SimpleNamespace(records=[RECORD_ID]),
            ),
            async_add_listener=self.listen_to_native,
            last_update_success=True,
        )
        fake = SimpleNamespace(
            resolve=lambda: coordinator,
            historical_map=AsyncMock(return_value=self.raw),
            record=AsyncMock(
                return_value={
                    "outcome": "completed",
                    "duration_seconds": 30,
                    "area_m2": 1,
                }
            ),
            summary=AsyncMock(return_value={"record_ids": []}),
            verify=AsyncMock(),
        )
        lock = asyncio.Lock()
        pass_ledger = ledger.PassLedger(self.hass, self.entry, fake, lock)
        self.runtime = component.Runtime("registry", "native", fake, lock, pass_ledger)
        self.entry.runtime_data = self.runtime
        self.hass.config_entries = SimpleNamespace(async_get_entry=lambda _: self.entry)
        await component.async_setup(self.hass, {})
        self.hass.data[component.DOMAIN]["registry"] = self.entry.entry_id
        request_entity = SimpleNamespace(id="registry", entity_id=VACUUM)
        patcher = patch.object(component, "vacuum_entry", return_value=request_entity)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        if self.runtime.coverage_collection is not None:
            await self.runtime.coverage_collection.async_close()
        await self.hass.async_block_till_done()
        await self.hass.async_stop(force=True)

    def listen_to_native(self, callback):
        self.native_listener = callback
        return lambda: setattr(self, "native_listener", None)

    async def report_live_position(self, x, area, *, mop=False, restricted=False):
        raw = floor_map(restricted=restricted) + block(
            RoborockBlockType.ROBOT_POSITION, struct.pack("<II", x, 275)
        )
        raw += block(
            RoborockBlockType.PATH,
            struct.pack("<HH", x, 275),
            struct.pack("<III", 1, 4, 0),
        )
        if mop:
            raw += block(RoborockBlockType.MOP_PATH, b"\x01")
        self.home.home_map_content[0] = SimpleNamespace(
            raw_api_response=raw, map_data=parse_floor(raw, None, mop=False)
        )
        self.native_status.clean_area = area
        self.native_listener()
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def call(self, action, **data):
        return await self.hass.services.async_call(
            component.DOMAIN,
            action,
            {component.CONF_VACUUM: VACUUM, **data},
            blocking=True,
            return_response=True,
        )

    async def test_high_contrast_trail_repaints_cached_maps_and_restores_on_unload(self):
        raw = floor_map() + block(
            RoborockBlockType.PATH,
            struct.pack("<HHHH", 150, 240, 425, 310),
            struct.pack("<III", 2, 4, 0),
        )
        trait = MapContentTrait()
        original_converter = trait.converter
        original_frame = await original_converter.async_parse_map_content(raw)
        trait.raw_api_response = raw
        trait.image_content = original_frame.image_content
        trait.map_data = original_frame.map_data
        self.home._home_map_content = self.home.home_map_content = {0: original_frame}
        coordinator = self.runtime.client.resolve()
        coordinator.properties_api.map_content = trait
        coordinator.config_entry = SimpleNamespace(
            entry_id="native",
            state=ConfigEntryState.LOADED,
            async_on_state_change=lambda _callback: lambda: None,
        )
        coordinator.async_update_listeners = Mock()
        self.hass.config_entries.async_get_entry = lambda _id: coordinator.config_entry
        unload_callbacks = []
        self.entry.async_on_unload = unload_callbacks.append
        self.entry.async_create_background_task = (
            lambda hass, coro, name: hass.async_create_background_task(coro, name)
        )

        map_trail.async_enable_high_contrast_trail(self.hass, self.entry)
        await self.hass.async_block_till_done(wait_background_tasks=True)
        styled = self.home.home_map_content[0]
        with Image.open(BytesIO(styled.image_content)) as image:
            pixels = set(image.get_flattened_data())
        self.assertIn((250, 247, 237, 255), pixels)
        self.assertIn((38, 50, 56, 255), pixels)
        self.assertIn((133, 193, 233, 255), pixels)
        self.assertEqual(styled.map_data.calibration(), original_frame.map_data.calibration())
        self.assertEqual(trait.image_content, styled.image_content)
        coordinator.async_update_listeners.assert_called_once()

        for cleanup in reversed(unload_callbacks):
            if result := cleanup():
                await result
        self.assertIs(trait.converter, original_converter)
        self.assertEqual(self.home.home_map_content[0].image_content, original_frame.image_content)
        self.assertEqual(trait.image_content, original_frame.image_content)

    def entity(self, item):
        item.hass = self.hass
        item.async_write_ha_state = Mock()
        return item

    async def test_history_metadata_failure_and_mop_only_route(self):
        picker = self.entity(CleaningRunSelect(self.entry))
        await picker.async_added_to_hass()
        self.runtime.client.record.side_effect = ValueError("different firmware")
        route_data = SimpleNamespace(
            path=None,
            mop_path=SimpleNamespace(path=[[(10, 10), (20, 20)]]),
            additional_parameters={},
            rooms={},
        )
        content = SimpleNamespace(map_data=route_data, image_content=b"png")
        converter = SimpleNamespace(
            async_parse_map_content=AsyncMock(return_value=content)
        )
        with patch.object(map_probe, "MapContentConverter", return_value=converter):
            await picker.async_select_option(picker.options[0])
            await self.hass.async_block_till_done()
            self.assertEqual(picker.extra_state_attributes["view_status"], "map_ready")
            self.assertEqual(self.runtime.historical_route.mop_path_points, 2)
            route_data.mop_path = None
            result = await self.call(
                "get_clean_record_map", record_id=RECORD_ID + 1, show_image=True
            )
        await self.hass.async_block_till_done()
        self.assertFalse(result["image_updated"])
        self.assertIsNone(self.runtime.historical_route)
        self.assertEqual(picker.extra_state_attributes["record_id"], RECORD_ID + 1)
        self.assertEqual(
            picker.extra_state_attributes["view_status"], "no_recorded_path"
        )
        self.assertIn(picker.current_option, picker.options)

    async def test_missing_local_broker_is_reported_in_history(self):
        picker = self.entity(CleaningRunSelect(self.entry))
        await picker.async_added_to_hass()
        self.runtime.client.historical_map.side_effect = native.BrokerUnavailable(
            "broker_disconnected", "Native MQTT broker is disconnected"
        )
        await picker.async_select_option(picker.options[0])
        self.assertEqual(
            picker.extra_state_attributes["view_status"], "broker_disconnected"
        )
        self.assertIsNone(self.runtime.historical_route)

    async def test_exact_acknowledgement_retry_after_docking(self):
        await self.call(
            "capture_pass",
            run_id="retry",
            phase="vacuum",
            mode="vacuum",
            scope={"kind": "entire_floor"},
        )
        started_at = int(time())
        self.hass.states.async_set(VACUUM, "cleaning")
        first = await self.call(
            "acknowledge_pass", run_id="retry", started_at=started_at
        )
        self.hass.states.async_set(VACUUM, "docked")
        self.assertEqual(
            await self.call("acknowledge_pass", run_id="retry", started_at=started_at),
            first,
        )
        with self.assertRaisesRegex(HomeAssistantError, "not reporting cleaning"):
            await self.call(
                "acknowledge_pass", run_id="retry", started_at=started_at + 1
            )

    async def test_trace_payload_degrades_to_ledger_only_without_a_planned_map(self):
        run_id = "rr_20261101093000000001"
        captured = await self.call(
            "capture_pass",
            run_id=run_id,
            phase="deep_vacuum",
            mode="vacuum",
            scope={"kind": "entire_floor"},
        )
        result = await self.call(
            "start_coverage_collection",
            run_id=run_id,
            automatic_restart=False,
            **COVERAGE_REQUEST,
        )
        self.assertEqual(
            result,
            {
                "status": "unavailable",
                "run_id": run_id,
                "reason": "planned_map_unverified",
            },
        )
        self.assertEqual(await self.call("get_pass_ledger", run_id=run_id), captured)
        self.assertFalse(captured["completion_credit"])
        self.assertIsNone(self.native_listener)

    async def test_coverage_session_is_scoped_and_aborted_by_its_own_pass(self):
        for mode, reason in (
            ("vac_and_mop", "combined_mode_unsupported"),
            ("vacuum", "unknown_pass"),
        ):
            result = await self.call(
                "start_coverage_collection",
                **(COVERAGE_REQUEST | {"mode": mode, "run_id": "missing"}),
            )
            self.assertEqual(result["reason"], reason)
        with self.assertRaises((vol.Invalid, HomeAssistantError)):
            await self.call(
                "start_coverage_collection", run_id="invalid\n", **COVERAGE_REQUEST
            )
        with self.assertRaises((vol.Invalid, HomeAssistantError)):
            await self.call(
                "start_coverage_collection", **(COVERAGE_REQUEST | {"mode": "other"})
            )
        rejected = await self.call(
            "start_coverage_collection", automatic_restart=True, **COVERAGE_REQUEST
        )
        self.assertEqual(rejected["reason"], "automatic_restart_unsupported")
        old = await self.call(
            "capture_pass",
            run_id="unrelated",
            phase="vacuum",
            mode="vacuum",
            scope={"kind": "entire_floor"},
        )
        await self.call(
            "end_pass",
            run_id="unrelated",
            ended_at=old["captured_at"],
            reason="aborted",
        )
        revision, _ = map_layout(self.raw)
        captured = await self.call(
            "capture_pass",
            run_id="tracked",
            phase="vacuum",
            mode="vacuum",
            scope={"kind": "entire_floor", "map_flag": 0, "map_revision": revision},
        )
        self.native_status.current_map = 1
        mismatch = await self.call(
            "start_coverage_collection", run_id="tracked", **COVERAGE_REQUEST
        )
        self.assertEqual(mismatch["reason"], "map_mismatch")
        self.native_status.current_map = 0
        started = await self.call(
            "start_coverage_collection", run_id="tracked", **COVERAGE_REQUEST
        )
        self.assertEqual(started["status"], "waiting_for_cleaning")
        self.assertEqual(started["run_id"], "tracked")
        self.assertEqual(started["map_revision"], revision)
        self.assertEqual(
            await self.call(
                "start_coverage_collection", run_id="tracked", **COVERAGE_REQUEST
            ),
            started,
        )
        self.assertEqual(
            (await self.call("stop_coverage_collection", run_id="unrelated"))["reason"],
            "collection_not_found",
        )
        await self.call(
            "end_pass",
            run_id="unrelated",
            ended_at=old["captured_at"],
            reason="aborted",
        )
        self.assertIsNotNone(self.native_listener)
        ended = await self.call(
            "end_pass",
            run_id="tracked",
            ended_at=captured["captured_at"],
            reason="aborted",
        )
        self.assertEqual(ended["status"], "aborted")
        self.assertFalse(ended["completion_credit"])
        self.assertIsNone(self.native_listener)

    async def test_service_descriptions_match_registered_actions(self):
        definitions = yaml.safe_load(
            Path(component.__file__).with_name("services.yaml").read_text()
        )
        registered = self.hass.services.async_services()[component.DOMAIN]
        self.assertEqual(set(definitions), set(registered))
        for name, description in definitions.items():
            self.assertEqual(
                set(description["fields"]),
                {str(key) for key in registered[name].schema.schema},
                name,
            )

    async def test_recheck_persists_late_history_and_preserves_a_match_during_transport_failure(
        self,
    ):
        started = int(time()) - 240
        ended = started + 30
        original = dict(
            run_id="late",
            captured_at=started,
            started_at=started,
            ended_at=ended,
            end_reason="ended",
            baseline_ids=[started - 1],
            history_deadline=ended + 110,
            status="unverified",
            scope_verified=False,
            completion_credit=False,
            history={"history_status": "no_match"},
        )
        await self.runtime.ledger.save(original)
        verify = self.runtime.client.verify
        record = {
            "record_id": started,
            "begin": started,
            "end": ended,
            "outcome": "completed",
        }
        ambiguous = match_record(
            [record, {**record, "record_id": started + 1}], started, ended, []
        )
        matched = match_record([record], started, ended, [])
        verify.side_effect = [ambiguous, matched, HomeAssistantError("Disconnected")]
        first = await self.call("recheck_pass_history", run_id="late")
        self.assertEqual(first["history"]["history_status"], "multiple_matches")
        second = await self.call("recheck_pass_history", run_id="late")
        self.assertEqual(second["history"]["record"], record)
        self.assertFalse(second["completion_credit"])
        self.assertEqual(second["status"], "unverified")
        after_error = await self.call("recheck_pass_history", run_id="late")
        self.assertEqual(
            after_error["history_recheck"]["history_status"], "transport_unavailable"
        )
        self.assertEqual(after_error["history"]["record"], record)
        self.assertEqual(await self.call("get_pass_ledger", run_id="late"), after_error)
        verify.assert_awaited_with(started, ended, [started - 1])

    async def start_coverage(self, mode="vacuum"):
        return await self.call(
            "start_coverage_collection",
            mode=mode,
            radius_mm=120,
            position_error_mm=5,
            zone_limit=3,
            minimum_side_mm=50,
        )

    async def test_native_coverage_ignores_stale_frames_and_transit_and_previews_after_run(
        self,
    ):
        started = await self.start_coverage()
        self.assertEqual(started["status"], "waiting_for_cleaning")
        self.native_status.state, self.native_status.in_cleaning = State.cleaning, 1
        await self.report_live_position(125, 10)
        await self.report_live_position(
            125, 20
        )  # Area changed, map frame stayed identical.
        self.assertEqual(
            (await self.call("get_coverage_collection"))["sample_count"], 0
        )
        await self.report_live_position(175, 30)
        self.native_status.state = State.returning_home
        await self.report_live_position(225, 40)
        self.assertEqual(
            (await self.call("get_coverage_collection"))["sample_count"], 1
        )
        self.native_status.state, self.native_status.in_cleaning = State.charging, 0
        self.native_listener()
        await self.hass.async_block_till_done(wait_background_tasks=True)
        self.assertIsNone(self.native_listener)
        self.assertEqual(
            (await self.call("get_coverage_collection"))["status"], "complete"
        )
        attrs = self.runtime.coverage_preview.attributes
        self.assertEqual(attrs["source"], "native_observations")
        self.assertEqual(attrs["observed_cells"], 1)

    async def test_native_mop_coverage_requires_mop_path_and_matching_revision(self):
        await self.start_coverage("mop")
        self.native_status.state, self.native_status.in_cleaning = State.cleaning, 1
        self.native_status.current_cleaning_mode_name = "vac_and_mop"
        await self.report_live_position(125, 10, mop=True)
        await self.report_live_position(175, 20, mop=False)
        self.assertEqual(
            (await self.call("get_coverage_collection"))["sample_count"], 0
        )
        await self.report_live_position(225, 30, mop=True)
        self.assertEqual(
            (await self.call("get_coverage_collection"))["sample_count"], 1
        )
        await self.report_live_position(275, 40, mop=True, restricted=True)
        self.assertIsNone(self.native_listener)
        self.assertEqual(
            (await self.call("stop_coverage_collection"))["status"], "map_changed"
        )
        self.assertIsNone(self.runtime.coverage_preview)

    async def test_cached_picker_works_with_duplicate_floor_names(self):
        listed = await self.call("get_cached_floors")
        self.assertEqual(
            listed["floors"][1]["rooms"][0], {"segment_id": 1, "name": "Kitchen"}
        )
        floor = self.entity(PlanSelect(self.entry, "floor"))
        room = self.entity(PlanSelect(self.entry, "room"))
        await floor.async_added_to_hass()
        await room.async_added_to_hass()
        await floor.async_select_option("Floor (map 1)")
        await self.hass.async_block_till_done()
        self.assertIn("Kitchen (room 1)", room.options)
        await room.async_select_option("Kitchen (room 1)")
        self.assertEqual(self.runtime.planned_area.map_flag, 1)
        self.assertEqual(self.runtime.planned_area.segment_ids, (1,))

    async def test_zone_preview_and_coverage_action(self):
        planned = await self.call(
            "show_planned_area",
            plan_key="plan",
            mode="vacuum",
            map_flag=0,
            zones=[[100, 200, 200, 300, 1]],
        )
        self.assertEqual(planned["scope"], "zones")
        image = Image.open(BytesIO(self.runtime.planned_area.png))
        self.assertEqual(image.getpixel((0, 3))[:3], (25, 167, 130))
        self.assertEqual(image.getpixel((2, 3))[:3], (74, 84, 99))
        verified_samples = [
            {"x_mm": 125, "y_mm": 225, "radius_mm": 37, "position_error_mm": 1}
        ]
        data = dict(
            map_flag=0,
            map_revision=planned["map_revision"],
            mode="vacuum",
            verified_samples=verified_samples,
            zone_limit=3,
            minimum_side_mm=50,
        )
        result = await self.call("show_remaining_coverage", **data)
        self.assertEqual((result["observed_cells"], result["remaining_cells"]), (1, 31))
        self.assertEqual(result["cells_outside_zones"], 0)
        self.assertIsNotNone(self.runtime.coverage_preview)
        self.home.home_map_content[0].raw_api_response = floor_map(restricted=True)
        with self.assertRaisesRegex(
            HomeAssistantError, "different cached floor revision"
        ):
            await self.call("show_remaining_coverage", **data)
        self.assertIsNone(self.runtime.coverage_preview)

    async def test_mop_coverage_excludes_stored_no_mop_area(self):
        raw = floor_map(restricted=True)
        self.home.home_map_content[0].raw_api_response = raw
        common = dict(
            map_flag=0,
            map_revision=map_layout(raw)[0],
            verified_samples=[],
            zone_limit=3,
            minimum_side_mm=50,
        )
        mop = await self.call("show_remaining_coverage", mode="mop", **common)
        vacuum = await self.call("show_remaining_coverage", mode="vacuum", **common)
        self.assertLess(mop["remaining_cells"], vacuum["remaining_cells"])


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_map_refresh_updates_only_the_moving_vacuums_active_floor(self):
        status = SimpleNamespace(state=State.idle, current_map=0, is_locating=0)
        map_trait = MapContentTrait()
        home = HomeTrait(status, SimpleNamespace(map_info=None), map_trait, None, None)
        home._home_map_info = {0: object(), 1: object()}
        baseline = await map_trait.converter.async_parse_map_content(floor_map())
        home._home_map_content = {0: baseline, 1: baseline}
        coordinator = SimpleNamespace(
            properties_api=SimpleNamespace(home=home, status=status, map_content=map_trait),
            config_entry=SimpleNamespace(state=ConfigEntryState.LOADED),
            last_update_success=True,
            last_home_update=None,
            async_update_listeners=Mock(),
        )
        transport = native.NativeTransport(coordinator)
        moving_frame = floor_map(pose=True)
        read_map = AsyncMock(return_value=moving_frame)
        with patch.object(transport, "_read_map", read_map):
            await transport.refresh_live_map()
            read_map.assert_not_awaited()

            status.state = State.cleaning
            await transport.refresh_live_map()
            read_map.assert_awaited_once_with(RoborockCommand.GET_MAP_V1)
            frame = home.home_map_content[0]
            self.assertEqual(frame.raw_api_response, moving_frame)
            self.assertIsNotNone(frame.map_data.vacuum_position)
            self.assertTrue(frame.image_content.startswith(b"\x89PNG"))
            self.assertIs(home.home_map_content[1], baseline)
            self.assertIsNotNone(coordinator.last_home_update)
            coordinator.async_update_listeners.assert_called_once()

            published_at = coordinator.last_home_update
            await transport.refresh_live_map()
            self.assertEqual(coordinator.last_home_update, published_at)
            coordinator.async_update_listeners.assert_called_once()

            read_map.return_value = b"incomplete"
            with self.assertRaises(ValueError):
                await transport.refresh_live_map()
            self.assertIs(home.home_map_content[0], frame)
            coordinator.async_update_listeners.assert_called_once()

            async def switch_floor(_command):
                status.current_map = 1
                return floor_map(pose=True, restricted=True)

            read_map.side_effect = switch_floor
            await transport.refresh_live_map()
            self.assertIs(home.home_map_content[0], frame)
            self.assertIs(home.home_map_content[1], baseline)
            coordinator.async_update_listeners.assert_called_once()

    async def test_room_mapping_requires_known_stable_floor(self):
        for responses in (
            [{}],
            [{"map_status": 0}, [[16, "id"]], {}],
            [{"map_status": 0}, [[16, "id"]], {"map_status": 4}],
        ):
            with self.subTest(responses=responses):
                read = AsyncMock(side_effect=responses)
                with patch.object(
                    client, "NativeTransport", return_value=SimpleNamespace(read=read)
                ):
                    with self.assertRaises(HomeAssistantError):
                        await client.HistoryClient(lambda: None).room_mapping()
                self.assertEqual(read.await_count, len(responses))
        read = AsyncMock(
            side_effect=[{"map_status": 0}, [[16, "id"]], {"map_status": 0}]
        )
        with patch.object(
            client, "NativeTransport", return_value=SimpleNamespace(read=read)
        ):
            result = await client.HistoryClient(lambda: None).room_mapping()
        self.assertEqual(
            result, {"map_flag": 0, "segment_ids": [16], "current_map_only": True}
        )

    async def test_history_reads_use_connected_lan_transport(self):
        direct_socket = Mock()
        direct_socket.get_extra_info.return_value = ("192.168.1.8", 58867)
        strategy = SimpleNamespace(channel=SimpleNamespace(_transport=direct_socket))
        channel = SimpleNamespace(
            _create_local_rpc_strategy=lambda: strategy,
            _create_mqtt_rpc_strategy=Mock(),
        )
        transport = native.NativeTransport(None)
        rpc = SimpleNamespace(send_command=AsyncMock(return_value={"records": []}))
        with (
            patch.object(transport, "_channel", return_value=channel),
            patch.object(native, "RpcChannel", return_value=rpc),
        ):
            await transport.read("get_clean_summary", [])
        rpc.send_command.assert_awaited_once_with("get_clean_summary", params=[])
        channel._create_mqtt_rpc_strategy.assert_not_called()

    async def test_broker_gates_publish_on_connected_lan_peer(self):
        broker = object.__new__(native._LocalBroker)
        socket = Mock()
        publisher = SimpleNamespace(
            _client=SimpleNamespace(socket=lambda: socket), publish=AsyncMock()
        )
        broker.session = SimpleNamespace(_client=publisher, connected=False)
        broker.channel = SimpleNamespace(
            _publish_topic="topic", _encoder=lambda message: message
        )
        with self.assertRaisesRegex(native.BrokerUnavailable, "disconnected"):
            await broker.publish(b"test")
        broker.session.connected = True
        socket.getpeername.return_value = ("203.0.113.8", 443)
        with self.assertRaises(native.BrokerUnavailable) as unavailable:
            await broker.publish(b"test")
        self.assertEqual(unavailable.exception.status, "broker_outside_lan")
        publisher.publish.assert_not_awaited()
        socket.getpeername.return_value = ("192.168.1.8", 443)
        await broker.publish(b"test")
        publisher.publish.assert_awaited_once_with("topic", b"test", qos=0)


class ParsingTests(unittest.TestCase):
    def test_wrapped_compact_history_record(self):
        payload = [[RECORD_ID, RECORD_ID + 30, 30, 1_000_000]]
        self.assertEqual(CleanRecordConverter().convert(payload).begin, RECORD_ID)
        self.assertEqual(normalize_record(payload, RECORD_ID)["duration_seconds"], 30)

    def test_map_revision_ignores_pose_and_tracks_restrictions(self):
        revision, _ = map_layout(floor_map())
        self.assertEqual(revision, map_layout(floor_map(pose=True))[0])
        self.assertNotEqual(revision, map_layout(floor_map(restricted=True))[0])

    def test_remaining_zones_include_rectangles_across_unequal_row_spans(self):
        grid = Grid(0, "revision", 0, 0, 100, 3, 2)
        cells = frozenset({(0, 0), (1, 0), (2, 0), (0, 1), (1, 1)})
        layout = Layout(grid, cells, cells, frozenset())
        result = remaining_zones(
            Coverage(grid), layout, "vacuum", limit=5, minimum_side_mm=200
        )
        self.assertEqual(result.zones, ((0, 0, 200, 200, 1),))
        self.assertEqual(result.cells_outside_zones, 1)

"""Verify integration-owned V9 entities and scheduling controls."""

import logging
import unittest
from datetime import date, datetime, time, timedelta
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant import data_entry_flow, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components.button import async_setup_entry as async_setup_buttons
from homeassistant.components.button import async_unload_entry as async_unload_buttons
from homeassistant.components import date as date_component
from homeassistant.components import number, select
from homeassistant.components.time import async_setup_entry as async_setup_time
from homeassistant.components.time import async_unload_entry as async_unload_time
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.roborock_intelligent_cleaning import async_setup
from custom_components.roborock_intelligent_cleaning.const import (
    CONF_V9_FLOOR,
    DOMAIN,
    V9_EARLIEST_START_ID,
)
from custom_components.roborock_intelligent_cleaning.cycle import CONF_CYCLE, CleaningCycle
from custom_components.roborock_intelligent_cleaning.v9 import (
    CALENDAR_EVENT,
    POSTPONE_ENTITY,
    SENSOR_IDS,
    async_v9_sensors,
)


class V9Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.hass = hass = HomeAssistant(config.name)
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config_entries = ConfigEntries(hass, {})
        loader.async_setup(hass)
        await async_load_base_functionality(hass)

        self.entry = entry = ConfigEntry(
            domain=DOMAIN,
            title="Test",
            data={},
            options={CONF_V9_FLOOR: "Test floor"},
            source="user",
            version=1,
            minor_version=1,
            unique_id=None,
            subentries_data=None,
            discovery_keys=MappingProxyType({}),
        )
        hass.config_entries._entries[entry.entry_id] = entry
        self.registry = registry = er.async_get(hass)
        self.vacuum = vacuum = registry.async_get_or_create(
            "vacuum", "roborock", "robot", suggested_object_id="test_vacuum"
        )
        entry.runtime_data = SimpleNamespace(
            registry_id=vacuum.id,
            client=SimpleNamespace(resolve=lambda: SimpleNamespace(duid_slug="test")),
        )

    def platform(self, domain):
        platform = EntityPlatform(
            hass=self.hass,
            logger=logging.getLogger(__name__),
            domain=domain,
            platform_name=DOMAIN,
            platform=None,
            scan_interval=timedelta(days=1),
            entity_namespace=None,
        )
        self.addAsyncCleanup(platform.async_reset)
        platform.config_entry = self.entry
        return platform

    async def test_preserves_entity_ids_and_calendar_state(self):
        hass, entry, registry, vacuum = self.hass, self.entry, self.registry, self.vacuum
        legacy = registry.async_get_or_create("sensor", "template", "rr_calendar_forecast")
        # Reproduce the starting ID of the YAML entity and a user customization.
        legacy = registry.async_update_entity(
            legacy.entity_id, new_entity_id="sensor.rr_calendar_forecast", icon="mdi:calendar"
        )
        platform = self.platform("sensor")
        await platform.async_add_entities(await async_v9_sensors(hass, entry))
        await hass.async_block_till_done()

        self.assertEqual(set(platform.entities), {f"sensor.{key}" for key in SENSOR_IDS})
        migrated = registry.async_get(legacy.entity_id)
        self.assertEqual((migrated.id, migrated.icon), (legacy.id, legacy.icon))
        self.assertEqual(migrated.platform, DOMAIN)

        observed = "sensor.rr_native_cleaning_observed"
        hass.states.async_set(vacuum.entity_id, "cleaning")
        await hass.async_block_till_done()
        self.assertEqual(hass.states.get(observed).state, "yes")
        vacuum = registry.async_update_entity(vacuum.entity_id, new_entity_id="vacuum.renamed")
        hass.states.async_set(vacuum.entity_id, "docked")
        await hass.async_block_till_done()
        self.assertEqual(hass.states.get(observed).state, "no")

        hass.bus.async_fire(
            CALENDAR_EVENT,
            {
                "status": "rules",
                "windows": [],
                "ai_key": "",
                "classes": [],
                "last_attempt": 0,
                "updated": 42,
            },
        )
        await hass.async_block_till_done()
        self.assertEqual(hass.states.get(legacy.entity_id).state, "rules")
        await platform.async_reset()
        await platform.async_add_entities(await async_v9_sensors(hass, entry))

        restored = hass.states.get(legacy.entity_id)
        self.assertEqual(restored.state, "rules")
        self.assertEqual(restored.attributes["updated"], 42)

    async def test_morning_start_and_postponement_across_days(self):
        hass = self.hass
        local_zone = ZoneInfo("Europe/Berlin")
        self.addCleanup(dt_util.set_default_time_zone, dt_util.get_default_time_zone())
        dt_util.set_default_time_zone(local_zone)
        now = datetime(2026, 10, 24, 21, tzinfo=local_zone)
        self.enterContext(patch.object(dt_util, "now", side_effect=lambda: now))
        self.enterContext(
            patch(
                "custom_components.roborock_intelligent_cleaning.v9.utcnow",
                side_effect=lambda: now,
            )
        )

        self.assertTrue(await async_setup(hass, {}))
        hass.config.components.add(DOMAIN)
        self.assertTrue(
            await async_setup_component(
                hass,
                "input_datetime",
                {
                    "input_datetime": {
                        "rr_postpone_until": {"has_date": True, "has_time": True},
                        "rr_preflight_start": {"has_date": True, "has_time": True},
                    }
                },
            )
        )
        hass.states.async_set("input_boolean.rr_enabled", "on")
        hass.states.async_set("input_select.rr_phase", "idle")
        hass.states.async_set("select.rr_missing_selected_map", "Test floor")
        hass.states.async_set("sensor.rr_missing_battery", "100")
        hass.states.async_set(self.vacuum.entity_id, "docked")
        sensors = self.platform("sensor")
        await sensors.async_add_entities(await async_v9_sensors(hass, self.entry))

        clock = f"time.{V9_EARLIEST_START_ID}"
        self.assertTrue(await async_setup_component(hass, "time", {}))
        await async_setup_time(hass, self.entry)
        self.addAsyncCleanup(async_unload_time, hass, self.entry)
        self.assertTrue(await async_setup_component(hass, "button", {}))
        await async_setup_buttons(hass, self.entry)
        self.addAsyncCleanup(async_unload_buttons, hass, self.entry)
        await hass.async_block_till_done()

        def forecast():
            return hass.states.get("sensor.rr_next_forecast").attributes["forecast"]

        def tomorrow_at(hour, minute=0):
            return datetime(2026, 10, 25, hour, minute, tzinfo=local_zone).timestamp()

        self.assertEqual(hass.states.get(clock).state, "08:00:00")
        self.assertEqual(forecast()["start"], tomorrow_at(8))
        self.assertEqual(forecast()["status"], "forecast")

        for minutes, expected_start in ((60, tomorrow_at(9)), (30, tomorrow_at(9, 30))):
            await hass.services.async_call(
                "button",
                "press",
                {"entity_id": f"button.rr_postpone_{minutes}_minutes"},
                blocking=True,
            )
            await hass.async_block_till_done()
            self.assertEqual(
                hass.states.get(POSTPONE_ENTITY).attributes["timestamp"], expected_start
            )
            self.assertEqual(forecast()["start"], expected_start)

        await hass.services.async_call(
            "button", "press", {"entity_id": "button.rr_reset_postponement"}, blocking=True
        )
        await hass.async_block_till_done()
        self.assertEqual(forecast()["start"], tomorrow_at(8))

        await hass.services.async_call(
            "time", "set_value", {"entity_id": clock, "time": time(9, 30)}, blocking=True
        )
        await hass.async_block_till_done()
        self.assertEqual(forecast()["start"], tomorrow_at(9, 30))

        # The changed opening also applies to the actual planner on the next day.
        now = datetime(2026, 10, 25, 8, tzinfo=local_zone)
        hass.states.async_set("input_text.rr_completed_day", "2026-10-24")
        hass.states.async_set("input_text.rr_preflight_token", "pending")
        await hass.services.async_call(
            "input_datetime",
            "set_datetime",
            {"entity_id": "input_datetime.rr_preflight_start", "timestamp": tomorrow_at(8, 15)},
            blocking=True,
        )
        await hass.async_block_till_done()
        decision = hass.states.get("sensor.rr_cleaning_plan").attributes["decision"]
        self.assertFalse(decision["run"])
        self.assertEqual(decision["start"], tomorrow_at(9, 30))
        self.assertEqual(forecast()["start"], tomorrow_at(9, 30))
        self.assertEqual(forecast()["status"], "predicted")

        await async_unload_time(hass, self.entry)
        await async_setup_time(hass, self.entry)
        await hass.async_block_till_done()
        self.assertEqual(hass.states.get(clock).state, "09:30:00")

    async def test_retry_cooldown_invalidates_an_earlier_announcement(self):
        hass = self.hass
        local_zone = ZoneInfo("Europe/Berlin")
        self.addCleanup(dt_util.set_default_time_zone, dt_util.get_default_time_zone())
        dt_util.set_default_time_zone(local_zone)
        now = datetime(2026, 12, 8, 10, tzinfo=local_zone)
        self.enterContext(patch.object(dt_util, "now", side_effect=lambda: now))
        retry = now + timedelta(minutes=20)
        announced = now + timedelta(minutes=10)

        hass.states.async_set("input_boolean.rr_enabled", "on")
        hass.states.async_set("input_select.rr_phase", "idle")
        hass.states.async_set("select.rr_missing_selected_map", "Test floor")
        hass.states.async_set("sensor.rr_missing_battery", "100")
        hass.states.async_set(self.vacuum.entity_id, "docked")
        hass.states.async_set("input_number.rr_failures", "1")
        hass.states.async_set(
            "input_datetime.rr_retry_after", str(retry.replace(tzinfo=None)),
            {"timestamp": retry.timestamp()},
        )
        hass.states.async_set("input_text.rr_preflight_token", "pending")
        hass.states.async_set("input_text.rr_preflight_phase", "combined")
        hass.states.async_set(
            "input_datetime.rr_preflight_start", str(announced.replace(tzinfo=None)),
            {"timestamp": announced.timestamp()},
        )
        sensors = self.platform("sensor")
        await sensors.async_add_entities(await async_v9_sensors(hass, self.entry))
        await hass.async_block_till_done()

        decision = hass.states.get("sensor.rr_cleaning_plan").attributes["decision"]
        forecast = hass.states.get("sensor.rr_next_forecast").attributes["forecast"]
        self.assertFalse(decision["run"])
        self.assertEqual(decision["start"], retry.timestamp())
        self.assertEqual(forecast["start"], (retry + timedelta(minutes=5)).timestamp())
        self.assertNotEqual(forecast["status"], "announced")

        now = retry
        hass.states.async_set("sensor.rr_missing_battery", "99")
        await hass.async_block_till_done()
        decision = hass.states.get("sensor.rr_cleaning_plan").attributes["decision"]
        self.assertTrue(decision["run"])

    async def test_cycle_entities_update_schedule_without_reloading(self):
        hass = self.hass
        now = datetime(2026, 12, 3, 10, tzinfo=dt_util.get_default_time_zone())
        self.enterContext(patch.object(dt_util, "now", return_value=now))
        hass.config.components.add(DOMAIN)
        self.entry.runtime_data.history_ids = ()
        self.entry.runtime_data.history_view = None
        self.entry.runtime_data.planned_area = None
        hass.states.async_set("input_boolean.rr_enabled", "on")
        hass.states.async_set("input_select.rr_phase", "idle")
        hass.states.async_set("select.rr_missing_selected_map", "Test floor")
        hass.states.async_set("sensor.rr_missing_battery", "100")
        hass.states.async_set(self.vacuum.entity_id, "docked")
        sensors = self.platform("sensor")
        await sensors.async_add_entities(await async_v9_sensors(hass, self.entry))
        for domain, component in (("number", number), ("select", select), ("date", date_component)):
            self.assertTrue(await async_setup_component(hass, domain, {}))
            await component.async_setup_entry(hass, self.entry)
            self.addAsyncCleanup(component.async_unload_entry, hass, self.entry)
        await hass.async_block_till_done()

        async def change(entity_id, value):
            domain = entity_id.split(".", 1)[0]
            service = "select_option" if domain == "select" else "set_value"
            field = {"select": "option", "number": "value", "date": "date"}[domain]
            await hass.services.async_call(
                domain, service, {"entity_id": entity_id, field: value}, blocking=True
            )
            await hass.async_block_till_done()

        self.assertEqual(hass.states.get("number.rr_cycle_length").state, "14")
        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            await change("number.rr_cycle_edit_day", 14)
            await change("number.rr_cycle_length", 7)
            edit_day = hass.states.get("number.rr_cycle_edit_day")
            self.assertEqual((edit_day.state, edit_day.attributes["max"]), ("7", 7))
            await change("date.rr_cycle_start_date", "2026-12-03")
            await change("number.rr_cycle_month_day", 3)
            await change("select.rr_cycle_weekday", "3")
            await change("select.rr_cycle_ordinal", "1")
            for rule in ("month_weekday", "month_day", "date"):
                await change("select.rr_cycle_anchor_type", rule)
                self.assertEqual(hass.states.get("sensor.rr_today_program").state, "combined")

            await change("number.rr_cycle_edit_day", 1)
            await change("select.rr_cycle_program", "rest")
            self.assertEqual(hass.states.get("sensor.rr_today_program").state, "rest")
            decision = hass.states.get("sensor.rr_cleaning_plan").attributes["decision"]
            self.assertEqual((decision["run"], decision["reason"]), (False, "Rest day"))
            forecast = hass.states.get("sensor.rr_next_forecast").attributes["forecast"]
            self.assertEqual(forecast["phase"], "vacuum")
            await change("number.rr_cycle_edit_day", 2)
            await change("select.rr_cycle_program", "combined")
            forecast = hass.states.get("sensor.rr_next_forecast").attributes["forecast"]
            self.assertEqual(forecast["phase"], "combined")
            reload.assert_not_called()

        await select.async_unload_entry(hass, self.entry)
        await select.async_setup_entry(hass, self.entry)
        await hass.async_block_till_done()
        program = hass.states.get("select.rr_cycle_program")
        self.assertEqual((program.state, program.attributes["day"]), ("combined", 2))
        self.assertEqual(program.attributes["programs"][:2], ["rest", "combined"])
        self.assertEqual(self.entry.options[CONF_CYCLE]["anchor"]["date"], "2026-12-03")

    async def test_cycle_options_apply_to_today_and_tomorrow(self):
        hass = self.hass
        flow = hass.config_entries.options
        menu = await flow.async_init(self.entry.entry_id)
        self.assertIn("cycle", menu["menu_options"])
        flow_id = menu["flow_id"]
        await flow.async_configure(flow_id, {"next_step_id": "cycle"})
        await flow.async_configure(flow_id, {"length": 7, "anchor_type": "month_weekday"})
        form = await flow.async_configure(flow_id, {"weekday": "3", "ordinal": "1"})
        self.assertEqual(list(map(str, form["data_schema"].schema)), [
            "Day 1", "Day 2", "Day 3", "Day 4", "Day 5", "Day 6", "Day 7",
        ])
        self.assertEqual(form["data_schema"]({})["Day 3"], "combined")
        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            result = await flow.async_configure(
                flow_id, {"Day 1": "rest", "Day 2": "combined"}
            )
        self.assertEqual(result["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        reload.assert_called_once_with(self.entry.entry_id)
        self.assertEqual(self.entry.options[CONF_V9_FLOOR], "Test floor")
        self.assertEqual(self.entry.options[CONF_CYCLE]["anchor"], {"weekday": 3, "ordinal": 1})

        local_zone = dt_util.get_default_time_zone()
        # First Thursday. Day 1 is rest and day 2 is a combined pass.
        now = datetime(2026, 12, 3, 10, tzinfo=local_zone)
        self.enterContext(patch.object(dt_util, "now", return_value=now))
        hass.states.async_set("input_boolean.rr_enabled", "on")
        hass.states.async_set("input_select.rr_phase", "idle")
        hass.states.async_set("select.rr_missing_selected_map", "Test floor")
        hass.states.async_set("sensor.rr_missing_battery", "100")
        hass.states.async_set(self.vacuum.entity_id, "docked")
        sensors = self.platform("sensor")
        await sensors.async_add_entities(await async_v9_sensors(hass, self.entry))
        await hass.async_block_till_done()

        self.assertEqual(hass.states.get("sensor.rr_today_program").state, "rest")
        decision = hass.states.get("sensor.rr_cleaning_plan").attributes["decision"]
        self.assertEqual((decision["run"], decision["reason"]), (False, "Rest day"))
        forecast = hass.states.get("sensor.rr_next_forecast").attributes["forecast"]
        self.assertEqual(forecast["phase"], "combined")
        self.assertEqual(forecast["start"], now.replace(day=4, hour=8).timestamp())

    async def test_combined_pass_with_short_calendar_windows_and_unavailable_dog(self):
        hass = self.hass
        now = datetime(2026, 12, 8, 10, tzinfo=dt_util.get_default_time_zone())
        self.enterContext(patch.object(dt_util, "now", return_value=now))
        n = now.timestamp()
        hass.states.async_set("input_boolean.rr_enabled", "on")
        hass.states.async_set("input_select.rr_phase", "idle")
        # Cycle day 3 used to schedule a deep vacuum followed by a mop.
        hass.states.async_set("input_datetime.rr_cycle_anchor", "2026-12-06")
        hass.states.async_set("select.rr_missing_selected_map", "Test floor")
        hass.states.async_set("sensor.rr_missing_battery", "100")
        hass.states.async_set(self.vacuum.entity_id, "docked")
        hass.states.async_set("sensor.personal_location", "away", {"confirmed_since": n - 600})
        hass.states.async_set("sensor.dog_location", "unavailable")
        sensors = self.platform("sensor")
        await sensors.async_add_entities(await async_v9_sensors(hass, self.entry))
        await hass.async_block_till_done()

        def decision():
            return hass.states.get("sensor.rr_cleaning_plan").attributes["decision"]

        self.assertEqual(hass.states.get("sensor.rr_today_program").state, "combined")
        self.assertEqual(
            (decision()["phase"], decision()["run"], decision()["permission"]),
            ("combined", True, False),
        )

        hass.states.async_set("sensor.dog_location", "downstairs", {"confirmed_since": n - 180})
        await hass.async_block_till_done()
        self.assertTrue(decision()["permission"])
        self.assertEqual(decision()["phase"], "combined")

        hass.states.async_set("sensor.dog_location", "unknown")
        await hass.async_block_till_done()
        self.assertFalse(decision()["permission"])

        hass.bus.async_fire(
            CALENDAR_EVENT,
            {
                "status": "rules",
                "windows": [
                    {"start": n - 600, "end": n + 65 * 60, "event_start": n - 600, "confidence": "high"},
                    {"start": n + 120 * 60, "end": n + 185 * 60, "event_start": n + 120 * 60, "confidence": "high"},
                ],
                "ai_key": "",
                "classes": [],
                "last_attempt": n,
                "updated": n,
            },
        )
        await hass.async_block_till_done()
        self.assertEqual(
            (decision()["phase"], decision()["run"], decision()["start"]),
            ("combined", False, 0),
        )


class CycleTests(unittest.TestCase):
    def test_fixed_anchor_and_calendar_reset(self):
        programs = ["combined", "rest", "vacuum"]
        fixed = CleaningCycle({
            "programs": programs, "anchor_type": "date", "anchor": {"date": "2027-01-02"},
        })
        second = CleaningCycle({
            "programs": programs, "anchor_type": "month_day", "anchor": {"day": 2},
        })
        self.assertEqual(fixed.program(date(2027, 1, 2), 3, None), "combined")
        self.assertEqual(second.program(date(2027, 2, 1), 0, None), "combined")
        self.assertEqual(second.program(date(2027, 2, 1), 1, None), "combined")

    def test_missing_monthly_dates_and_last_weekday(self):
        programs = ["combined", "rest", "vacuum"]
        month_end = CleaningCycle({
            "programs": programs, "anchor_type": "month_day", "anchor": {"day": 31},
        })
        fifth_thursday = CleaningCycle({
            "programs": programs,
            "anchor_type": "month_weekday",
            "anchor": {"weekday": 3, "ordinal": 5},
        })
        last_thursday = CleaningCycle({
            "programs": programs,
            "anchor_type": "month_weekday",
            "anchor": {"weekday": 3, "ordinal": 0},
        })
        self.assertEqual(month_end.program(date(2027, 2, 1), 0, None), "rest")
        self.assertEqual(fifth_thursday.program(date(2027, 1, 28), 0, None), "rest")
        self.assertEqual(last_thursday.program(date(2027, 1, 28), 0, None), "combined")

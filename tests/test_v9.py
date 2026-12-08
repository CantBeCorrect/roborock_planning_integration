"""Verify integration-owned V9 entities and scheduling controls."""

import logging
import unittest
from datetime import datetime, time, timedelta
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components.button import async_setup_entry as async_setup_buttons
from homeassistant.components.button import async_unload_entry as async_unload_buttons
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

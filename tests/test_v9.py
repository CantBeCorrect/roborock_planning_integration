"""Verify that the V9 package can switch to integration-owned sensors."""

import logging
import unittest
from datetime import timedelta
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace

from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform

from custom_components.roborock_intelligent_cleaning.const import CONF_V9_FLOOR, DOMAIN
from custom_components.roborock_intelligent_cleaning.v9 import (
    CALENDAR_EVENT,
    SENSOR_IDS,
    async_v9_sensors,
)


class V9MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_preserves_entity_ids_and_calendar_state(self):
        config = TemporaryDirectory()
        self.addCleanup(config.cleanup)
        hass = HomeAssistant(config.name)
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config_entries = ConfigEntries(hass, {})
        loader.async_setup(hass)
        await async_load_base_functionality(hass)

        entry = ConfigEntry(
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
        registry = er.async_get(hass)
        legacy = registry.async_get_or_create("sensor", "template", "rr_calendar_forecast")
        # Reproduce the starting ID of the YAML entity and a user customization.
        legacy = registry.async_update_entity(
            legacy.entity_id, new_entity_id="sensor.rr_calendar_forecast", icon="mdi:calendar"
        )
        vacuum = registry.async_get_or_create(
            "vacuum", "roborock", "robot", suggested_object_id="test_vacuum"
        )
        entry.runtime_data = SimpleNamespace(
            registry_id=vacuum.id,
            client=SimpleNamespace(resolve=lambda: SimpleNamespace(duid_slug="test")),
        )
        platform = EntityPlatform(
            hass=hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name=DOMAIN,
            platform=None,
            scan_interval=timedelta(days=1),
            entity_namespace=None,
        )
        self.addAsyncCleanup(platform.async_reset)
        platform.config_entry = entry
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

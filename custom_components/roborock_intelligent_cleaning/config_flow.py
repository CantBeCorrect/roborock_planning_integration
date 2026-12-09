"""Select an existing Roborock vacuum without collecting credentials."""

import probatio as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from .const import (
    CONF_FAST_LIVE_MAP,
    CONF_HIGH_CONTRAST_TRAIL,
    CONF_REGISTRY_ID,
    CONF_V9_FLOOR,
    CONF_VACUUM,
    DOMAIN,
)
from .native import resolve, vacuum_entry
from .v9 import active_legacy_sensors


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return V9OptionsFlow()

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                entity = vacuum_entry(self.hass, user_input[CONF_VACUUM])
            except HomeAssistantError:
                errors[CONF_VACUUM] = "not_roborock"
            else:
                await self.async_set_unique_id(entity.id)
                self._abort_if_unique_id_configured()
                try:
                    resolve(self.hass, entity.id)
                except HomeAssistantError:
                    errors[CONF_VACUUM] = "native_unavailable"
                else:
                    return self.async_create_entry(
                        title=entity.name or entity.original_name or entity.entity_id,
                        data={
                            CONF_VACUUM: entity.entity_id,
                            CONF_REGISTRY_ID: entity.id,
                        },
                    )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_VACUUM): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain="vacuum", integration="roborock"
                        )
                    )
                }
            ),
            errors=errors,
        )


class V9OptionsFlow(config_entries.OptionsFlowWithReload):
    """Configure live maps and attach the V9 package to a vacuum."""

    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            floor = user_input.get(CONF_V9_FLOOR, "").strip()
            if floor and any(
                entry.entry_id != self.config_entry.entry_id
                and entry.options.get(CONF_V9_FLOOR)
                for entry in self.hass.config_entries.async_entries(DOMAIN)
            ):
                errors["base"] = "v9_already_configured"
            elif floor and active_legacy_sensors(self.hass):
                errors["base"] = "v9_templates_active"
            else:
                options = {
                    **self.config_entry.options,
                    CONF_V9_FLOOR: floor,
                    CONF_FAST_LIVE_MAP: user_input.get(CONF_FAST_LIVE_MAP, False),
                    CONF_HIGH_CONTRAST_TRAIL: user_input.get(CONF_HIGH_CONTRAST_TRAIL, False),
                }
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_V9_FLOOR,
                        description={
                            "suggested_value": self.config_entry.options.get(
                                CONF_V9_FLOOR, ""
                            )
                        },
                    ): selector.TextSelector(),
                    vol.Optional(
                        CONF_FAST_LIVE_MAP,
                        default=self.config_entry.options.get(CONF_FAST_LIVE_MAP, False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_HIGH_CONTRAST_TRAIL,
                        default=self.config_entry.options.get(CONF_HIGH_CONTRAST_TRAIL, False),
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )

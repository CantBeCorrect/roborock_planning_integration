"""Select an existing Roborock vacuum without collecting credentials."""

import probatio as vol
from homeassistant import config_entries
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from .const import CONF_REGISTRY_ID, CONF_VACUUM, DOMAIN
from .native import resolve, vacuum_entry


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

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

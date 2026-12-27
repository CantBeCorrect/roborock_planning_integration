"""Select an existing Roborock vacuum without collecting credentials."""

import probatio as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FAST_LIVE_MAP,
    CONF_HIGH_CONTRAST_TRAIL,
    CONF_REGISTRY_ID,
    CONF_V9_FLOOR,
    CONF_VACUUM,
    DOMAIN,
)
from .cycle import ANCHOR_TYPES, CONF_CYCLE, MAX_CYCLE_DAYS, PROGRAMS, CleaningCycle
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
    """Configure live maps and the V9 cleaning workflow."""

    async def async_step_init(self, user_input=None):
        menu = ["settings"]
        if self.config_entry.options.get(CONF_V9_FLOOR):
            menu.append("cycle")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_settings(self, user_input=None):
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
            step_id="settings",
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

    async def async_step_cycle(self, user_input=None):
        saved = self.config_entry.options.get(CONF_CYCLE, {})
        self._cycle = CleaningCycle(saved)
        self._anchor = dict(saved.get("anchor", {}))
        errors = {}
        if user_input is not None:
            length = user_input["length"]
            if not float(length).is_integer():
                errors["length"] = "whole_days"
            else:
                self._length = int(length)
                self._anchor_type = user_input["anchor_type"]
                if self._anchor_type == "helper":
                    return await self.async_step_cycle_programs()
                return await self.async_step_cycle_anchor()
        return self.async_show_form(
            step_id="cycle",
            data_schema=vol.Schema(
                {
                    vol.Required("length", default=len(self._cycle.programs)): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1, max=MAX_CYCLE_DAYS, step=1, mode=selector.NumberSelectorMode.BOX
                        )
                    ),
                    vol.Required(
                        "anchor_type", default=saved.get("anchor_type", "helper")
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(ANCHOR_TYPES), translation_key="cycle_anchor"
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_cycle_anchor(self, user_input=None):
        if user_input is not None:
            self._anchor.update(
                {key: value if key == "date" else int(value) for key, value in user_input.items()}
            )
            return await self.async_step_cycle_programs()

        if self._anchor_type == "date":
            fields = {
                vol.Required(
                    "date", default=self._anchor.get("date", dt_util.now().date().isoformat())
                ): selector.DateSelector()
            }
        elif self._anchor_type == "month_day":
            fields = {
                vol.Required("day", default=str(self._anchor.get("day", 1))): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=[str(day) for day in range(1, 32)])
                )
            }
        else:
            fields = {
                vol.Required(
                    "ordinal", default=str(self._anchor.get("ordinal", 1))
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["1", "2", "3", "4", "5", "0"],
                        translation_key="cycle_ordinal",
                    )
                ),
                vol.Required(
                    "weekday", default=str(self._anchor.get("weekday", 0))
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[str(day) for day in range(7)],
                        translation_key="cycle_weekday",
                    )
                ),
            }
        return self.async_show_form(step_id="cycle_anchor", data_schema=vol.Schema(fields))

    async def async_step_cycle_programs(self, user_input=None):
        days = [f"Day {day}" for day in range(1, self._length + 1)]
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
                    CONF_CYCLE: {
                        **self.config_entry.options.get(CONF_CYCLE, {}),
                        "anchor_type": self._anchor_type,
                        "anchor": self._anchor,
                        "programs": [user_input[day] for day in days],
                    },
                },
            )
        program = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(PROGRAMS), translation_key="cycle_program"
            )
        )
        return self.async_show_form(
            step_id="cycle_programs",
            data_schema=vol.Schema(
                {
                    vol.Required(day, default=default): program
                    for day, default in zip(days, self._cycle.resize(self._length), strict=True)
                }
            ),
        )

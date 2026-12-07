"""Expose buttons for postponing the next V9 cleaning run."""

from homeassistant.components.button import ButtonEntity

from .const import CONF_V9_FLOOR, DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    if not entry.options.get(CONF_V9_FLOOR):
        return

    buttons = [
        ScheduleButton(
            f"rr_postpone_{minutes}_minutes",
            f"RR Postpone {minutes} minutes",
            "postpone_next_run",
            {"minutes": minutes},
        )
        for minutes in (30, 60)
    ]
    buttons.append(
        ScheduleButton("rr_reset_postponement", "RR Reset postponement", "reset_postponement")
    )
    async_add_entities(buttons)


class ScheduleButton(ButtonEntity):
    """Run the same scheduling action available to scripts and automations."""

    def __init__(self, unique_id, name, service, data=None):
        self._attr_unique_id = unique_id
        self._attr_name = name
        self.entity_id = f"button.{unique_id}"
        self._service = service
        self._data = data

    async def async_press(self) -> None:
        await self.hass.services.async_call(
            DOMAIN, self._service, self._data, blocking=True, context=self._context
        )

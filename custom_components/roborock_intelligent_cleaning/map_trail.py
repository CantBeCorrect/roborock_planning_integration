"""Style the recorded route on one vacuum's native live maps."""

from copy import copy

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.dt import utcnow
from roborock.devices.traits.v1.map_content import MapContentConverter
from roborock.exceptions import RoborockException
from vacuum_map_parser_base.config.size import Size
from vacuum_map_parser_base.image_generator import ImageGenerator
from vacuum_map_parser_base.map_data import MapData

from .const import DOMAIN, LOGGER

_TRAIL = (250, 247, 237)
_OUTLINE = (38, 50, 56)


class _OutlinedTrailGenerator(ImageGenerator):
    def _draw_vacuum_path(self, map_data: MapData) -> None:
        if map_data.image is None or map_data.path is None:
            return
        width = max(3, round(self._get_size(Size.PATH_WIDTH)))
        self._draw_path(map_data.image, map_data.path, width, _OUTLINE)
        self._draw_path(map_data.image, map_data.path, width - 2, _TRAIL)


def _trail_converter(original: MapContentConverter) -> MapContentConverter:
    # Keep HA's rendering settings and leave the original converter intact for unload.
    parser = copy(original._map_parser)
    data_parser = copy(parser._map_parser)
    generator = data_parser._image_generator
    data_parser._image_generator = _OutlinedTrailGenerator(
        generator._palette,
        generator._sizes,
        generator._drawables,
        generator._image_config,
        generator._texts,
    )
    parser._map_parser = data_parser
    return MapContentConverter(parser)


async def _repaint_cached_maps(coordinator, converter: MapContentConverter) -> None:
    """Apply the style immediately, even when the vacuum is docked."""
    properties = coordinator.properties_api
    trait = properties.map_content
    home = properties.home
    cached = dict(home.home_map_content or {})
    raw_frames = {frame.raw_api_response for frame in cached.values()}
    raw_frames.add(trait.raw_api_response)
    rendered = {}
    for raw in raw_frames - {None, b""}:
        try:
            rendered[raw] = await converter.async_parse_map_content(raw)
        except (ValueError, RoborockException):
            LOGGER.debug("Could not repaint a cached Roborock map")

    if (
        trait.converter is not converter
        or coordinator.config_entry.state is not ConfigEntryState.LOADED
    ):
        return

    if frame := rendered.get(trait.raw_api_response):
        trait.image_content = frame.image_content
        trait.map_data = frame.map_data

    changed = False
    for flag, previous in cached.items():
        frame = rendered.get(previous.raw_api_response)
        if (
            frame is not None
            and frame.image_content != previous.image_content
            and (home.home_map_content or {}).get(flag) is previous
        ):
            home._home_map_content[flag] = frame
            changed = True
    if changed:
        coordinator.last_home_update = utcnow()
        coordinator.async_update_listeners()


@callback
def async_enable_high_contrast_trail(hass, entry) -> None:
    runtime = entry.runtime_data
    native_entry = hass.config_entries.async_get_entry(runtime.native_entry_id)
    if native_entry is None:
        return

    binding = None

    def detach():
        nonlocal binding
        if binding is None:
            return None
        coordinator, original, styled = binding
        binding = None
        trait = coordinator.properties_api.map_content
        if trait.converter is styled:
            trait.converter = original
            return coordinator, original
        return None

    @callback
    def rebind(*_args) -> None:
        nonlocal binding
        try:
            coordinator = runtime.client.resolve()
        except HomeAssistantError:
            detach()
            return
        if binding is not None and binding[0] is coordinator:
            return
        detach()
        trait = coordinator.properties_api.map_content
        original = trait.converter
        try:
            styled = _trail_converter(original)
        except (AttributeError, TypeError):
            LOGGER.warning("The native Roborock map renderer does not support the high-contrast trail")
            return
        trait.converter = styled
        binding = coordinator, original, styled
        entry.async_create_background_task(
            hass, _repaint_cached_maps(coordinator, styled), f"{DOMAIN} repaint native maps"
        )

    async def restore() -> None:
        if restored := detach():
            await _repaint_cached_maps(*restored)

    entry.async_on_unload(restore)
    entry.async_on_unload(native_entry.async_on_state_change(rebind))
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"roborock_coordinator_added_{native_entry.entry_id}", rebind
        )
    )
    rebind()

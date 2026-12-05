"""Render a scheduler's requested scope on one verified cached floor map."""

import io
from dataclasses import dataclass
from datetime import datetime

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from vacuum_map_parser_base.config.color import ColorsPalette, SupportedColor
from vacuum_map_parser_base.config.drawable import Drawable
from vacuum_map_parser_base.config.image_config import ImageConfig
from vacuum_map_parser_base.config.size import Sizes
from vacuum_map_parser_roborock.map_data_parser import RoborockMapDataParser

from .client import MAX_MAP_BYTES
from .map_probe import validate_map_framing

_PLANNED = (25, 167, 130)
_OTHER_FLOOR = (74, 84, 99)


@dataclass(frozen=True)
class PlannedArea:
    png: bytes
    plan_key: str
    floor: str
    map_flag: int
    segment_ids: tuple[int, ...]
    entire_floor: bool
    updated_at: datetime


def cached_map(coordinator, floor: str) -> tuple[int, bytes]:
    """Get the named floor's cached raster without changing the selected map."""
    home = coordinator.properties_api.home
    maps = home.home_map_info or {}
    matches = [
        flag for flag, info in maps.items() if (info.name or f"Map {flag}") == floor
    ]
    if len(matches) != 1:
        raise HomeAssistantError(
            "Could not identify one cached map for the requested floor"
        )
    flag = matches[0]
    content = (home.home_map_content or {}).get(flag)
    raw = content.raw_api_response if content is not None else None
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_MAP_BYTES:
        raise HomeAssistantError("No complete map is cached for the requested floor")
    return flag, raw


def render_planned_area(
    raw: bytes,
    flag: int,
    floor: str,
    plan_key: str,
    segments: tuple[int, ...] | None,
    mop: bool,
) -> PlannedArea:
    """Shade the requested rooms and draw the robot's stored keep-out shapes."""
    validate_map_framing(raw)
    entire_floor = segments is None
    colors = ColorsPalette(
        {
            SupportedColor.MAP_OUTSIDE: (24, 31, 41),
            SupportedColor.MAP_INSIDE: _PLANNED if entire_floor else _OTHER_FLOOR,
            SupportedColor.SCAN: _OTHER_FLOOR,
            SupportedColor.CARPETS: _OTHER_FLOOR,
        },
        {
            str(room): _PLANNED if entire_floor or room in segments else _OTHER_FLOOR
            for room in range(1, 32)
        },
    )
    drawables = [Drawable.NO_GO_AREAS, Drawable.VIRTUAL_WALLS]
    if mop:
        drawables.append(Drawable.NO_MOPPING_AREAS)
    parser = RoborockMapDataParser(colors, Sizes(), drawables, ImageConfig(scale=1), [])
    parsed = parser.parse(raw)
    mapped_rooms = parsed.rooms or {}
    if parsed.image is None or parsed.image.is_empty:
        raise HomeAssistantError("The cached map has no floor raster")
    if segments is not None and (not segments or set(segments) - mapped_rooms.keys()):
        raise HomeAssistantError(
            "Some planned room IDs are absent from the cached floor map"
        )
    image = io.BytesIO()
    parsed.image.data.save(image, format="PNG")
    return PlannedArea(
        image.getvalue(),
        plan_key,
        floor,
        flag,
        tuple(sorted(mapped_rooms)) if entire_floor else tuple(sorted(set(segments))),
        entire_floor,
        dt_util.utcnow(),
    )

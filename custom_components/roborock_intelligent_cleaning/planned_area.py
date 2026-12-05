"""Render a requested cleaning scope on a cached floor map."""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from struct import unpack_from

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from PIL import ImageDraw
from vacuum_map_parser_base.config.color import ColorsPalette, SupportedColor
from vacuum_map_parser_base.config.drawable import Drawable
from vacuum_map_parser_base.config.image_config import ImageConfig
from vacuum_map_parser_base.config.size import Sizes
from vacuum_map_parser_roborock.map_data_parser import (
    RoborockBlockType,
    RoborockMapDataParser,
)

from .client import MAX_MAP_BYTES
from .coverage import Grid, Zone
from .map_probe import validate_map_framing

_PLANNED = (25, 167, 130)
_OTHER_FLOOR = (74, 84, 99)
_GRID_STEP_MM = 50
_LAYOUT_BLOCKS = frozenset(
    block.value
    for block in (
        RoborockBlockType.IMAGE,
        RoborockBlockType.NO_GO_AREAS,
        RoborockBlockType.VIRTUAL_WALLS,
        RoborockBlockType.NO_MOPPING_AREAS,
        RoborockBlockType.SUBMAP,
        RoborockBlockType.NO_CARPET_AREAS,
    )
)


@dataclass(frozen=True)
class PlannedArea:
    png: bytes
    plan_key: str
    floor: str
    map_flag: int
    map_revision: str
    mode: str
    segment_ids: tuple[int, ...]
    zones: tuple[Zone, ...]
    entire_floor: bool
    updated_at: datetime

    @property
    def scope(self) -> str:
        if self.zones:
            return "zones"
        return "entire_floor" if self.entire_floor else "segments"


def _cached_raw(home, flag: int) -> bytes | None:
    content = (home.home_map_content or {}).get(flag)
    raw = content.raw_api_response if content is not None else None
    if isinstance(raw, bytes) and 0 < len(raw) <= MAX_MAP_BYTES:
        return raw
    return None


def cached_map_options(coordinator) -> dict[int, tuple[str, dict[int, str]]]:
    """List usable cached floors and existing names without refreshing the native cache."""
    home = coordinator.properties_api.home
    maps = {}
    for flag, info in sorted((home.home_map_info or {}).items()):
        if _cached_raw(home, flag) is not None:
            maps[flag] = (
                info.name or f"Map {flag}",
                {room.segment_id: room.name for room in info.rooms or ()},
            )
    return maps


def cached_map(
    coordinator, floor: str | None, flag: int | None = None
) -> tuple[int, str, bytes]:
    """Resolve a map flag or a unique floor name without changing the selected map."""
    home = coordinator.properties_api.home
    maps = {
        key: info.name or f"Map {key}"
        for key, info in (home.home_map_info or {}).items()
    }
    if flag is None:
        matches = [key for key, name in maps.items() if name == floor]
        if len(matches) != 1:
            raise HomeAssistantError(
                "Could not identify one cached map for the requested floor"
            )
        flag = matches[0]
    if flag not in maps or (floor is not None and maps[flag] != floor):
        raise HomeAssistantError(
            "The requested map flag and floor do not identify a cached floor"
        )
    raw = _cached_raw(home, flag)
    if raw is None:
        raise HomeAssistantError("No complete map is cached for the requested floor")
    return flag, maps[flag], raw


def map_layout(raw: bytes) -> tuple[str, memoryview]:
    """Get the floor raster and fingerprint its geometry and restrictions."""
    validate_map_framing(raw)
    digest = sha256(b"roborock-v1-floor-layout")
    digest.update(raw[8:12])  # Parser format version.
    raster = None
    view = memoryview(raw)
    offset = unpack_from("<H", raw, 2)[0]
    while offset < len(raw):
        block, header_bytes, data_bytes = unpack_from("<HHI", raw, offset)
        end = offset + header_bytes + data_bytes
        if block in _LAYOUT_BLOCKS:
            digest.update(view[offset:end])
        if block == RoborockBlockType.IMAGE.value:
            raster = view[offset + header_bytes : end]
        offset = end
    if raster is None:
        raise HomeAssistantError("The cached map has no floor raster")
    return digest.hexdigest(), raster


def parse_floor(raw, selected_rooms, *, mop, carpet_color=_OTHER_FLOOR):
    """Render the captured raster and its stored restrictions at one pixel per cell."""
    colors = ColorsPalette(
        {
            SupportedColor.MAP_OUTSIDE: (24, 31, 41),
            SupportedColor.MAP_INSIDE: _PLANNED
            if selected_rooms is None
            else _OTHER_FLOOR,
            SupportedColor.SCAN: _OTHER_FLOOR,
            SupportedColor.CARPETS: carpet_color,
        },
        {
            str(room): _PLANNED
            if selected_rooms is None or room in selected_rooms
            else _OTHER_FLOOR
            for room in range(1, 32)
        },
    )
    drawables = [Drawable.NO_GO_AREAS, Drawable.VIRTUAL_WALLS]
    if mop:
        drawables.append(Drawable.NO_MOPPING_AREAS)
    parser = RoborockMapDataParser(colors, Sizes(), drawables, ImageConfig(scale=1), [])
    parsed = parser.parse(raw)
    if parsed.image is None or parsed.image.is_empty:
        raise HomeAssistantError("The cached map has no floor raster")
    return parsed


def floor_grid(parsed, flag: int, revision: str) -> Grid:
    dimensions = parsed.image.dimensions
    return Grid(
        flag,
        revision,
        dimensions.left * _GRID_STEP_MM,
        dimensions.top * _GRID_STEP_MM,
        _GRID_STEP_MM,
        dimensions.width,
        dimensions.height,
    )


def encode_png(image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def render_planned_area(
    raw: bytes,
    flag: int,
    floor: str,
    plan_key: str,
    segments: tuple[int, ...] | None,
    mode: str,
    zones: tuple[Zone, ...] = (),
) -> PlannedArea:
    """Shade the requested scope and draw the robot's stored keep-out shapes."""
    revision, _ = map_layout(raw)
    entire_floor = segments is None and not zones
    parsed = parse_floor(raw, () if zones else segments, mop=mode != "vacuum")
    mapped_rooms = parsed.rooms or {}
    if segments is not None and (not segments or set(segments) - mapped_rooms.keys()):
        raise HomeAssistantError(
            "Some planned room IDs are absent from the cached floor map"
        )
    image = parsed.image.data
    if zones:
        grid = floor_grid(parsed, flag, revision)
        draw = ImageDraw.Draw(image)
        for x1, y1, x2, y2, _ in zones:
            left, bottom = grid.index(x1, y1)
            right, top = grid.index(x2 - 1, y2 - 1)
            if not grid.contains((left, bottom)) or not grid.contains((right, top)):
                raise HomeAssistantError(
                    "A planned zone extends outside the cached floor raster"
                )
            draw.rectangle(
                (left, grid.height - top - 1, right, grid.height - bottom - 1),
                outline=_PLANNED,
                width=1,
            )
    return PlannedArea(
        encode_png(image),
        plan_key,
        floor,
        flag,
        revision,
        mode,
        tuple(sorted(mapped_rooms))
        if entire_floor
        else tuple(sorted(set(segments or ()))),
        zones,
        entire_floor,
        dt_util.utcnow(),
    )

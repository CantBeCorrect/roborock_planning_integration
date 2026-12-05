"""Preview remaining coverage from externally verified, mode-attributed samples."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from PIL import ImageDraw

from .coverage import CleaningPosition, Coverage, Layout, Mode, remaining_zones
from .planned_area import _PLANNED, encode_png, floor_grid, map_layout, parse_floor

_OBSERVED = (50, 124, 224, 255)
_CARPET = (120, 115, 100)


@dataclass(frozen=True)
class CoveragePreview:
    png: bytes
    attributes: dict[str, Any]
    updated_at: datetime


def render_remaining_coverage(
    raw: bytes,
    flag: int,
    floor: str,
    revision: str,
    mode: Mode,
    samples: list[dict[str, Any]],
    limit: int,
    minimum_side_mm: int,
) -> CoveragePreview:
    """Render conservative coverage within the requested mode's eligible raster."""
    current_revision, raster = map_layout(raw)
    if current_revision != revision:
        raise HomeAssistantError(
            "Coverage evidence belongs to a different cached floor revision"
        )
    parsed = parse_floor(raw, None, mop=mode == "mop", carpet_color=_CARPET)
    grid = floor_grid(parsed, flag, revision)
    image = parsed.image.data
    pixels = image.load()
    carpet = parsed.carpet_map or set()
    floor_colors = {(*_PLANNED, 255), (*_CARPET, 255)}
    eligible_cells = set()
    for y in range(grid.height):
        image_y = grid.height - y - 1
        for x in range(grid.width):
            index = y * grid.width + x
            pixel = raster[index]
            # A carpet overlay can cover a wall or an unclassified cell.
            if pixel <= 7 or pixel & 7 != 7 or pixels[x, image_y] not in floor_colors:
                continue
            if index in carpet and mode == "mop":
                pixels[x, image_y] = (*_CARPET, 255)
            else:
                eligible_cells.add((x, y))
    eligible = frozenset(eligible_cells)
    if not eligible:
        raise HomeAssistantError(
            "The cached floor has no eligible cells for this cleaning mode"
        )
    layout = Layout(
        grid,
        eligible,
        eligible if mode == "vacuum" else frozenset(),
        eligible if mode == "mop" else frozenset(),
    )
    positions = (
        CleaningPosition(
            x_mm=sample["x_mm"],
            y_mm=sample["y_mm"],
            vacuum_radius_mm=sample["radius_mm"] if mode == "vacuum" else 0,
            mop_radius_mm=sample["radius_mm"] if mode == "mop" else 0,
            position_error_mm=sample["position_error_mm"],
        )
        for sample in samples
    )
    coverage = Coverage(grid).accumulate(layout, grid, positions)
    observed = coverage.vacuumed if mode == "vacuum" else coverage.mopped
    for x, y in observed:
        pixels[x, grid.height - y - 1] = _OBSERVED
    proposed = remaining_zones(
        coverage, layout, mode, limit=limit, minimum_side_mm=minimum_side_mm
    )
    draw = ImageDraw.Draw(image)
    for x1, y1, x2, y2, _ in proposed.zones:
        left, bottom = grid.index(x1, y1)
        right, top = grid.index(x2 - 1, y2 - 1)
        draw.rectangle(
            (left, grid.height - top - 1, right, grid.height - bottom - 1),
            outline=(255, 215, 120),
        )
    return CoveragePreview(
        encode_png(image),
        {
            "floor": floor,
            "map_flag": flag,
            "map_revision": revision,
            "mode": mode,
            "observed_cells": len(observed),
            "remaining_cells": proposed.remaining_cells,
            "cells_outside_zones": proposed.cells_outside_zones,
            "zones": [list(zone) for zone in proposed.zones],
        },
        dt_util.utcnow(),
    )

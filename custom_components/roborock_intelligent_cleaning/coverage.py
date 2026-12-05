"""Conservative coverage calculations for an already validated map and path.

The caller supplies the aligned traversable/eligible masks and mode-attributed
positions. Raw Roborock history and unknown detail events cannot be used here.
All coordinates are in canonical robot millimetres, with grid rows rising in Y.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from math import floor, isfinite
from typing import Literal

Cell = tuple[int, int]
Zone = tuple[int, int, int, int, int]
Mode = Literal["vacuum", "mop"]


@dataclass(frozen=True)
class Grid:
    map_flag: int
    revision: str
    x_mm: int
    y_mm: int
    step_mm: int
    width: int
    height: int

    def __post_init__(self):
        if (
            not self.revision
            or min(self.step_mm, self.width, self.height) <= 0
            or self.map_flag < 0
        ):
            raise ValueError("Invalid map grid or revision")

    def contains(self, cell: Cell) -> bool:
        x, y = cell
        return 0 <= x < self.width and 0 <= y < self.height

    def index(self, x: float, y: float) -> Cell:
        return floor((x - self.x_mm) / self.step_mm), floor(
            (y - self.y_mm) / self.step_mm
        )


@dataclass(frozen=True)
class Layout:
    grid: Grid
    traversable: frozenset[Cell]
    vacuum_eligible: frozenset[Cell]
    mop_eligible: frozenset[Cell]

    def __post_init__(self):
        if (
            not self.vacuum_eligible <= self.traversable
            or not self.mop_eligible <= self.traversable
        ):
            raise ValueError("Eligible masks must be inside the traversable map")
        if not all(map(self.grid.contains, self.traversable)):
            raise ValueError("Mask extends outside the declared map")

    def eligible(self, mode: Mode) -> frozenset[Cell]:
        if mode not in ("vacuum", "mop"):
            raise ValueError("Unknown coverage mode")
        return self.vacuum_eligible if mode == "vacuum" else self.mop_eligible


@dataclass(frozen=True)
class CleaningPosition:
    """One observed position with confirmed mode and conservative footprint."""

    x_mm: float
    y_mm: float
    vacuum_radius_mm: float = 0
    mop_radius_mm: float = 0
    position_error_mm: float = 0

    def __post_init__(self):
        values = (
            self.x_mm,
            self.y_mm,
            self.vacuum_radius_mm,
            self.mop_radius_mm,
            self.position_error_mm,
        )
        if not all(map(isfinite, values)) or min(values[2:]) < 0:
            raise ValueError("Invalid cleaning footprint or localization error")


@dataclass(frozen=True)
class Coverage:
    grid: Grid
    vacuumed: frozenset[Cell] = frozenset()
    mopped: frozenset[Cell] = frozenset()

    def accumulate(
        self, layout: Layout, observed_grid: Grid, positions: Iterable[CleaningPosition]
    ) -> Coverage:
        if self.grid != layout.grid or self.grid != observed_grid:
            raise ValueError(
                "Cannot combine coverage across map revisions, floors or coordinate grids"
            )
        vacuumed = set(self.vacuumed & layout.vacuum_eligible)
        mopped = set(self.mopped & layout.mop_eligible)
        for position in positions:
            vacuumed.update(
                _footprint(layout, position, "vacuum", position.vacuum_radius_mm)
            )
            mopped.update(_footprint(layout, position, "mop", position.mop_radius_mm))
        return Coverage(self.grid, frozenset(vacuumed), frozenset(mopped))

    def remaining(self, layout: Layout, mode: Mode) -> frozenset[Cell]:
        if self.grid != layout.grid:
            raise ValueError("Coverage belongs to a different map")
        eligible = layout.eligible(mode)
        completed = self.vacuumed if mode == "vacuum" else self.mopped
        return eligible - completed


def _footprint(
    layout: Layout, position: CleaningPosition, mode: Mode, radius: float
) -> Iterable[Cell]:
    radius -= position.position_error_mm
    if radius <= 0:
        return
    grid, step = layout.grid, layout.grid.step_mm
    x, y = position.x_mm, position.y_mm
    center_x, center_y = grid.index(x, y)
    if (center_x, center_y) not in layout.traversable:
        return
    min_x, min_y = grid.index(x - radius, y - radius)
    max_x, max_y = grid.index(x + radius, y + radius)
    eligible = layout.eligible(mode)
    for ix in range(max(0, min_x), min(grid.width - 1, max_x) + 1):
        for iy in range(max(0, min_y), min(grid.height - 1, max_y) + 1):
            if (ix, iy) not in eligible:
                continue
            edge_x, edge_y = grid.x_mm + ix * step, grid.y_mm + iy * step
            far_x = max(abs(edge_x - x), abs(edge_x + step - x))
            far_y = max(abs(edge_y - y), abs(edge_y + step - y))
            if far_x**2 + far_y**2 > radius**2:
                continue
            # Requiring the rectangle between the center and cell to be clear
            # prevents credit across a wall and intentionally undercounts at corners.
            if all(
                (cx, cy) in layout.traversable
                for cx in range(min(ix, center_x), max(ix, center_x) + 1)
                for cy in range(min(iy, center_y), max(iy, center_y) + 1)
            ):
                yield ix, iy


@dataclass(frozen=True)
class RemainingZones:
    zones: tuple[Zone, ...]
    remaining_cells: int
    cells_outside_zones: int


def remaining_zones(
    coverage: Coverage, layout: Layout, mode: Mode, *, limit: int, minimum_side_mm: int
) -> RemainingZones:
    """Propose bounded, disjoint rectangles contained wholly in remaining cells."""
    if limit <= 0 or minimum_side_mm <= 0:
        raise ValueError("Use validated robot zone limits and minimum dimensions")
    remaining = coverage.remaining(layout, mode)
    grid = layout.grid
    available = set(remaining)
    minimum_cells = (minimum_side_mm + grid.step_mm - 1) // grid.step_mm
    zones = []
    for _ in range(limit):
        if not available:
            break
        rectangle = _largest_rectangle(available, grid, minimum_cells)
        if rectangle is None:
            break
        x1, y1, x2, y2 = rectangle
        zones.append(
            (
                grid.x_mm + x1 * grid.step_mm,
                grid.y_mm + y1 * grid.step_mm,
                grid.x_mm + x2 * grid.step_mm,
                grid.y_mm + y2 * grid.step_mm,
                1,
            )
        )
        available.difference_update(
            (x, y) for y in range(y1, y2) for x in range(x1, x2)
        )
    return RemainingZones(tuple(zones), len(remaining), len(available))


def _largest_rectangle(cells: set[Cell], grid: Grid, minimum: int):
    """Find the largest rectangle in a binary mask using row histograms."""
    heights = [0] * grid.width
    best = None
    best_rank = (0, 0, 0)
    for y in range(grid.height):
        spans: list[tuple[int, int]] = []
        for x in range(grid.width + 1):
            height = 0
            if x < grid.width:
                height = heights[x] + 1 if (x, y) in cells else 0
                heights[x] = height
            start = x
            while spans and spans[-1][1] > height:
                start, previous_height = spans.pop()
                width = x - start
                if min(width, previous_height) >= minimum:
                    bottom = y + 1 - previous_height
                    rank = (width * previous_height, -bottom, -start)
                    if rank > best_rank:
                        best_rank = rank
                        best = (start, bottom, x, y + 1)
            if height and (not spans or spans[-1][1] < height):
                spans.append((start, height))
    return best

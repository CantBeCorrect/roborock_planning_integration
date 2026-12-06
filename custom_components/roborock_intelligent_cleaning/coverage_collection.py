"""Collect conservative coverage samples from native V1 map updates."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from math import hypot, isfinite
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from roborock.data.v1.v1_code_mappings import RoborockStateCode as State
from roborock.exceptions import RoborockException

from .client import MAX_MAP_BYTES
from .coverage import Mode
from .coverage_preview import CoveragePreview, render_remaining_coverage
from .planned_area import cached_map, map_layout

MAX_SAMPLES = 4000
_ACTIVE_STATES = {
    State.cleaning,
    State.zoned_cleaning,
    State.segment_cleaning,
    State.robot_status_mopping,
    State.segment_mopping,
    State.zoned_mopping,
}
_END_STATES = {
    State.idle,
    State.charging,
    State.charging_complete,
    State.returning_home,
}
_MATCH_DISTANCE_MM = 50


@dataclass(frozen=True)
class CollectionSettings:
    mode: Mode
    radius_mm: float
    position_error_mm: float
    zone_limit: int
    minimum_side_mm: int

    def __post_init__(self) -> None:
        if not isfinite(self.radius_mm) or not isfinite(self.position_error_mm):
            raise HomeAssistantError("Coverage calibration must be finite")
        if self.radius_mm <= self.position_error_mm + _MATCH_DISTANCE_MM:
            raise HomeAssistantError(
                "Cleaning radius must exceed localization and map alignment error"
            )


def _last_point(path):
    if path:
        return next((part[-1] for part in reversed(path.path) if part), None)
    return None


def _fresh_position(data, mode: Mode) -> tuple[float, float] | None:
    """Use a live pose near the path tip, with point-level mop evidence."""
    pose = data.vacuum_position
    tip = _last_point(data.path)
    if (
        pose is None
        or tip is None
        or not all(isfinite(x) for x in (tip.x, tip.y, pose.x, pose.y))
    ):
        return None
    if hypot(pose.x - tip.x, pose.y - tip.y) > _MATCH_DISTANCE_MM:
        return None
    if mode == "mop":
        mop_tip = _last_point(data.mop_path)
        if mop_tip is None or (mop_tip.x, mop_tip.y) != (tip.x, tip.y):
            return None
    return tip.x, tip.y


class CoverageCollection:
    """Listen for one run and retain samples for a single floor revision and mode."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator,
        flag: int,
        floor: str,
        revision: str,
        baseline: bytes,
        settings: CollectionSettings,
        publish: Callable[[CoveragePreview], None],
        *,
        run_id: str | None = None,
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.flag = flag
        self.floor = floor
        self.revision = revision
        self.settings = settings
        self.run_id = run_id
        self.publish = publish
        self.status = "waiting_for_cleaning"
        self._last_raw = baseline
        self._previous_frame = None
        self._samples: dict[tuple[float, float], dict[str, float]] = {}
        self._sample_task: asyncio.Task | None = None
        self._finish_task: asyncio.Task | None = None
        self._invalidated = False
        self._native_entry = getattr(coordinator, "config_entry", None)
        self._unsubscribe_state = (
            self._native_entry.async_on_state_change(self._native_state_changed)
            if self._native_entry is not None
            else None
        )
        self._unsubscribe = coordinator.async_add_listener(self._observe)

    @property
    def running(self) -> bool:
        return self._unsubscribe is not None or (
            self._finish_task is not None and not self._finish_task.done()
        )

    def result(self) -> dict[str, Any]:
        result = {
            "status": self.status,
            "map_flag": self.flag,
            "map_revision": self.revision,
            "mode": self.settings.mode,
            "sample_count": len(self._samples),
        }
        if self.run_id is not None:
            result.update(run_id=self.run_id, floor=self.floor)
        return result

    @callback
    def _detach(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._unsubscribe_state is not None:
            self._unsubscribe_state()
            self._unsubscribe_state = None

    @callback
    def _native_state_changed(self) -> None:
        if self._native_entry.state is not ConfigEntryState.LOADED:
            self.hass.loop.call_soon(self.close, "telemetry_unavailable")

    @callback
    def _finish(self, reason: str) -> None:
        self._detach()
        self._finish_task = self.hass.async_create_background_task(
            self._render(reason), "Roborock coverage preview"
        )

    @callback
    def _observe(self) -> None:
        if self._unsubscribe is None:
            return
        try:
            self._observe_native()
        except (AttributeError, TypeError, ValueError, RoborockException):
            self.close("telemetry_unavailable")

    @callback
    def _observe_native(self) -> None:
        if not self.coordinator.last_update_success:
            self._previous_frame = None
            return
        properties = self.coordinator.properties_api
        status = properties.status
        flag = status.current_map
        if flag is not None and flag != self.flag:
            self.close("floor_changed")
            return
        content = (properties.home.home_map_content or {}).get(flag)
        raw = content.raw_api_response if content is not None else None
        fresh = (
            isinstance(raw, bytes)
            and 0 < len(raw) <= MAX_MAP_BYTES
            and raw != self._last_raw
        )
        if fresh:
            self._last_raw = raw

        active = status.state in _ACTIVE_STATES and status.in_cleaning in (1, 2, 3)
        if active:
            self.status = "collecting"
        elif (
            self.status == "collecting"
            and status.in_cleaning == 0
            and status.state in _END_STATES
        ):
            self._finish("complete")
            return

        mode = status.current_cleaning_mode_name if active else None
        eligible = (
            flag is not None
            and status.is_locating == 0
            and status.error_code == 0
            and status.in_returning in (0, None)
            and mode in (self.settings.mode, "vac_and_mop")
            and type(status.clean_area) is int
            and status.clean_area >= 0
        )
        if not eligible:
            self._previous_frame = None
        if not fresh:
            return
        point = None
        if eligible:
            previous = self._previous_frame
            self._previous_frame = (status.state, mode, status.clean_area)
            if (
                previous is not None
                and previous[:2] == self._previous_frame[:2]
                and previous[2] < status.clean_area
                and content.map_data is not None
            ):
                point = _fresh_position(content.map_data, self.settings.mode)
        if self._sample_task is None or self._sample_task.done():
            self._sample_task = self.hass.async_create_background_task(
                self._record_sample(raw, point), "Roborock coverage sample"
            )

    async def _record_sample(
        self, raw: bytes, point: tuple[float, float] | None
    ) -> None:
        try:
            revision, _ = await self.hass.async_add_executor_job(map_layout, raw)
        except (HomeAssistantError, ValueError):
            self.close("invalid_map")
            return
        if revision != self.revision:
            self.close("map_changed")
            return
        if point is None:
            return
        self._samples[point] = {
            "x_mm": point[0],
            "y_mm": point[1],
            "radius_mm": self.settings.radius_mm,
            "position_error_mm": self.settings.position_error_mm + _MATCH_DISTANCE_MM,
        }
        if len(self._samples) >= MAX_SAMPLES and self._unsubscribe is not None:
            self._finish("sample_limit_reached")

    async def _render(self, reason: str) -> None:
        if self._sample_task is not None:
            result = await asyncio.gather(self._sample_task, return_exceptions=True)
            if self._invalidated:
                return
            if isinstance(result[0], BaseException):
                self.status = "telemetry_unavailable"
                return
        if not self._samples:
            self.status = "no_samples"
            return
        try:
            _, _, raw = cached_map(self.coordinator, None, self.flag)
            preview = await self.hass.async_add_executor_job(
                render_remaining_coverage,
                raw,
                self.flag,
                self.floor,
                self.revision,
                self.settings.mode,
                list(self._samples.values()),
                self.settings.zone_limit,
                self.settings.minimum_side_mm,
            )
        except (HomeAssistantError, ValueError, IndexError, AttributeError, TypeError):
            self.status = "preview_unavailable"
            return
        preview.attributes["source"] = "native_observations"
        preview.attributes["sample_count"] = len(self._samples)
        self.publish(preview)
        self.status = reason

    async def stop(self) -> dict[str, Any]:
        if self._unsubscribe is not None:
            self._finish("stopped")
        if self._finish_task is not None:
            await asyncio.shield(self._finish_task)
        return self.result()

    @callback
    def close(self, reason: str = "stopped") -> None:
        self._detach()
        self._invalidated = True
        self.status = reason
        current = asyncio.current_task()
        if self._sample_task is not None and current is self._sample_task:
            return
        for task in (self._sample_task, self._finish_task):
            if task is not None and task is not current:
                task.cancel()

    async def async_close(self) -> None:
        self.close()
        await asyncio.gather(
            *(
                task
                for task in (self._sample_task, self._finish_task)
                if task is not None
            ),
            return_exceptions=True,
        )

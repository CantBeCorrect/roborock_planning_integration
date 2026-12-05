"""History reads through the selected native device."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from roborock.data import StatusV2

from .native import NativeTransport
from .records import (
    detail_page,
    match_record,
    normalize_record,
    room_ids,
    summary_ids,
    unwrap_object,
)

MAX_MAP_BYTES = 16 * 1024 * 1024


class HistoryClient:
    """Serialize each request sequence per configured robot."""

    def __init__(self, resolve_coordinator: Callable) -> None:
        self.resolve = resolve_coordinator

    async def _ids(self, transport: NativeTransport) -> list[int]:
        return summary_ids(await transport.read("get_clean_summary", []))

    async def _record(
        self, transport: NativeTransport, record_id: int
    ) -> dict[str, Any]:
        return normalize_record(
            await transport.read("get_clean_record", [record_id]), record_id
        )

    async def summary(self) -> dict[str, Any]:
        ids = await self._ids(NativeTransport(self.resolve()))
        return {"record_ids": ids, "latest_record_id": ids[0] if ids else None}

    async def record(self, record_id: int) -> dict[str, Any]:
        return await self._record(NativeTransport(self.resolve()), record_id)

    async def verify(
        self, started_at: int, ended_at: int, baseline_ids: list[int]
    ) -> dict[str, Any]:
        if ended_at < started_at:
            raise ValueError("End must be at or after start")
        transport = NativeTransport(self.resolve())
        ids = await self._ids(transport)
        baseline = set(baseline_ids)
        relevant = [
            value
            for value in ids
            if abs(value - started_at) <= 120 and value not in baseline
        ]
        if len(relevant) > 8:
            return {
                "outcome": "unverified",
                "scope_verified": False,
                "history_status": "too_many_candidates",
                "reason": "Too many candidate records",
            }
        records = [await self._record(transport, value) for value in relevant]
        return match_record(records, started_at, ended_at, baseline)

    async def detail(self, record_id: int) -> dict[str, Any]:
        transport = NativeTransport(self.resolve())
        events = []
        for _ in range(20):
            raw = await transport.read(
                "get_clean_detail",
                {"begin": record_id, "type": 0, "id": 0, "from": len(events)},
            )
            page, more = detail_page(raw, record_id, len(events))
            events.extend(page)
            if not more:
                return {
                    "record_id": record_id,
                    "events": events,
                    "event_count": len(events),
                }
        raise ValueError("Cleaning detail exceeded 20 pages")

    async def room_mapping(self) -> dict[str, Any]:
        transport = NativeTransport(self.resolve())

        async def map_flag() -> int | None:
            raw = unwrap_object(await transport.read("get_status", []))
            if not isinstance(raw, dict) or type(raw.get("map_status")) is not int:
                return None
            return StatusV2(map_status=raw["map_status"]).current_map

        before = await map_flag()
        if before is None:
            raise HomeAssistantError("The active Roborock map is unknown")
        ids = room_ids(await transport.read("get_room_mapping", []))
        after = await map_flag()
        if before != after:
            raise HomeAssistantError("The active Roborock map changed or became unknown")
        return {"map_flag": before, "segment_ids": ids, "current_map_only": True}

    async def historical_map(self, record_id: int) -> bytes:
        transport = NativeTransport(self.resolve())
        raw = await transport.historical_map(record_id)
        if not isinstance(raw, bytes) or not raw or len(raw) > MAX_MAP_BYTES:
            raise ValueError("Historical map is missing or exceeded 16 MiB")
        return raw

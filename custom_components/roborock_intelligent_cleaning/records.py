"""Normalize wire records without inferring cleaning mode or physical coverage."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

MAX_TIMESTAMP = 4_102_444_800
MAX_SUMMARY_IDS = 512
MAX_DETAIL_EVENTS = 4_000


def wire_int(value: Any) -> int | None:
    """Parse a protocol integer without accepting booleans or truncating floats."""
    if type(value) is int:
        return value
    if (
        isinstance(value, str)
        and len(value) <= 16
        and value.isascii()
        and value.isdecimal()
    ):
        return int(value)
    return None


def timestamp(value: Any) -> int:
    result = wire_int(value)
    if result is None or not 1 <= result <= MAX_TIMESTAMP:
        raise ValueError("Expected a positive Unix timestamp")
    return result


def unwrap_object(raw: Any) -> Any:
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        return raw[0]
    return raw


def summary_ids(raw: Any) -> list[int]:
    raw = unwrap_object(raw)
    if isinstance(raw, dict):
        values = raw.get("records")
    elif isinstance(raw, list) and len(raw) >= 4:
        values = raw[3]
    else:
        raise ValueError("Unrecognized clean summary format")
    if not isinstance(values, list) or len(values) > MAX_SUMMARY_IDS:
        raise ValueError("Missing or oversized clean summary record list")
    return sorted({timestamp(value) for value in values}, reverse=True)


def normalize_record(raw: Any, record_id: int) -> dict[str, Any]:
    """Keep record phases and treat absent completion/error fields as unknown."""
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], list):
        raw = raw[0]
    if isinstance(raw, dict):
        phases = [raw]
    elif isinstance(raw, list) and raw and all(isinstance(part, dict) for part in raw):
        phases = raw
    elif (
        isinstance(raw, list)
        and len(raw) >= 4
        and all(wire_int(value) is not None for value in raw[:4])
    ):
        phases = [dict(zip(("begin", "end", "duration", "area"), raw[:4]))]
    else:
        raise ValueError("Unrecognized cleaning record format")
    if len(phases) > 32:
        raise ValueError("Too many cleaning record phases")

    starts = [timestamp(phase.get("begin")) for phase in phases]
    ends = [timestamp(phase.get("end")) for phase in phases]
    if (
        starts[0] != record_id
        or starts != sorted(starts)
        or any(end < start for start, end in zip(starts, ends))
    ):
        raise ValueError("Cleaning record identity or timestamps are invalid")

    def total(key: str) -> int | None:
        values = [wire_int(phase.get(key)) for phase in phases]
        if any(value is None or value < 0 for value in values):
            return None
        return sum(values)

    flags = [wire_int(phase.get("complete")) for phase in phases]
    errors = [wire_int(phase.get("error")) for phase in phases]
    if 0 in flags or any(error not in (0, None) for error in errors):
        outcome = "interrupted"
    elif all(flag == 1 for flag in flags) and all(error == 0 for error in errors):
        outcome = "completed"
    else:
        outcome = "unverified"
    area = total("area")
    return {
        "record_id": record_id,
        "begin": starts[0],
        "end": max(ends),
        "duration_seconds": total("duration"),
        "area_m2": area / 1_000_000 if area is not None else None,
        "outcome": outcome,
        "complete": flags[-1],
        "error": errors[-1],
        "finish_reason": wire_int(phases[-1].get("finish_reason")),
        "clean_type": wire_int(phases[-1].get("clean_type")),
        "phases": phases,
    }


def match_record(
    records: Iterable[dict[str, Any]],
    started_at: int,
    ended_at: int,
    baseline_ids: Iterable[int],
) -> dict[str, Any]:
    """Find a temporal match for diagnostics. A time match cannot verify scope."""
    if ended_at < started_at:
        raise ValueError("End must be at or after start")
    baseline = set(baseline_ids)
    candidates = [
        record
        for record in records
        if record["record_id"] not in baseline
        and abs(record["begin"] - started_at) <= 120
        and max(record["begin"], ended_at - 600) <= record["end"] <= ended_at + 120
    ]
    result = {
        "outcome": "unverified",
        "scope_verified": False,
        "matches": len(candidates),
    }
    if len(candidates) != 1:
        return {
            **result,
            "history_status": "multiple_matches" if candidates else "no_match",
            "reason": "No unique matching new record",
        }
    record = candidates[0]
    return {
        **result,
        "history_status": "matched",
        "record": record,
        "record_outcome": record["outcome"],
        "reason": "Matched by time only. Pass identity, floor, scope and mode are unverified.",
    }


def detail_page(raw: Any, record_id: int, offset: int) -> tuple[list, bool]:
    raw = unwrap_object(raw)
    if (
        not isinstance(raw, dict)
        or wire_int(raw.get("begin")) != record_id
        or (wire_int(raw.get("from")) != offset)
    ):
        raise ValueError("Unexpected cleaning detail identity or offset")
    events = raw.get("events")
    count = wire_int(raw.get("num"))
    more = wire_int(raw.get("more"))
    if (
        not isinstance(events, list)
        or count != len(events)
        or more not in (0, 1)
        or (more and not count)
        or offset + len(events) > MAX_DETAIL_EVENTS
    ):
        raise ValueError("Invalid or oversized cleaning detail pagination")
    return events, bool(more)


def room_ids(raw: Any) -> list[int]:
    """Expose segment numbers; IoT IDs and room-name web lookups are unnecessary."""
    if not isinstance(raw, list):
        raise ValueError("Unrecognized room mapping format")
    rows = [raw] if raw and not isinstance(raw[0], list) else raw
    segments = set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            raise ValueError("Malformed room mapping row")
        segment = wire_int(row[0])
        if segment is None or segment <= 0 or segment in segments:
            raise ValueError("Missing, invalid or duplicate segment ID")
        segments.add(segment)
    return sorted(segments)

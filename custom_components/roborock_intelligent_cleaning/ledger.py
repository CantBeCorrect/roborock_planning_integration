"""Durable shadow pass ledger. History alone grants no scheduling credit."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from time import time
from typing import Any

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from roborock.exceptions import RoborockException

from .client import HistoryClient
from .const import DOMAIN

_RETENTION = 64
_MAX_ACTIVE_AGE = 24 * 60 * 60
_HISTORY_DELAY = (0, 12, 35, 75)
_HISTORY_DEADLINE = 110
_PHASES = {
    "vacuum": "vacuum",
    "combined": "vac_and_mop",
    "deep_vacuum": "vacuum",
    "deep_mop": "mop",
    "split_vacuum": "vacuum",
    "split_mop": "mop",
    "entrance": "vac_and_mop",
    "manual": None,
}
_ACTIVE = {"prepared", "started"}
RUN_ID_SCHEMA = vol.Match(r"[A-Za-z0-9_-]{1,64}\Z")


def _scope(value: dict[str, Any]) -> dict[str, Any]:
    kind = value["kind"]
    if kind == "segments" and not value.get("segments"):
        raise vol.Invalid("Segment scope requires segment IDs")
    if kind == "zones" and not value.get("zones"):
        raise vol.Invalid("Zone scope requires rectangles")
    if (kind != "segments" and "segments" in value) or (
        kind != "zones" and "zones" in value
    ):
        raise vol.Invalid("Scope coordinates do not match the scope type")
    return value


def _ordered_zones(zones):
    for x1, y1, x2, y2, _ in zones:
        if x1 >= x2 or y1 >= y2:
            raise vol.Invalid("Zone coordinates must be ordered")
    return zones


_COUNT = vol.All(int, vol.Range(min=0, max=2**31 - 1))
ZONES_SCHEMA = vol.All(
    [
        vol.ExactSequence(
            [_COUNT, _COUNT, _COUNT, _COUNT, vol.All(int, vol.Range(min=1, max=3))]
        )
    ],
    vol.Length(min=1, max=32),
    _ordered_zones,
)


def schemas(required: dict, unix_time: Callable) -> dict[str, dict]:
    run = {**required, vol.Required("run_id"): RUN_ID_SCHEMA}
    return {
        "capture_pass": {
            **run,
            vol.Required("phase"): vol.In(_PHASES),
            vol.Required("mode"): vol.In(("vacuum", "mop", "vac_and_mop")),
            vol.Required("scope"): vol.All(
                {
                    vol.Required("kind"): vol.In(
                        ("entire_floor", "segments", "zones", "unknown")
                    ),
                    vol.Optional("map_flag"): _COUNT,
                    vol.Optional("map_revision"): vol.Match(r"^[a-f0-9]{64}$"),
                    vol.Optional("segments"): vol.All(
                        [vol.All(_COUNT, vol.Range(min=1))],
                        vol.Length(max=128),
                        vol.Unique(),
                    ),
                    vol.Optional("zones"): ZONES_SCHEMA,
                },
                _scope,
            ),
        },
        "acknowledge_pass": {**run, vol.Required("started_at"): unix_time},
        "end_pass": {
            **run,
            vol.Required("ended_at"): unix_time,
            vol.Required("reason"): vol.In(
                ("ended", "interrupted", "aborted", "mode_changed")
            ),
        },
        "get_pass_ledger": {**required, vol.Optional("run_id"): RUN_ID_SCHEMA},
        "recheck_pass_history": run,
    }


class PassLedger:
    """Persist pass intent and evidence without promoting a temporal match."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: HistoryClient,
        lock: asyncio.Lock,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.lock = lock
        self.store = Store[dict[str, Any]](
            hass,
            1,
            f"{DOMAIN}.ledger.{entry.entry_id}",
            private=True,
            atomic_writes=True,
        )
        self.runs: list[dict[str, Any]] = []
        self._tasks: dict[str, asyncio.Task] = {}

    async def load(self) -> None:
        if data := await self.store.async_load():
            self.runs = data["runs"]

    async def save(self, *runs: dict[str, Any]) -> None:
        """Publish the new state only after its private store commits."""
        updates = {run["run_id"]: run for run in runs}
        next_runs = [run for run in self.runs if run["run_id"] not in updates] + list(
            runs
        )
        next_runs.sort(key=lambda run: run["captured_at"])
        await self.store.async_save({"runs": next_runs[-_RETENTION:]})
        self.runs = next_runs[-_RETENTION:]

    def _find(self, run_id: str) -> dict[str, Any]:
        for run in self.runs:
            if run["run_id"] == run_id:
                return run
        raise HomeAssistantError("Unknown shadow pass ID")

    async def capture(self, data: dict[str, Any]) -> dict[str, Any]:
        run_id = data["run_id"]
        phase, mode, scope = (data[key] for key in ("phase", "mode", "scope"))
        if _PHASES[phase] not in (None, mode):
            raise HomeAssistantError("Requested pass phase and cleaning mode disagree")
        planned = {"phase": phase, "mode": mode, "scope": scope}
        for existing in self.runs:
            if existing["run_id"] == run_id:
                if existing["planned"] == planned:
                    return existing
                raise HomeAssistantError("Shadow pass ID already has a different plan")
        now = int(time())
        stale = []
        for run in self.runs:
            if run["status"] in _ACTIVE:
                if now - run["captured_at"] < _MAX_ACTIVE_AGE:
                    raise HomeAssistantError(
                        "End the active shadow pass before capturing another"
                    )
                stale.append(
                    {
                        **run,
                        "status": "unverified",
                        "reason": "Expired without a complete observation",
                    }
                )
        baseline = await self.client.summary()
        run = {
            "run_id": run_id,
            "captured_at": int(time()),
            "planned": planned,
            "status": "prepared",
            "baseline_ids": baseline["record_ids"],
            "scope_verified": False,
            "completion_credit": False,
        }
        await self.save(*stale, run)
        return run

    async def acknowledge(
        self, run_id: str, started_at: int, *, cleaning: bool
    ) -> dict[str, Any]:
        run = self._find(run_id)
        if run.get("started_at") == started_at:
            return run
        if not cleaning:
            raise HomeAssistantError("The native vacuum is not reporting cleaning")
        captured_at = run["captured_at"]
        if run["status"] != "prepared" or not captured_at - 2 <= started_at <= min(
            int(time()) + 2, captured_at + 180
        ):
            raise HomeAssistantError(
                "Start acknowledgement is stale or outside the prepared pass"
            )
        run = {**run, "status": "started", "started_at": started_at}
        await self.save(run)
        return run

    async def end(self, run_id: str, ended_at: int, reason: str) -> dict[str, Any]:
        run = self._find(run_id)
        if run.get("ended_at") == ended_at and run.get("end_reason") == reason:
            return run
        if run["status"] not in ("prepared", "started") or not run.get(
            "started_at", run["captured_at"]
        ) <= ended_at <= min(int(time()) + 2, run["captured_at"] + _MAX_ACTIVE_AGE):
            raise HomeAssistantError(
                "End observation is outside the active shadow pass"
            )
        if reason == "aborted":
            status = "aborted"
        elif (
            run["planned"]["phase"] in ("entrance", "manual")
            or reason == "mode_changed"
        ):
            status = "manual"
        elif run["status"] == "prepared":
            status = "unverified"
        else:
            status = "awaiting_history"
        run = {
            **run,
            "status": status,
            "ended_at": ended_at,
            "end_reason": reason,
            "history_deadline": int(time()) + _HISTORY_DEADLINE,
        }
        await self.save(run)
        if status == "awaiting_history":
            self._schedule(run)
        return run

    def get(self, run_id: str | None) -> dict[str, Any]:
        if run_id is not None:
            return self._find(run_id)
        return {"runs": list(reversed(self.runs))}

    async def recheck_history(self, run_id: str) -> dict[str, Any]:
        """Check the original observation window and persist the latest attempt."""
        run = self._find(run_id)
        if (
            run["status"] not in ("awaiting_history", "unverified")
            or "started_at" not in run
            or "ended_at" not in run
            or run.get("end_reason") not in ("ended", "interrupted")
        ):
            raise HomeAssistantError(
                "This pass has no complete observation window to recheck"
            )
        result = await self._observe_history(run, timeout=40)
        updated = {**run, "history_recheck": {**result, "checked_at": int(time())}}
        if result.get("record") is not None:
            updated.update(status="unverified", history=result)
        elif not (run.get("history") or {}).get("record"):
            updated["history"] = result
        await self.save(updated)
        return updated

    async def _observe_history(self, run: dict[str, Any], *, timeout: float) -> dict:
        try:
            async with asyncio.timeout(timeout):
                return await self.client.verify(
                    run["started_at"], run["ended_at"], run["baseline_ids"]
                )
        except TimeoutError:
            status, reason = "timed_out", "History request timed out"
        except (HomeAssistantError, RoborockException):
            status, reason = (
                "transport_unavailable",
                "Could not read history over the native local connection",
            )
        except (ValueError, TypeError, AttributeError):
            status, reason = (
                "invalid_response",
                "The native history response could not be read",
            )
        return {
            "outcome": "unverified",
            "scope_verified": False,
            "history_status": status,
            "reason": reason,
        }

    def resume(self) -> None:
        for run in self.runs:
            if run["status"] == "awaiting_history":
                self._schedule(run)

    def _schedule(self, run: dict[str, Any]) -> None:
        run_id = run["run_id"]
        task = self.entry.async_create_background_task(
            self.hass, self._reconcile(run), f"{DOMAIN} reconcile shadow pass"
        )
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))

    async def stop(self) -> None:
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _reconcile(self, original: dict[str, Any]) -> None:
        run_id = original["run_id"]
        observed = {
            "history_status": "deadline_expired",
            "reason": "History deadline expired before a unique record could be observed",
        }
        for delay in _HISTORY_DELAY:
            scheduled = original["history_deadline"] - _HISTORY_DEADLINE + delay
            await asyncio.sleep(max(0, scheduled - time()))
            try:
                async with asyncio.timeout(
                    min(20, max(0, original["history_deadline"] - time()))
                ):
                    async with self.lock:
                        current = next(
                            (run for run in self.runs if run["run_id"] == run_id), None
                        )
                        if current is None or current["status"] != "awaiting_history":
                            return
                        remaining = original["history_deadline"] - time()
                        if remaining <= 0:
                            break
                        result = await self._observe_history(
                            original, timeout=min(20, remaining)
                        )
            except TimeoutError:
                continue
            observed = result
            if result.get("record") is not None:
                break
        async with self.lock:
            current = next((run for run in self.runs if run["run_id"] == run_id), None)
            if current is not None and current["status"] == "awaiting_history":
                await self.save(
                    {**current, "status": "unverified", "history": observed}
                )

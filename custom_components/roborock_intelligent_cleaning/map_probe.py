"""Inspect a historical map without changing the native map cache."""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from roborock.devices.traits.v1.map_content import MapContentConverter
from roborock.map.map_parser import MapParser, MapParserConfig
from vacuum_map_parser_roborock.map_data_parser import RoborockBlockType

MAX_SAVED_MAPS = 8
_MAX_MAP_PIXELS = 1024 * 1024


def _validate_framing(raw: bytes) -> None:
    """Check declared block boundaries before calling the native parser."""
    if len(raw) < 20:
        raise ValueError("Historical map header is incomplete")
    offset = struct.unpack_from("<H", raw, 2)[0]
    if not 20 <= offset < len(raw):
        raise ValueError("Historical map header size is invalid")
    while offset < len(raw):
        if len(raw) - offset < 8:
            raise ValueError("Historical map block header is incomplete")
        block, header_bytes, data_bytes = struct.unpack_from("<HHI", raw, offset)
        end = offset + header_bytes + data_bytes
        if not 8 <= header_bytes <= 255 or end > len(raw):
            raise ValueError("Historical map block size is invalid")
        if block == RoborockBlockType.IMAGE.value:
            if header_bytes < 24:
                raise ValueError("Historical map image dimensions are missing")
            height, width = struct.unpack_from("<II", raw, offset + header_bytes - 8)
            if not 0 < width * height <= min(data_bytes, _MAX_MAP_PIXELS):
                raise ValueError("Historical map image size is invalid")
        offset = end


def _save_map(root: Path, filename: str, raw: bytes) -> str:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / filename
    if path.is_file() and not path.is_symlink() and path.read_bytes() == raw:
        return str(path)
    if path.exists() or path.is_symlink():
        raise ValueError("A different map file already exists at the evidence path")
    if len(list(root.glob("*.bin"))) >= MAX_SAVED_MAPS:
        raise ValueError("Private map storage is full")
    with tempfile.NamedTemporaryFile(dir=root) as temporary:
        temporary.write(raw)
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, path)
    return str(path)


async def probe(
    hass: HomeAssistant, entry_id: str, record_id: int, raw: bytes, save_raw: bool
) -> dict[str, Any]:
    digest = hashlib.sha256(raw).hexdigest()
    result = {
        "record_id": record_id,
        "bytes": len(raw),
        "sha256": digest,
        "parsed": False,
    }
    if save_raw:
        root = Path(
            hass.config.path(".storage", "roborock_intelligent_cleaning", entry_id)
        )
        try:
            result["saved_path"] = await hass.async_add_executor_job(
                _save_map, root, f"{record_id}-{digest}.bin", raw
            )
        except OSError:
            raise HomeAssistantError(
                "Could not save the private historical map"
            ) from None
    try:
        _validate_framing(raw)
        # Use the maintained converter with a separate parser instance and a
        # lower render scale so the live native map cache is unaffected.
        converter = MapContentConverter(MapParser(MapParserConfig(map_scale=1)))
        content = await converter.async_parse_map_content(raw)
        map_data = content.map_data
    except Exception as err:
        result["parse_error_type"] = type(err).__name__
        return result
    path_points = sum(map(len, map_data.path.path)) if map_data and map_data.path else 0
    mop_path_points = (
        sum(map(len, map_data.mop_path.path)) if map_data and map_data.mop_path else 0
    )
    result.update(
        map_index=map_data.additional_parameters.get("map_index") if map_data else None,
        map_sequence=map_data.additional_parameters.get("map_sequence")
        if map_data
        else None,
        segment_ids=sorted(map_data.rooms or {}) if map_data else [],
        parsed=map_data is not None,
        has_path=path_points > 0,
        path_points=path_points,
        mop_path_points=mop_path_points,
        map_data_type=type(map_data).__name__,
    )
    return result

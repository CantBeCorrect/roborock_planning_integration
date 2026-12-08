"""Compatibility boundary for HA Core 2026.12.0 and python-roborock 7.26.1.

Use native request correlation, encryption and the existing connections. Never
call the combined RPC channel, room-name backfill, discovery or session startup.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from ipaddress import ip_address, ip_network
from typing import Any

from homeassistant.components.roborock.coordinator import (
    RoborockCoordinators,
    RoborockDataUpdateCoordinator,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.dt import utcnow
from roborock.callbacks import decoder_callback
from roborock.data.v1.v1_code_mappings import RoborockStateCode as State
from roborock.devices.rpc.v1_channel import RpcChannel, V1Channel
from roborock.devices.transport.mqtt_channel import MqttChannel
from roborock.exceptions import RoborockException
from roborock.mqtt.roborock_session import LazyMqttSession, RoborockMqttSession
from roborock.protocols.v1_protocol import create_map_response_decoder
from roborock.roborock_message import RoborockMessageProtocol
from roborock.roborock_typing import RoborockCommand

from .const import LOGGER, MAX_MAP_BYTES
from .map_probe import validate_map_framing

_LAN_NETWORKS = tuple(
    map(
        ip_network,
        (
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "fc00::/7",
            "fe80::/10",
            "::1/128",
        ),
    )
)
_READ_COMMANDS = frozenset(
    {
        "get_clean_summary",
        "get_clean_record",
        "get_clean_detail",
        "get_room_mapping",
        "get_status",
    }
)
_MAP_PROTOCOLS = {
    RoborockMessageProtocol.MAP_RESPONSE_PART,
    RoborockMessageProtocol.MAP_RESPONSE,
}
_MOVING_STATES = {
    State.cleaning,
    State.spot_cleaning,
    State.zoned_cleaning,
    State.segment_cleaning,
    State.robot_status_mopping,
    State.clean_mop_cleaning,
    State.clean_mop_mopping,
    State.segment_mopping,
    State.segment_clean_mop_cleaning,
    State.segment_clean_mop_mopping,
    State.zoned_mopping,
    State.zoned_clean_mop_cleaning,
    State.zoned_clean_mop_mopping,
    State.returning_home,
    State.docking,
    State.going_to_target,
    State.going_to_wash_the_mop,
    State.back_to_dock_washing_duster,
    State.mapping,
    State.patrol,
    State.remote_control_active,
    State.manual_mode,
}


class BrokerUnavailable(HomeAssistantError):
    """A safe, user-visible reason the native broker could not be used."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def vacuum_entry(hass: HomeAssistant, entity_id: str) -> er.RegistryEntry:
    entity = er.async_get(hass).async_get(entity_id)
    if (
        entity is None
        or entity.platform != "roborock"
        or entity.domain != "vacuum"
        or entity.disabled
        or not entity.config_entry_id
        or not entity.device_id
    ):
        raise HomeAssistantError("Select an enabled native Roborock vacuum entity")
    return entity


def resolve(hass: HomeAssistant, registry_id: str) -> RoborockDataUpdateCoordinator:
    entity = vacuum_entry(hass, registry_id)
    native_entry = hass.config_entries.async_get_entry(entity.config_entry_id)
    if (
        not native_entry
        or native_entry.domain != "roborock"
        or (native_entry.state is not ConfigEntryState.LOADED)
    ):
        raise HomeAssistantError("Native Roborock integration is unavailable")
    runtime = native_entry.runtime_data
    device = dr.async_get(hass).async_get(entity.device_id)
    if not isinstance(runtime, RoborockCoordinators) or device is None:
        raise HomeAssistantError("Native Roborock V1 runtime is unavailable")
    matches = [
        coord
        for coord in runtime.v1
        if ("roborock", coord.duid) in device.identifiers
        and native_entry.entry_id == device.config_entry_id
    ]
    if len(matches) != 1:
        raise HomeAssistantError(
            "Could not uniquely resolve the vacuum's native V1 coordinator"
        )
    return matches[0]


def _lan_address(peer: tuple | None) -> bool:
    try:
        address = ip_address(peer[0])
    except (IndexError, TypeError, ValueError):
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return any(address in network for network in _LAN_NETWORKS)


def _lan_mqtt_peer(client: Any) -> bool:
    """Inspect the connected socket; a DNS target can change across reconnects."""
    try:
        socket = client._client.socket()
        return socket is not None and _lan_address(socket.getpeername())
    except (AttributeError, OSError):
        return False


class _LocalBroker:
    """Attach to a native subscribed topic and pin each publish to one LAN client."""

    def __init__(self, channel: MqttChannel) -> None:
        self.channel = channel
        native_session = channel._mqtt_session
        if isinstance(native_session, LazyMqttSession):
            native_session = native_session._session
        if not isinstance(native_session, RoborockMqttSession):
            raise HomeAssistantError("Native MQTT session layout is unsupported")
        self.session = native_session

    def _active_client(self) -> Any:
        client = self.session._client
        if not self.session.connected:
            raise BrokerUnavailable(
                "broker_disconnected", "The native MQTT broker is disconnected"
            )
        if not _lan_mqtt_peer(client):
            raise BrokerUnavailable(
                "broker_outside_lan", "The native MQTT broker peer could not be verified on the LAN"
            )
        return client

    async def subscribe(self, callback: Callable) -> Callable[[], None]:
        # Attach a callback to the already active native subscription. Never call
        # subscribe on the broker, which could start or reconnect a native session.
        self._active_client()
        topic = self.channel._subscribe_topic
        if topic not in self.session._client_subscribed_topics:
            raise BrokerUnavailable(
                "broker_subscription_unavailable",
                "The native vacuum MQTT subscription is unavailable",
            )
        return self.session._listeners.add_callback(
            topic, decoder_callback(self.channel._decoder, callback, LOGGER)
        )

    async def publish(self, message: Any) -> None:
        # The native reconnect loop creates a new aiomqtt.Client each time. Send
        # through precisely the client whose live TCP peer was checked above.
        client = self._active_client()
        await client.publish(
            self.channel._publish_topic, self.channel._encoder(message), qos=0
        )


class NativeTransport:
    """Expose read-only RPCs over direct LAN or the existing local broker."""

    def __init__(self, coordinator: RoborockDataUpdateCoordinator) -> None:
        self.coordinator = coordinator

    def _channel(self) -> V1Channel:
        channel = self.coordinator.device._channel
        if not isinstance(channel, V1Channel):
            raise HomeAssistantError("Native Roborock V1 transport is unsupported")
        return channel

    async def read(self, method: str, params: Any) -> Any:
        if method not in _READ_COMMANDS:
            raise ValueError("Unsupported read-only RPC")
        channel = self._channel()
        strategy = channel._create_local_rpc_strategy()
        direct_link = strategy.channel._transport if strategy else None
        if direct_link and _lan_address(direct_link.get_extra_info("peername")):
            try:
                return await RpcChannel(lambda: [strategy], LOGGER).send_command(
                    method, params=params
                )
            except RoborockException:
                # The add-on broker may be the only working transport for this RPC.
                pass
        mqtt = channel._create_mqtt_rpc_strategy()
        broker = _LocalBroker(mqtt.channel)
        broker._active_client()
        guarded = replace(mqtt, channel=broker, health_manager=None)
        return await RpcChannel(lambda: [guarded], LOGGER).send_command(
            method, params=params
        )

    async def historical_map(self, record_id: int) -> bytes:
        return await self._read_map(
            RoborockCommand.GET_CLEAN_RECORD_MAP, {"start_time": record_id}
        )

    async def refresh_live_map(self) -> None:
        """Publish a fresh frame to the existing, selected floor's map entities."""
        coordinator = self.coordinator
        properties = coordinator.properties_api
        status = properties.status
        if (
            not coordinator.last_update_success
            or status.state not in _MOVING_STATES
            or status.is_locating
            or (flag := status.current_map) is None
        ):
            return

        home = properties.home
        baseline = (home.home_map_content or {}).get(flag)
        if baseline is None or flag not in (home.home_map_info or {}):
            return

        raw = await self._read_map(RoborockCommand.GET_MAP_V1)
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_MAP_BYTES:
            raise ValueError("Live map is missing or exceeded 16 MiB")
        if raw == baseline.raw_api_response:
            return

        await asyncio.to_thread(validate_map_framing, raw)
        content = await properties.map_content.converter.async_parse_map_content(raw)
        if (
            not content.image_content
            or content.map_data is None
            or content.map_data.vacuum_position is None
        ):
            return

        cache = home._home_map_content
        current = (home.home_map_content or {}).get(flag)
        if (
            coordinator.config_entry.state is not ConfigEntryState.LOADED
            or not coordinator.last_update_success
            or status.current_map != flag
            or status.is_locating
            or cache is None
            or current is None
            or current.raw_api_response != baseline.raw_api_response
        ):
            return

        # Notify the existing map entities without restarting the core coordinator's poll timer.
        cache[flag] = content
        coordinator.last_home_update = utcnow()
        coordinator.async_update_listeners()

    async def _read_map(self, command: RoborockCommand, params: Any = None) -> bytes:
        channel = self._channel()
        decode_map = create_map_response_decoder(channel._security_data)

        def decoder(message):
            if message.protocol in _MAP_PROTOCOLS:
                return decode_map(message)
            return None

        mqtt = channel._create_mqtt_rpc_strategy(decoder)
        broker = _LocalBroker(mqtt.channel)
        broker._active_client()
        guarded = replace(mqtt, channel=broker, health_manager=None)
        return await RpcChannel(lambda: [guarded], LOGGER).send_command(
            command, params=params
        )

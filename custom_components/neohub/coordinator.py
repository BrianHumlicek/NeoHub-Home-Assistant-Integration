"""Coordinator for DSC Neo (via NeoHub) integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import SIGNAL_CONNECTION_STATE, SIGNAL_STATE_UPDATED
from .pyneohub import NeoHubClient, NeoHubConnectionError

_LOGGER = logging.getLogger(__name__)

BYPASS_CONFIRM_TIMEOUT = 10


class NeoHubCoordinator:
    """Coordinator to manage NeoHub client and Home Assistant integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        ssl: bool,
        access_token: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self._client = NeoHubClient(
            host=host,
            port=port,
            ssl=ssl,
            access_token=access_token,
        )

        self._unregister_callbacks: list[Callable[[], None]] = []
        self._state_event = asyncio.Event()
        self._bypass_lock = asyncio.Lock()

    @property
    def client(self) -> NeoHubClient:
        """Return the client instance."""
        return self._client

    @property
    def connected(self) -> bool:
        """Return True if connected."""
        return self._client.connected

    @property
    def state(self) -> dict[str, Any]:
        """Return the current state."""
        return self._client.state

    def async_setup(self) -> None:
        """Register callbacks with the client (idempotent)."""
        if not self._unregister_callbacks:
            self._register_callbacks()

    async def async_connect(self) -> bool:
        """Connect to NeoHub. Returns True on success."""
        try:
            await self._client.connect()
        except NeoHubConnectionError as err:
            _LOGGER.warning(
                "Failed to connect to NeoHub (%s:%s): %s",
                self._client.host,
                self._client.port,
                err,
            )
            return False
        return True

    async def async_wait_for_state_update(self, timeout: float) -> bool:
        """Wait for next full_state message. Returns True if received."""
        self._state_event.clear()
        try:
            await asyncio.wait_for(self._state_event.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def async_bypass_zone(
        self,
        session_id: str,
        partition_number: int,
        zone_number: int,
        bypass: bool,
        code: str | None = None,
    ) -> None:
        """Bypass or restore a zone and wait for the panel to confirm.

        NeoHub confirms a bypass with a zone_update carrying the new
        bypassed state, and reports failures with an error message.
        Error messages carry no request ID, so bypass commands are sent
        one at a time and any error inside the wait is taken as this
        command's failure.

        Raises:
            HomeAssistantError: if NeoHub reports an error, the panel does
                not confirm in time, or NeoHub is not connected.
        """
        if not self.connected:
            raise HomeAssistantError("NeoHub is not connected")

        async with self._bypass_lock:
            loop = asyncio.get_running_loop()
            result: asyncio.Future[None] = loop.create_future()

            def _on_zone_update(data: dict[str, Any]) -> None:
                if (
                    data.get("session_id") == session_id
                    and data.get("zone_number") == zone_number
                    and data.get("bypassed") == bypass
                    and not result.done()
                ):
                    result.set_result(None)

            def _on_error(message: str) -> None:
                if not result.done():
                    result.set_exception(
                        HomeAssistantError(f"NeoHub rejected bypass: {message}")
                    )

            unregister_zone = self._client.register_zone_update_callback(
                _on_zone_update
            )
            unregister_error = self._client.register_error_callback(_on_error)
            try:
                await self._client.bypass_zone(
                    session_id, partition_number, zone_number, bypass, code
                )
                await asyncio.wait_for(result, BYPASS_CONFIRM_TIMEOUT)
            except asyncio.TimeoutError as err:
                raise HomeAssistantError(
                    f"Panel did not confirm {'bypass' if bypass else 'unbypass'} "
                    f"of zone {zone_number} within {BYPASS_CONFIRM_TIMEOUT}s"
                ) from err
            finally:
                unregister_zone()
                unregister_error()

    async def async_shutdown(self) -> None:
        """Shut down the coordinator."""
        for unregister in self._unregister_callbacks:
            unregister()
        self._unregister_callbacks.clear()

        await self._client.disconnect()

    def _register_callbacks(self) -> None:
        """Register callbacks with the client."""
        self._unregister_callbacks.append(
            self._client.register_connection_callback(self._handle_connection)
        )
        self._unregister_callbacks.append(
            self._client.register_disconnection_callback(self._handle_disconnection)
        )
        self._unregister_callbacks.append(
            self._client.register_full_state_callback(self._handle_full_state)
        )
        self._unregister_callbacks.append(
            self._client.register_partition_update_callback(
                self._handle_partition_update
            )
        )
        self._unregister_callbacks.append(
            self._client.register_zone_update_callback(self._handle_zone_update)
        )

    def _handle_connection(self) -> None:
        """Handle connection event."""
        async_dispatcher_send(self.hass, SIGNAL_CONNECTION_STATE, True)

    def _handle_disconnection(self) -> None:
        """Handle disconnection event."""
        _LOGGER.warning("DSC Neo disconnected")
        async_dispatcher_send(self.hass, SIGNAL_CONNECTION_STATE, False)

    def _handle_full_state(self, data: dict[str, Any]) -> None:
        """Handle full_state message from client."""
        for session in data.get("sessions", []):
            session_id = session.get("session_id")
            if session_id is None:
                continue

            for partition in session.get("partitions", []):
                pn = partition.get("partition_number")
                if pn is None:
                    continue
                async_dispatcher_send(
                    self.hass,
                    f"{SIGNAL_STATE_UPDATED}_partition_{session_id}_{pn}",
                    partition,
                )

            for zone in session.get("zones", []):
                zn = zone.get("zone_number")
                if zn is None:
                    continue
                async_dispatcher_send(
                    self.hass,
                    f"{SIGNAL_STATE_UPDATED}_zone_{session_id}_{zn}",
                    zone,
                )

        self._state_event.set()

    def _handle_partition_update(self, data: dict[str, Any]) -> None:
        """Handle partition_update message from client."""
        session_id = data.get("session_id")
        partition_number = data.get("partition_number")

        if session_id is None or partition_number is None:
            return

        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_STATE_UPDATED}_partition_{session_id}_{partition_number}",
            data,
        )

    def _handle_zone_update(self, data: dict[str, Any]) -> None:
        """Handle zone_update message from client."""
        session_id = data.get("session_id")
        zone_number = data.get("zone_number")

        if session_id is None or zone_number is None:
            return

        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_STATE_UPDATED}_zone_{session_id}_{zone_number}",
            data,
        )


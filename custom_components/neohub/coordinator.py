"""Coordinator for DSC Neo (via NeoHub) integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import SIGNAL_CONNECTION_STATE, SIGNAL_STATE_UPDATED
from .pyneohub import NeoHubClient, NeoHubConnectionError

_LOGGER = logging.getLogger(__name__)

COMMAND_CONFIRM_TIMEOUT = 10

# Partition statuses that show an arm command was accepted.
ARMING_OR_ARMED = {"arming", "armed_away", "armed_home", "armed_night"}

# Statuses from which a disarm makes a DSC panel clear its zone bypasses.
NOT_DISARMED = ARMING_OR_ARMED | {"pending", "triggered"}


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
        self._command_lock = asyncio.Lock()
        # Last known status per (session_id, partition_number).
        self._partition_status: dict[tuple[str, int], str] = {}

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

    async def _async_command(
        self,
        send: Callable[[], Awaitable[None]],
        confirm_zone: Callable[[dict[str, Any]], bool] | None,
        confirm_partition: Callable[[dict[str, Any]], bool] | None,
        rejected: str,
        timed_out: str,
        show_detail: bool = True,
    ) -> None:
        """Send a panel command and wait for NeoHub to confirm or reject it.

        NeoHub confirms commands with a zone_update or partition_update and
        reports failures with an error message. Error messages carry no
        request ID, so commands are sent one at a time and any error inside
        the wait is taken as this command's failure.

        NeoHub's error text is appended to ``rejected`` unless
        ``show_detail`` is False (used where the panel's reply is a generic
        multi-meaning code that would mislead; it is still logged).

        Raises:
            HomeAssistantError: if NeoHub reports an error, the panel does
                not confirm in time, or NeoHub is not connected.
        """
        if not self.connected:
            raise HomeAssistantError("NeoHub is not connected")

        async with self._command_lock:
            loop = asyncio.get_running_loop()
            result: asyncio.Future[None] = loop.create_future()

            def _confirm(check: Callable[[dict[str, Any]], bool] | None):
                def _cb(data: dict[str, Any]) -> None:
                    if check is not None and check(data) and not result.done():
                        result.set_result(None)
                return _cb

            def _on_error(message: str) -> None:
                if not result.done():
                    _LOGGER.warning("%s NeoHub said: %s", rejected, message)
                    text = f"{rejected} NeoHub said: {message}" if show_detail else rejected
                    result.set_exception(HomeAssistantError(text))

            unregister = [
                self._client.register_zone_update_callback(_confirm(confirm_zone)),
                self._client.register_partition_update_callback(
                    _confirm(confirm_partition)
                ),
                self._client.register_error_callback(_on_error),
            ]
            try:
                await send()
                await asyncio.wait_for(result, COMMAND_CONFIRM_TIMEOUT)
            except asyncio.TimeoutError as err:
                raise HomeAssistantError(timed_out) from err
            finally:
                for unreg in unregister:
                    unreg()

    async def async_bypass_zone(
        self,
        session_id: str,
        partition_number: int,
        zone_number: int,
        bypass: bool,
        code: str | None = None,
    ) -> None:
        """Bypass or restore a zone and wait for the panel to confirm."""
        action = "bypass" if bypass else "restore"
        await self._async_command(
            send=lambda: self._client.bypass_zone(
                session_id, partition_number, zone_number, bypass, code
            ),
            confirm_zone=lambda d: (
                d.get("session_id") == session_id
                and d.get("zone_number") == zone_number
                and d.get("bypassed") == bypass
            ),
            confirm_partition=None,
            rejected=f"The panel rejected the request to {action} zone {zone_number}.",
            timed_out=(
                f"The panel did not confirm the {action} of zone {zone_number} "
                f"within {COMMAND_CONFIRM_TIMEOUT}s."
            ),
        )

    async def async_arm(
        self,
        session_id: str,
        partition_number: int,
        mode: str,
        code: str | None = None,
    ) -> None:
        """Arm a partition (mode: away, home or night) and wait for the panel.

        The panel confirms by moving the partition to arming (exit delay)
        or an armed state. A DSC panel rejects arming when the partition is
        not ready, most often because a zone is open and not bypassed.
        """
        senders = {
            "away": self._client.arm_away,
            "home": self._client.arm_home,
            "night": self._client.arm_night,
        }
        await self._async_command(
            send=lambda: senders[mode](session_id, partition_number, code),
            confirm_zone=None,
            confirm_partition=lambda d: (
                d.get("session_id") == session_id
                and d.get("partition_number") == partition_number
                and d.get("status") in ARMING_OR_ARMED
            ),
            rejected=(
                f"The panel rejected arm {mode}. Check that every zone is closed "
                "or bypassed, then try again."
            ),
            timed_out=(
                f"The panel did not start arming {mode} within "
                f"{COMMAND_CONFIRM_TIMEOUT}s."
            ),
            show_detail=False,
        )

    async def async_disarm(
        self, session_id: str, partition_number: int, code: str | None = None
    ) -> None:
        """Disarm a partition and wait for the panel to confirm."""
        await self._async_command(
            send=lambda: self._client.disarm(session_id, partition_number, code),
            confirm_zone=None,
            confirm_partition=lambda d: (
                d.get("session_id") == session_id
                and d.get("partition_number") == partition_number
                and d.get("status") == "disarmed"
            ),
            rejected="The panel rejected the disarm. Check the access code.",
            timed_out=(
                f"The panel did not confirm the disarm within "
                f"{COMMAND_CONFIRM_TIMEOUT}s."
            ),
        )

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
                if "status" in partition:
                    self._partition_status[(session_id, pn)] = partition["status"]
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

        status = data.get("status")
        previous = self._partition_status.get((session_id, partition_number))
        if status is not None:
            self._partition_status[(session_id, partition_number)] = status

        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_STATE_UPDATED}_partition_{session_id}_{partition_number}",
            data,
        )

        if status == "disarmed" and previous in NOT_DISARMED:
            self._clear_bypasses_after_disarm(session_id, partition_number)

    def _clear_bypasses_after_disarm(
        self, session_id: str, partition_number: int
    ) -> None:
        """Clear bypass flags for a partition's zones after a disarm.

        Workaround: a DSC Neo panel restores every bypassed zone when the
        partition is disarmed, but NeoHub does not currently report that,
        so its bypassed flags go stale. Mirror the panel here until NeoHub
        sends the zone updates itself.
        """
        session = self._client.state.get(session_id, {})
        for zone in session.get("zones", []):
            if not zone.get("bypassed"):
                continue
            if partition_number not in zone.get("partitions", []):
                continue
            zone["bypassed"] = False
            _LOGGER.debug(
                "Zone %s bypass cleared after disarm of partition %s",
                zone.get("zone_number"),
                partition_number,
            )
            async_dispatcher_send(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_zone_{session_id}_{zone['zone_number']}",
                {
                    "session_id": session_id,
                    "zone_number": zone["zone_number"],
                    "bypassed": False,
                },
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


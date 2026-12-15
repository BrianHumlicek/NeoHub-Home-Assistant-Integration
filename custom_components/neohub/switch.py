"""Switch platform for DSC Neo integration: one zone bypass switch per zone."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    BYPASSED_ICON,
    DOMAIN,
    SIGNAL_CONNECTION_STATE,
    SIGNAL_STATE_UPDATED,
)
from .coordinator import NeoHubCoordinator

_LOGGER = logging.getLogger(__name__)

# 24-hour life-safety zones (fire, gas/CO) cannot be bypassed on a DSC Neo
# panel, so no bypass switch is created for them.
NON_BYPASSABLE_DEVICE_CLASSES = {"smoke", "gas"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DSC Neo zone bypass switches."""
    coordinator: NeoHubCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[DscZoneBypassSwitch] = []
    for session_id, session in coordinator.state.items():
        session_name = session.get("name", f"DSC Neo {session_id}")
        for zone in session.get("zones", []):
            if zone.get("device_class") in NON_BYPASSABLE_DEVICE_CLASSES:
                continue
            entities.append(
                DscZoneBypassSwitch(
                    coordinator=coordinator,
                    session_id=session_id,
                    session_name=session_name,
                    zone_number=zone["zone_number"],
                    zone_name=zone.get("name", f"Zone {zone['zone_number']}"),
                    initial_bypassed=zone.get("bypassed", False),
                    partition_list=zone.get("partitions", []),
                )
            )

    async_add_entities(entities)


class DscZoneBypassSwitch(SwitchEntity):
    """Switch that bypasses (on) or restores (off) a DSC Neo zone.

    The state follows the panel: it changes only when NeoHub reports the
    zone's bypassed state, never optimistically.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: NeoHubCoordinator,
        session_id: str,
        session_name: str,
        zone_number: int,
        zone_name: str,
        initial_bypassed: bool,
        partition_list: list[int],
    ) -> None:
        """Initialize the bypass switch."""
        self._coordinator = coordinator
        self._session_id = session_id
        self._zone_number = zone_number
        self._partition_list = partition_list
        self._attr_is_on = initial_bypassed
        self._attr_unique_id = f"{session_id}_zone_{zone_number}_bypass"
        self._attr_name = f"{zone_name} bypass"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, session_id)},
            name=session_name,
            manufacturer="DSC",
            model="Neo",
        )

    @property
    def icon(self) -> str:
        """Return a bypassed or armed-shield icon to match the state."""
        return BYPASSED_ICON if self.is_on else "mdi:shield-check-outline"

    @property
    def available(self) -> bool:
        """Return True if NeoHub is connected and the zone has a partition."""
        return self._coordinator.connected and bool(self._partition_list)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        return {
            "zone_number": self._zone_number,
            "partitions": self._partition_list,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Bypass the zone."""
        await self._async_set_bypass(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Restore (unbypass) the zone."""
        await self._async_set_bypass(False)

    async def _async_set_bypass(self, bypass: bool) -> None:
        if self._attr_is_on == bypass:
            return
        # A zone can belong to several partitions; the panel bypasses it
        # through the first partition it is assigned to.
        await self._coordinator.async_bypass_zone(
            self._session_id,
            self._partition_list[0],
            self._zone_number,
            bypass,
        )

    async def async_added_to_hass(self) -> None:
        """Register dispatch listeners when added to hass."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_STATE_UPDATED}_zone_{self._session_id}_{self._zone_number}",
                self._handle_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CONNECTION_STATE,
                self._handle_connection_state,
            )
        )

    @callback
    def _handle_update(self, data: dict[str, Any]) -> None:
        """Handle a zone state update."""
        if "bypassed" in data:
            self._attr_is_on = data["bypassed"]
        if "partitions" in data:
            self._partition_list = data["partitions"]
        self.async_write_ha_state()

    @callback
    def _handle_connection_state(self, connected: bool) -> None:
        """Handle a connection state change."""
        self.async_write_ha_state()

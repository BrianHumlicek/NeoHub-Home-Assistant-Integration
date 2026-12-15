"""Sensor platform for DSC Neo integration: per-zone status (open/closed + bypass)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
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

ZONE_STATUS_OPTIONS = ["closed", "open", "closed_bypassed", "open_bypassed"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DSC Neo zone status sensors."""
    coordinator: NeoHubCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[DscZoneStatusSensor] = []
    for session_id, session in coordinator.state.items():
        session_name = session.get("name", f"DSC Neo {session_id}")
        for zone in session.get("zones", []):
            entities.append(
                DscZoneStatusSensor(
                    coordinator=coordinator,
                    session_id=session_id,
                    session_name=session_name,
                    zone_number=zone["zone_number"],
                    zone_name=zone.get("name", f"Zone {zone['zone_number']}"),
                    initial_open=zone.get("open", False),
                    initial_bypassed=zone.get("bypassed", False),
                )
            )

    async_add_entities(entities)


class DscZoneStatusSensor(SensorEntity):
    """Combined zone status: Closed, Open, Closed (bypassed), Open (bypassed).

    Disabled by default; enable the ones you want to show on a dashboard.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ZONE_STATUS_OPTIONS
    _attr_translation_key = "zone_status"
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: NeoHubCoordinator,
        session_id: str,
        session_name: str,
        zone_number: int,
        zone_name: str,
        initial_open: bool,
        initial_bypassed: bool,
    ) -> None:
        """Initialize the zone status sensor."""
        self._coordinator = coordinator
        self._session_id = session_id
        self._zone_number = zone_number
        self._open = initial_open
        self._bypassed = initial_bypassed
        self._attr_unique_id = f"{session_id}_zone_{zone_number}_status"
        self._attr_name = f"{zone_name} status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, session_id)},
            name=session_name,
            manufacturer="DSC",
            model="Neo",
        )

    @property
    def native_value(self) -> str:
        """Return the combined zone status."""
        base = "open" if self._open else "closed"
        return f"{base}_bypassed" if self._bypassed else base

    @property
    def icon(self) -> str:
        """Return the bypassed icon, or an open/closed icon."""
        if self._bypassed:
            return BYPASSED_ICON
        return "mdi:alert-circle-outline" if self._open else "mdi:check-circle-outline"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        return {
            "zone_number": self._zone_number,
            "open": self._open,
            "bypassed": self._bypassed,
        }

    @property
    def available(self) -> bool:
        """Return True if NeoHub is connected."""
        return self._coordinator.connected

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
        if "open" in data:
            self._open = data["open"]
        if "bypassed" in data:
            self._bypassed = data["bypassed"]
        self.async_write_ha_state()

    @callback
    def _handle_connection_state(self, connected: bool) -> None:
        """Handle a connection state change."""
        self.async_write_ha_state()

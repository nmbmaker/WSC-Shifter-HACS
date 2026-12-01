"""Manual refresh button for Work Shift Calendar."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import WscShifterCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord: WscShifterCoordinator = entry.runtime_data
    async_add_entities([WscRefreshButton(coord, entry)])


class WscRefreshButton(CoordinatorEntity[WscShifterCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Sync Schedule Now"
    _attr_icon = "mdi:cloud-refresh"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_refresh"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=coordinator.data.calendar_name,
        )

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()

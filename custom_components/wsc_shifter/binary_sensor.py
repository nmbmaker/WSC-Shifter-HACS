"""Binary sensors for active shift and ORD commute window."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .const import DOMAIN
from .coordinator import WscShifterCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord: WscShifterCoordinator = entry.runtime_data
    async_add_entities(
        [
            WscOnDutyBinarySensor(coord, entry),
            WscCommuteWindowBinarySensor(coord, entry),
        ]
    )


class WscOnDutyBinarySensor(CoordinatorEntity[WscShifterCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "On Duty"
    _attr_icon = "mdi:airplane-wrench"

    def __init__(self, coordinator: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_on_duty"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=coordinator.data.calendar_name,
        )

    @property
    def is_on(self) -> bool:
        now = dt_util.now()
        for item in self.coordinator.data.items:
            if not item.is_work or item.all_day or item.duration_hours <= 0 or not item.start_dt:
                continue
            end = item.effective_end_dt or item.end_dt
            if end and item.start_dt <= now <= end:
                return True
        return False


class WscCommuteWindowBinarySensor(
    CoordinatorEntity[WscShifterCoordinator], BinarySensorEntity
):
    _attr_has_entity_name = True
    _attr_name = "Commute Window"
    _attr_icon = "mdi:badge-account-horizontal"

    def __init__(self, coordinator: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_commute_window"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=coordinator.data.calendar_name,
        )

    @property
    def is_on(self) -> bool:
        now = dt_util.now()
        before = self.coordinator.commute_before
        after = self.coordinator.commute_after
        for item in self.coordinator.data.items:
            if not item.is_work or item.all_day or item.duration_hours <= 0 or not item.start_dt:
                continue
            end = item.effective_end_dt or item.end_dt
            if end and (item.start_dt - before) <= now <= (end + after):
                return True
        return False

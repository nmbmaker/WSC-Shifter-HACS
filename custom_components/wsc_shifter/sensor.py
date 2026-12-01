"""Sensors for Work Shift Calendar."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .api import ScheduledItem
from .const import DOMAIN
from .coordinator import WscShifterCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord: WscShifterCoordinator = entry.runtime_data
    async_add_entities(
        [
            WscStatusSensor(coord, entry),
            WscShiftAreaSensor(coord, entry),
            WscNextShiftSensor(coord, entry),
            WscMonthHoursSensor(coord, entry),
            WscNextPaydaySensor(coord, entry),
            WscBackupFileSensor(coord, entry),
        ]
    )


class _BaseWscSensor(CoordinatorEntity[WscShifterCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: WscShifterCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=coordinator.data.calendar_name,
        )

    def _active_or_commute_work_item(self) -> tuple[str | None, ScheduledItem | None]:
        now = dt_util.now()
        for item in self.coordinator.data.items:
            if not item.is_work or not item.start_dt:
                continue
            end = item.effective_end_dt or item.end_dt
            if end and item.start_dt <= now <= end:
                return ("working", item)
        for item in self.coordinator.data.items:
            if not item.is_work or not item.start_dt:
                continue
            end = item.effective_end_dt or item.end_dt
            if end and (item.start_dt - self.coordinator.commute_before) <= now <= (
                end + self.coordinator.commute_after
            ):
                return ("commute", item)
        return (None, None)


class WscStatusSensor(_BaseWscSensor):
    _attr_name = "Current Status"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "current_status")

    @property
    def native_value(self) -> str:
        phase, item = self._active_or_commute_work_item()
        if phase == "working" and item:
            return f"Working ({item.shift.abbr})"
        if phase == "commute" and item:
            return f"Commute ({item.shift.abbr})"
        today = dt_util.now().date()
        for i in self.coordinator.data.items:
            if i.day == today and not i.is_work and i.shift.abbr not in {"$$$"}:
                return f"Off ({i.shift.abbr})"
        return "Off Duty"


class WscShiftAreaSensor(_BaseWscSensor):
    _attr_name = "Shift Area"
    _attr_icon = "mdi:airport"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "shift_area")

    @property
    def native_value(self) -> str:
        _, item = self._active_or_commute_work_item()
        return item.shift.area if item else "None"


class WscNextShiftSensor(_BaseWscSensor):
    _attr_name = "Next Shift"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-start"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "next_shift")

    def _next_item(self) -> ScheduledItem | None:
        now = dt_util.now()
        for item in self.coordinator.data.items:
            if item.is_work and not item.all_day and item.start_dt and item.start_dt > now:
                return item
        return None

    @property
    def native_value(self) -> datetime | None:
        nxt = self._next_item()
        return nxt.start_dt if nxt else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        nxt = self._next_item()
        if not nxt:
            return {}
        return {
            "shift_name": nxt.shift.name,
            "shift_code": nxt.shift.abbr,
            "area": nxt.shift.area,
            "end_time": (nxt.effective_end_dt or nxt.end_dt).isoformat(),
            "duration_hours": nxt.duration_hours,
            "has_4_over": nxt.has_4_over,
            "color": nxt.shift.color_hex,
            "notes": nxt.notes,
        }


class WscMonthHoursSensor(_BaseWscSensor):
    _attr_name = "Monthly Scheduled Hours"
    _attr_native_unit_of_measurement = "h"
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_hours")

    @property
    def native_value(self) -> float:
        now = dt_util.now()
        total = sum(
            i.duration_hours
            for i in self.coordinator.data.items
            if i.is_work and i.day.year == now.year and i.day.month == now.month
        )
        return round(total, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.now()
        ot = sum(
            i.overtime_hours
            for i in self.coordinator.data.items
            if i.day.year == now.year and i.day.month == now.month
        )
        shifts_cnt = sum(
            1
            for i in self.coordinator.data.items
            if i.is_work and i.day.year == now.year and i.day.month == now.month
        )
        return {"overtime_hours": round(ot, 2), "shifts_this_month": shifts_cnt}


class WscNextPaydaySensor(_BaseWscSensor):
    _attr_name = "Next PayDay"
    _attr_device_class = SensorDeviceClass.DATE
    _attr_icon = "mdi:cash-multiple"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "next_payday")

    @property
    def native_value(self) -> date | None:
        today = dt_util.now().date()
        for i in self.coordinator.data.items:
            if i.day >= today and (
                i.shift.abbr == "$$$" or "PAYDAY" in i.shift.name.upper()
            ):
                return i.day
        return None


class WscBackupFileSensor(_BaseWscSensor):
    _attr_name = "Loaded Backup"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:database-check"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "loaded_backup")

    @property
    def native_value(self) -> str:
        return self.coordinator.data.source_file

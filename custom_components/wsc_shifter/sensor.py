"""Sensors for Work Shift Calendar (Worked vs Paid Hours, Pay Period & Monthly)."""
from __future__ import annotations

import calendar as pycal
from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .api import ScheduledItem, extract_backup_date, get_pay_period_bounds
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
            WscPayPeriodWorkedSensor(coord, entry),
            WscPayPeriodPaidSensor(coord, entry),
            WscMonthWorkedSensor(coord, entry),
            WscMonthPaidSensor(coord, entry),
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
            if not item.is_work or item.all_day or item.duration_hours <= 0 or not item.start_dt:
                continue
            end = item.effective_end_dt or item.end_dt
            if end and item.start_dt <= now <= end:
                return ("working", item)
        for item in self.coordinator.data.items:
            if not item.is_work or item.all_day or item.duration_hours <= 0 or not item.start_dt:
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

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        phase, item = self._active_or_commute_work_item()
        attrs: dict[str, Any] = {
            "active_day_reset": self.coordinator.data.active_day_reset,
            "phase": phase or "off_duty",
        }
        if item:
            attrs.update(
                {
                    "shift_name": item.shift.name,
                    "shift_code": item.shift.abbr,
                    "area": item.shift.area,
                    "worked_hours": round(item.worked_hours, 2),
                    "paid_hours": round(item.paid_hours, 2),
                    "pay_rule": item.pay_rule,
                    "notes": item.notes,
                }
            )
        return attrs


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
            if (
                item.is_work
                and not item.all_day
                and item.duration_hours > 0
                and item.start_dt
                and item.start_dt > now
            ):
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
        end_dt = nxt.effective_end_dt or nxt.end_dt
        return {
            "shift_name": nxt.shift.name,
            "shift_code": nxt.shift.abbr,
            "area": nxt.shift.area,
            "end_time": end_dt.isoformat() if end_dt else None,
            "worked_hours": round(nxt.worked_hours, 2),
            "paid_hours": round(nxt.paid_hours, 2),
            "pay_rule": nxt.pay_rule,
            "has_4_over": nxt.has_4_over,
            "color": nxt.shift.color_hex,
            "notes": nxt.notes,
        }


class WscPayPeriodWorkedSensor(_BaseWscSensor):
    _attr_name = "Pay Period Hours Worked"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:wrench-clock"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "pay_period_hours_worked")

    @property
    def native_value(self) -> float:
        start, end, _ = get_pay_period_bounds(dt_util.now().date())
        return round(self.coordinator.data.summarize_range(start, end).worked_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end, payday = get_pay_period_bounds(dt_util.now().date())
        summary = self.coordinator.data.summarize_range(start, end)
        return {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "payday_friday": payday.isoformat(),
            "active_day_reset": self.coordinator.data.active_day_reset,
            **summary.as_attributes(),
        }


class WscPayPeriodPaidSensor(_BaseWscSensor):
    _attr_name = "Pay Period Hours Paid"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:cash-clock"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "pay_period_hours_paid")

    @property
    def native_value(self) -> float:
        start, end, _ = get_pay_period_bounds(dt_util.now().date())
        return round(self.coordinator.data.summarize_range(start, end).paid_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end, payday = get_pay_period_bounds(dt_util.now().date())
        summary = self.coordinator.data.summarize_range(start, end)
        prev_start = start - (end - start) - date.resolution
        prev_end = start - date.resolution
        prev_summary = self.coordinator.data.summarize_range(prev_start, prev_end)
        return {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "payday_friday": payday.isoformat(),
            "active_day_reset": self.coordinator.data.active_day_reset,
            **summary.as_attributes(),
            "previous_period_range": f"{prev_start.isoformat()} to {prev_end.isoformat()}",
            "previous_period_worked": round(prev_summary.worked_hours, 2),
            "previous_period_worked_hhmm": prev_summary.as_attributes()["worked_hhmm"],
            "previous_period_paid": round(prev_summary.paid_hours, 2),
            "previous_period_paid_hhmm": prev_summary.as_attributes()["paid_hhmm"],
        }


class WscMonthWorkedSensor(_BaseWscSensor):
    _attr_name = "Monthly Hours Worked"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_hours")

    def _month_bounds(self) -> tuple[date, date]:
        today = dt_util.now().date()
        last_day = pycal.monthrange(today.year, today.month)[1]
        return date(today.year, today.month, 1), date(today.year, today.month, last_day)

    @property
    def native_value(self) -> float:
        start, end = self._month_bounds()
        return round(self.coordinator.data.summarize_range(start, end).worked_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self._month_bounds()
        return self.coordinator.data.summarize_range(start, end).as_attributes()


class WscMonthPaidSensor(_BaseWscSensor):
    _attr_name = "Monthly Hours Paid"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:cash-check"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_hours_paid")

    def _month_bounds(self) -> tuple[date, date]:
        today = dt_util.now().date()
        last_day = pycal.monthrange(today.year, today.month)[1]
        return date(today.year, today.month, 1), date(today.year, today.month, last_day)

    @property
    def native_value(self) -> float:
        start, end = self._month_bounds()
        return round(self.coordinator.data.summarize_range(start, end).paid_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self._month_bounds()
        return self.coordinator.data.summarize_range(start, end).as_attributes()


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
        _, _, fallback_friday = get_pay_period_bounds(today)
        return fallback_friday


class WscBackupFileSensor(_BaseWscSensor):
    _attr_name = "Loaded Backup"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:database-check"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "loaded_backup")

    @property
    def native_value(self) -> str:
        return self.coordinator.data.source_file

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        fname = self.coordinator.data.source_file
        b_date = extract_backup_date(fname)
        age_days = (dt_util.now().date() - b_date).days if b_date else None
        return {
            "backup_date": b_date.isoformat() if b_date else None,
            "backup_age_days": age_days,
            "active_day_reset": self.coordinator.data.active_day_reset,
        }

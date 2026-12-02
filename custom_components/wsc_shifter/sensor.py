"""Sensors for Work Shift Calendar (Day-Reset Split Worked vs Future, Pay Period & Monthly)."""
from __future__ import annotations

import calendar as pycal
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .api import (
    HoursSummary,
    ScheduledItem,
    compute_workday_bucket,
    extract_backup_date,
    get_pay_period_bounds,
)
from .const import DOMAIN
from .coordinator import WscShifterCoordinator


def _parse_reset_str(rst_str: str) -> time:
    """Parse 'HH:MM' active reset string into a time object (defaults to 21:00)."""
    try:
        h, m = rst_str.strip().split(":", 1)
        return time(int(h), int(m))
    except Exception:
        return time(21, 0)


def _item_in_worked_window(item: ScheduledItem, now: datetime) -> bool:
    """Return True once 'now' has reached this item's 24h day-reset bucket (or shift start).

    - Timed shifts (e.g. 21:00 3H or 07:00 Class): compares item's 24h workday bucket
      against the currently active 24h workday bucket at `now`, OR `start_dt <= now`.
      Example on Dec 1 at 19:59 (reset 21:00):
        * Active bucket is Nov 30 21:00 -> Dec 1 21:00.
        * A Dec 1 07:00 Class belongs to Nov 30 21:00 bucket -> Worked!
        * A Dec 1 21:00 3H shift belongs to Dec 1 21:00 bucket -> stays Future until 21:00!
    - All-day items (VDAT, FloH, Sick, FT): flip at the active day-reset boundary on
      the evening prior (when that workday begins) or if item.day < now.date().
    """
    rst_t = _parse_reset_str(item.active_reset_time)
    active_bucket = compute_workday_bucket(now, rst_t)

    if not item.all_day and item.start_dt is not None:
        item_bucket = compute_workday_bucket(item.start_dt, rst_t)
        return item_bucket <= active_bucket or item.start_dt <= now

    # All-day non-timed credit (VDAT, Sick, FT): align to the workday that covers item.day
    # Under a >=12:00 evening reset (like 21:00), Tuesday's midnight shift/PTO starts Monday 21:00;
    # under a morning reset (like 06:00), Tuesday's workday starts Tuesday 06:00.
    if rst_t.hour >= 12:
        item_reset_start = datetime.combine(
            item.day - timedelta(days=1), rst_t, tzinfo=now.tzinfo
        )
    else:
        item_reset_start = datetime.combine(item.day, rst_t, tzinfo=now.tzinfo)
    return now >= item_reset_start


def _accumulate_item(tot: HoursSummary, i: ScheduledItem) -> None:
    tot.worked_hours += i.worked_hours
    tot.paid_hours += i.paid_hours
    tot.straight_1x_hours += i.straight_1x_hours
    tot.holiday_1_5x_hours += i.holiday_1_5x_hours
    tot.ot_1_5x_hours += i.ot_1_5x_hours
    tot.ft_1_75x_hours += i.ft_1_75x_hours
    tot.dt_2x_hours += i.dt_2x_hours
    tot.pto_paid_hours += i.pto_paid_hours
    tot.jc_hours += i.jc_hours
    tot.class_guarantee_hours += i.class_guarantee_hours
    if i.worked_hours > 0 and not i.shift.is_field_trip:
        tot.shifts_count += 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord: WscShifterCoordinator = entry.runtime_data
    entities: list[_BaseWscSensor] = [
        WscStatusSensor(coord, entry),
        WscShiftAreaSensor(coord, entry),
        WscNextShiftSensor(coord, entry),
        WscPayPeriodWorkedSensor(coord, entry),
        WscPayPeriodPaidSensor(coord, entry),
        WscPayPeriodFutureScheduledSensor(coord, entry),
        WscPayPeriodFuturePaidSensor(coord, entry),
        WscMonthWorkedSensor(coord, entry),
        WscMonthPaidSensor(coord, entry),
        WscMonthFutureScheduledSensor(coord, entry),
        WscMonthFuturePaidSensor(coord, entry),
        WscNextPaydaySensor(coord, entry),
        WscBackupFileSensor(coord, entry),
    ]
    async_add_entities(entities)

    # Schedule an exact state refresh every day right on the active_day_reset second (e.g. 21:00:00)
    unsub_holder: list[CALLBACK_TYPE | None] = [None]

    @callback
    def _schedule_next_reset_tick() -> None:
        now = dt_util.now()
        rst_t = _parse_reset_str(coord.data.active_day_reset)
        nxt_tick = datetime.combine(now.date(), rst_t, tzinfo=now.tzinfo)
        if nxt_tick <= now:
            nxt_tick += timedelta(days=1)
        # Add 1 second buffer so `now >= reset` is guaranteed True when callback fires
        nxt_tick += timedelta(seconds=1)

        @callback
        def _on_reset_boundary(_now: datetime) -> None:
            for ent in entities:
                if ent.hass is not None:
                    ent.async_write_ha_state()
            _schedule_next_reset_tick()

        unsub_holder[0] = async_track_point_in_time(hass, _on_reset_boundary, nxt_tick)

    _schedule_next_reset_tick()

    @callback
    def _cleanup_timer() -> None:
        if unsub_holder[0] is not None:
            unsub_holder[0]()
            unsub_holder[0] = None

    entry.async_on_unload(_cleanup_timer)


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

    def _active_workday_reference_date(self) -> date:
        """Anchor Pay Period & Month selection to the active day-reset clock."""
        now = dt_util.now()
        rst_t = _parse_reset_str(self.coordinator.data.active_day_reset)
        bucket = compute_workday_bucket(now, rst_t)
        return bucket.date()

    def _month_bounds(self) -> tuple[date, date]:
        today = dt_util.now().date()
        last_day = pycal.monthrange(today.year, today.month)[1]
        return date(today.year, today.month, 1), date(today.year, today.month, last_day)

    def _split_summaries(
        self, start: date, end: date
    ) -> tuple[HoursSummary, HoursSummary, HoursSummary]:
        """Partition [start, end] items into (worked, future, projected) at exact day-reset time."""
        now = dt_util.now()
        worked = HoursSummary()
        future = HoursSummary()
        projected = HoursSummary()

        for item in self.coordinator.data.items:
            if not (start <= item.day <= end):
                continue
            _accumulate_item(projected, item)
            if _item_in_worked_window(item, now):
                _accumulate_item(worked, item)
            else:
                _accumulate_item(future, item)

        return worked, future, projected

    @staticmethod
    def _projection_rollups(
        worked: HoursSummary, future: HoursSummary, projected: HoursSummary
    ) -> dict[str, Any]:
        w_attr = worked.as_attributes()
        f_attr = future.as_attributes()
        p_attr = projected.as_attributes()
        return {
            "worked_to_date_hours": w_attr["worked_hours"],
            "worked_to_date_hhmm": w_attr["worked_hhmm"],
            "paid_to_date_hours": w_attr["paid_hours"],
            "paid_to_date_hhmm": w_attr["paid_hhmm"],
            "future_scheduled_hours": f_attr["worked_hours"],
            "future_scheduled_hhmm": f_attr["worked_hhmm"],
            "future_paid_hours": f_attr["paid_hours"],
            "future_paid_hhmm": f_attr["paid_hhmm"],
            "projected_worked_hours": p_attr["worked_hours"],
            "projected_worked_hhmm": p_attr["worked_hhmm"],
            "projected_paid_hours": p_attr["paid_hours"],
            "projected_paid_hhmm": p_attr["paid_hhmm"],
        }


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


# ==========================================================
# PAY PERIOD SENSORS (SPLITS AT EXACT DAY-RESET BOUNDARY)
# ==========================================================


class WscPayPeriodWorkedSensor(_BaseWscSensor):
    _attr_name = "Pay Period Hours Worked"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:wrench-clock"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "pay_period_hours_worked")

    @property
    def native_value(self) -> float:
        start, end, _ = get_pay_period_bounds(self._active_workday_reference_date())
        worked, _, _ = self._split_summaries(start, end)
        return round(worked.worked_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end, payday = get_pay_period_bounds(self._active_workday_reference_date())
        worked, future, projected = self._split_summaries(start, end)
        return {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "payday_friday": payday.isoformat(),
            "active_day_reset": self.coordinator.data.active_day_reset,
            **worked.as_attributes(),
            **self._projection_rollups(worked, future, projected),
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
        start, end, _ = get_pay_period_bounds(self._active_workday_reference_date())
        worked, _, _ = self._split_summaries(start, end)
        return round(worked.paid_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end, payday = get_pay_period_bounds(self._active_workday_reference_date())
        worked, future, projected = self._split_summaries(start, end)
        prev_start = start - timedelta(days=14)
        prev_end = start - timedelta(days=1)
        prev_summary = self.coordinator.data.summarize_range(prev_start, prev_end)
        prev_attr = prev_summary.as_attributes()
        return {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "payday_friday": payday.isoformat(),
            "active_day_reset": self.coordinator.data.active_day_reset,
            **worked.as_attributes(),
            **self._projection_rollups(worked, future, projected),
            "previous_period_range": f"{prev_start.isoformat()} to {prev_end.isoformat()}",
            "previous_period_worked": prev_attr["worked_hours"],
            "previous_period_worked_hhmm": prev_attr["worked_hhmm"],
            "previous_period_paid": prev_attr["paid_hours"],
            "previous_period_paid_hhmm": prev_attr["paid_hhmm"],
        }


class WscPayPeriodFutureScheduledSensor(_BaseWscSensor):
    _attr_name = "Pay Period Future Scheduled Hours"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-clock-outline"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "pay_period_future_scheduled_hours")

    @property
    def native_value(self) -> float:
        start, end, _ = get_pay_period_bounds(self._active_workday_reference_date())
        _, future, _ = self._split_summaries(start, end)
        return round(future.worked_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end, payday = get_pay_period_bounds(self._active_workday_reference_date())
        worked, future, projected = self._split_summaries(start, end)
        return {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "payday_friday": payday.isoformat(),
            "active_day_reset": self.coordinator.data.active_day_reset,
            **future.as_attributes(),
            **self._projection_rollups(worked, future, projected),
        }


class WscPayPeriodFuturePaidSensor(_BaseWscSensor):
    _attr_name = "Pay Period Future Paid Hours"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:cash-fast"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "pay_period_future_paid_hours")

    @property
    def native_value(self) -> float:
        start, end, _ = get_pay_period_bounds(self._active_workday_reference_date())
        _, future, _ = self._split_summaries(start, end)
        return round(future.paid_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end, payday = get_pay_period_bounds(self._active_workday_reference_date())
        worked, future, projected = self._split_summaries(start, end)
        return {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "payday_friday": payday.isoformat(),
            "active_day_reset": self.coordinator.data.active_day_reset,
            **future.as_attributes(),
            **self._projection_rollups(worked, future, projected),
        }


# ==========================================================
# MONTHLY SENSORS (SPLITS AT EXACT DAY-RESET BOUNDARY)
# ==========================================================


class WscMonthWorkedSensor(_BaseWscSensor):
    _attr_name = "Monthly Hours Worked"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_hours")

    @property
    def native_value(self) -> float:
        start, end = self._month_bounds()
        worked, _, _ = self._split_summaries(start, end)
        return round(worked.worked_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self._month_bounds()
        worked, future, projected = self._split_summaries(start, end)
        return {
            "active_day_reset": self.coordinator.data.active_day_reset,
            **worked.as_attributes(),
            **self._projection_rollups(worked, future, projected),
        }


class WscMonthPaidSensor(_BaseWscSensor):
    _attr_name = "Monthly Hours Paid"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:cash-check"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_hours_paid")

    @property
    def native_value(self) -> float:
        start, end = self._month_bounds()
        worked, _, _ = self._split_summaries(start, end)
        return round(worked.paid_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self._month_bounds()
        worked, future, projected = self._split_summaries(start, end)
        return {
            "active_day_reset": self.coordinator.data.active_day_reset,
            **worked.as_attributes(),
            **self._projection_rollups(worked, future, projected),
        }


class WscMonthFutureScheduledSensor(_BaseWscSensor):
    _attr_name = "Monthly Future Scheduled Hours"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-month-outline"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_future_scheduled_hours")

    @property
    def native_value(self) -> float:
        start, end = self._month_bounds()
        _, future, _ = self._split_summaries(start, end)
        return round(future.worked_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self._month_bounds()
        worked, future, projected = self._split_summaries(start, end)
        return {
            "active_day_reset": self.coordinator.data.active_day_reset,
            **future.as_attributes(),
            **self._projection_rollups(worked, future, projected),
        }


class WscMonthFuturePaidSensor(_BaseWscSensor):
    _attr_name = "Monthly Future Paid Hours"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:cash-plus"

    def __init__(self, coord: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coord, entry, "month_future_paid_hours")

    @property
    def native_value(self) -> float:
        start, end = self._month_bounds()
        _, future, _ = self._split_summaries(start, end)
        return round(future.paid_hours, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self._month_bounds()
        worked, future, projected = self._split_summaries(start, end)
        return {
            "active_day_reset": self.coordinator.data.active_day_reset,
            **future.as_attributes(),
            **self._projection_rollups(worked, future, projected),
        }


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

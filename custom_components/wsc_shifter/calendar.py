"""Calendar entity for Work Shift Calendar."""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .api import ScheduledItem
from .const import DOMAIN
from .coordinator import WscShifterCoordinator


def _to_calendar_event(item: ScheduledItem) -> CalendarEvent:
    badges: list[str] = []
    if item.has_4_over:
        badges.append("+4-Over")
    if item.was_overlap_trimmed:
        badges.append("Double")
    if item.has_no_lunch:
        badges.append("NL")
    if item.has_jc:
        badges.append("JC")
    suffix = f" ({', '.join(badges)})" if badges else ""
    summary = f"{item.shift.name}{suffix}"

    desc_parts = [f"Code: {item.shift.abbr}"]
    if item.is_work or item.paid_hours > 0:
        if item.shift.area != "None":
            desc_parts.append(f"Area: {item.shift.area}")
        desc_parts.append(f"Worked: {item.worked_hours:.2f}h -> Paid: {item.paid_hours:.2f}h")
        desc_parts.append(f"Rule: {item.pay_rule}")
    if item.notes:
        desc_parts.append(f"Notes: {item.notes}")

    if item.all_day:
        return CalendarEvent(
            start=item.day,
            end=item.day + timedelta(days=1),
            summary=summary,
            description=" | ".join(desc_parts),
        )
    return CalendarEvent(
        start=item.start_dt,
        end=item.effective_end_dt or item.end_dt,
        summary=summary,
        description=" | ".join(desc_parts),
        location=item.shift.area if item.shift.area != "None" else None,
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: WscShifterCoordinator = entry.runtime_data
    async_add_entities([WscCalendarEntity(coordinator, entry)])


class WscCalendarEntity(CoordinatorEntity[WscShifterCoordinator], CalendarEntity):
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator: WscShifterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_calendar"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=coordinator.data.calendar_name,
            manufacturer="LRHSoft",
            model="Work Shift Calendar SQLite",
        )

    @property
    def event(self) -> CalendarEvent | None:
        now = dt_util.now()
        timed_work = [
            i
            for i in self.coordinator.data.items
            if i.is_work
            and not i.all_day
            and i.duration_hours > 0
            and i.start_dt
            and (i.effective_end_dt or i.end_dt)
        ]
        for item in timed_work:
            end = item.effective_end_dt or item.end_dt
            if item.start_dt <= now <= end:
                return _to_calendar_event(item)
        for item in timed_work:
            if item.start_dt > now:
                return _to_calendar_event(item)
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        events: list[CalendarEvent] = []
        for item in self.coordinator.data.items:
            if item.is_work and not item.all_day and item.duration_hours <= 0:
                continue
            ev_start = item.start_dt
            ev_end = item.effective_end_dt or item.end_dt
            if ev_start and ev_end and ev_end > start_date and ev_start < end_date:
                events.append(_to_calendar_event(item))
        return events

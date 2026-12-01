# WSC-Shifter-HACS

Home Assistant custom integration for **Work Shift Calendar (Shifter PRO)** by LRHSoft (`com.lrhsoft.shiftercalendar`).

Syncs your native SQLite backup automatically from Google Drive (`WorkShiftCalendarBackups`) via a lightweight Google Apps Script Web App—with zero Google Cloud OAuth maintenance and zero Google Calendar clutter.

## Entities Created
- `calendar.<calendar_name>` — Full multi-month shift & event calendar (handles overnight shifts, `PayDay` + shift combos, and `+4-Over` extensions).
- `binary_sensor.<calendar_name>_on_duty` — `on` during active work shifts (ignores PTO/Holiday placeholders like `VDAT` and `FloH`).
- `binary_sensor.<calendar_name>_commute_window` — `on` from `N` minutes before shift start until `M` minutes after shift end.
- `sensor.<calendar_name>_current_status` — `Working (3H)`, `Commute (3H)`, `Off (VDAT)`, or `Off Duty`.
- `sensor.<calendar_name>_shift_area` — `Hangar`, `Terminal`, `Training`, or `None`.
- `sensor.<calendar_name>_next_shift` — Timestamp of next scheduled work shift with full metadata attributes.
- `sensor.<calendar_name>_monthly_scheduled_hours` — Total scheduled hours + overtime attribute.
- `sensor.<calendar_name>_next_payday` — Date of next `$$$` / `PayDay` marker.
- `sensor.<calendar_name>_loaded_backup` — Diagnostic sensor showing the active SQLite backup filename.
- `button.<calendar_name>_sync_schedule_now` — Force immediate Google Drive sync.

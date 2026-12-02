# WSC-Shifter-HACS (v1.2.0)

Home Assistant custom integration for **Work Shift Calendar (Shifter PRO)** by LRHSoft (`com.lrhsoft.shiftercalendar`), featuring full United Airlines Tech Ops / IBT shift, overtime, double-shift, field trip, no-lunch, and job-continuation pay calculation.

## Entities Created
- `calendar.<calendar_name>` — Full multi-month shift & event calendar (handles overnight shifts, `PayDay` + shift combos, `+4-Over`, trimmed doubles, and `JC` punch-outs).
- `binary_sensor.<calendar_name>_on_duty` — `on` during active physical work shifts (ignores PTO/Holiday/Sick placeholders).
- `binary_sensor.<calendar_name>_commute_window` — `on` from `N` minutes before shift start until `M` minutes after effective shift end.
- `sensor.<calendar_name>_current_status` — `Working (3H)`, `Commute (3H)`, `Off (VDAT)`, or `Off Duty`.
- `sensor.<calendar_name>_shift_area` — `Hangar`, `Terminal`, `Training`, `Company Business`, or `None`.
- `sensor.<calendar_name>_next_shift` — Timestamp of next scheduled work shift with `worked_hours`, `paid_hours`, and `pay_rule` attributes.
- `sensor.<calendar_name>_pay_period_hours_worked` — Bi-weekly physical hours worked (14-day Sun–Sat cycle anchored to `2026-11-01`).
- `sensor.<calendar_name>_pay_period_hours_paid` — Bi-weekly multiplied hours paid + full `1x`/`1.5x`/`1.75x`/`2x`/`PTO`/`JC` breakdown and previous closed pay period attributes.
- `sensor.<calendar_name>_monthly_hours_worked` — Calendar month physical hours worked.
- `sensor.<calendar_name>_monthly_hours_paid` — Calendar month multiplied hours paid.
- `sensor.<calendar_name>_next_payday` — Date of next `$$$` / `PayDay` marker.
- `sensor.<calendar_name>_loaded_backup` — Diagnostic sensor showing the active SQLite backup filename and `backup_age_days`.
- `button.<calendar_name>_sync_schedule_now` — Force immediate Google Drive sync.

## Shifter Day Note Tags
- `OT` / `RDO` — Marks an RDO overtime pickup (`1.5x` up to 12h worked, `2.0x` >12h on 1st RDO; `2.0x` all day on 2nd+ RDO workday until next regular shift).
- `DT` / `Trade` — Day-trade (`1.0x` straight time; does not advance RDO OT counter).
- `NL` / `No Lunch` — Adds `+0.5h` worked (`1.5x`) without shifting end time and advances `2.0x` threshold 30m earlier.
- `JC xxxx` (e.g. `JC 0815` or `JC 08:15`) — Job Continuation: `<=60m` past scheduled/4-over/double end pays `1.0h` physical; `>60m` pays exact physical minutes.
- `10` or `8` (on `Sick Day`) — Credits `10.0h` or `8.0h` Paid (`0.0h` Worked).
- `08:00-20:00` (1-day `FT`) or Day 1 `dep 06:00` ... Last Day `arr 19:30` (multi-day `FT`) — Continuous `1.75x` from `dep - 2h` to `arr + 1h`.
- `RESET 06:00` — Changes the active 24h workday reset clock starting on that date forward.

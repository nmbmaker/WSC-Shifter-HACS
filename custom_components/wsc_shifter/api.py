"""Standalone SQLite, Cloud Sync & Overtime Pay Engine for LRHSoft Work Shift Calendar."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from .const import DEFAULT_DAY_RESET_SCHEDULE, MAX_RETAINED_BACKUPS

# Anchor: Payday 11/25 (Thanksgiving early payout for Fri 11/27) covered 2026-11-01 to 2026-11-14
PAY_PERIOD_ANCHOR = date(2026, 11, 1)

PTO_PAID_CODES = {"VDAT", "FLOH", "FLOATING HOLIDAY"}
COMPANY_BUS_CODES = {"CB", "COMPANY BUSINESS"}
FIELD_TRIP_CODES = {"FT", "FIELD TRIP"}
SICK_CODES = {"SCK", "SICK DAY"}
UNPAID_LEAVE_CODES = {"HOFF", "PCL"}
MARKER_ONLY_CODES = {"PAYDAY", "$$$"} | UNPAID_LEAVE_CODES
OVERTIME_ADDON_CODES = {"4OVER", "4-OVER"}
NO_LUNCH_TOKENS = {"NL", "NOLUNCH"}
DAY_TRADE_TOKENS = {"DT", "TRADE", "DAYTRADE", "SWAP"}
OT_NOTE_TOKENS = {"OT", "OVERTIME", "RDO"}

NON_DUTY_CODES = (
    PTO_PAID_CODES | FIELD_TRIP_CODES | SICK_CODES | MARKER_ONLY_CODES
)

_TIME_SPAN_RE = re.compile(r"(\d{1,2}:\d{2})\s*[-–to]+\s*(\d{1,2}:\d{2})", re.IGNORECASE)
_DEP_TIME_RE = re.compile(r"(?:dep\w*\s*)?(\d{1,2}:\d{2})", re.IGNORECASE)
_ARR_TIME_RE = re.compile(r"(?:arr\w*\s*)?(\d{1,2}:\d{2})", re.IGNORECASE)
_SICK_HRS_RE = re.compile(r"\b(10|8|0)(?:\.0)?\s*(?:h|hr|hrs|hours)?\b", re.IGNORECASE)
_NOTE_RESET_RE = re.compile(r"\bRESET\s*[=:]?\s*(\d{1,2}:\d{2}|\d{4})\b", re.IGNORECASE)
_JC_NOTE_RE = re.compile(r"\bJC\s*[=:@]?\s*(\d{1,2}:\d{2}|\d{4})\b", re.IGNORECASE)
_BACKUP_DATE_RE = re.compile(r"_(\d{8})_")


def _format_hhmm_total(hours_val: float) -> str:
    """Format fractional hours into exact HHH:MM (rounded to nearest minute)."""
    total_minutes = int(round(hours_val * 60.0))
    sign = "-" if total_minutes < 0 else ""
    total_minutes = abs(total_minutes)
    h, m = divmod(total_minutes, 60)
    return f"{sign}{h}:{m:02d}"


def extract_backup_date(filename: str) -> date | None:
    """Extract YYYY-MM-DD from WSC_backup_<Name>_YYYYMMDD_HHMMSS.db if present."""
    m = _BACKUP_DATE_RE.search(filename)
    if not m:
        return None
    raw = m.group(1)
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None


def _sunday_of_week(d: date) -> date:
    """Return the Sunday starting the Sun-Sat week containing d."""
    days_since_sunday = (d.weekday() + 1) % 7
    return d - timedelta(days=days_since_sunday)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return nth weekday of month (0=Mon .. 6=Sun)."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return last weekday of month."""
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def united_contract_holidays(year: int) -> set[date]:
    """Standard United Tech Ops / IBT contract holidays (1.5x worked)."""
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    return {
        date(year, 1, 1),                      # New Year's Day
        _nth_weekday(year, 1, 0, 3),           # MLK Jr. Day (3rd Mon Jan)
        _last_weekday(year, 5, 0),             # Memorial Day (Last Mon May)
        date(year, 7, 4),                      # Independence Day
        _nth_weekday(year, 9, 0, 1),           # Labor Day (1st Mon Sep)
        thanksgiving,                          # Thanksgiving Day
        thanksgiving + timedelta(days=1),      # Day after Thanksgiving
        date(year, 12, 25),                    # Christmas Day
    }


def get_pay_period_bounds(target: date) -> tuple[date, date, date]:
    """Return (period_start_sun, period_end_sat, regular_friday_payday) for any date."""
    delta_days = (target - PAY_PERIOD_ANCHOR).days
    period_idx = delta_days // 14
    start = PAY_PERIOD_ANCHOR + timedelta(days=period_idx * 14)
    end = start + timedelta(days=13)
    payday = end + timedelta(days=13)
    return start, end, payday


def _parse_hhmm(val: Any) -> time | None:
    """Parse 'HH:MM', 'H:MM', or 4-digit 24h 'HHMM' into a time object."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    try:
        if len(s) == 4 and s.isdigit():
            return time(int(s[:2]), int(s[2:]))
        if ":" in s:
            h, m = s.split(":", 1)
            return time(int(h), int(m))
    except ValueError:
        return None
    return None


def parse_day_reset_schedule(raw: str | None) -> list[tuple[date, time]]:
    """Parse 'YYYY-MM-DD=HH:MM, ...' into sorted effective-date rules."""
    rules: list[tuple[date, time]] = []
    if raw:
        for chunk in re.split(r"[,;\n]+", raw):
            part = chunk.strip()
            if not part:
                continue
            if "=" in part:
                d_str, t_str = part.split("=", 1)
                try:
                    eff_date = date.fromisoformat(d_str.strip())
                    rst_time = _parse_hhmm(t_str.strip())
                    if rst_time is not None:
                        rules.append((eff_date, rst_time))
                except ValueError:
                    continue
            else:
                rst_time = _parse_hhmm(part)
                if rst_time is not None:
                    rules.append((date(1970, 1, 1), rst_time))

    if not rules:
        rules.append((date(1970, 1, 1), time(21, 0)))

    rules.sort(key=lambda x: x[0])
    return rules


def resolve_reset_time(target_day: date, rules: list[tuple[date, time]]) -> time:
    """Return the active day-reset time on target_day."""
    active = rules[0][1]
    for eff_date, rst_time in rules:
        if target_day >= eff_date:
            active = rst_time
        else:
            break
    return active


def compute_workday_bucket(start_dt: datetime, reset_t: time) -> datetime:
    """Return the exact 24h workday-reset boundary timestamp that owns start_dt."""
    candidate = datetime.combine(start_dt.date(), reset_t, tzinfo=start_dt.tzinfo)
    if start_dt < candidate:
        candidate -= timedelta(days=1)
    return candidate


def _parse_duration_hours(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if ":" in s:
        try:
            h, m = s.split(":", 1)
            return int(h) + int(m) / 60.0
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _note_has_token(notes: str | None, tokens: set[str]) -> bool:
    if not notes:
        return False
    words = {w.upper() for w in re.split(r"[^A-Za-z0-9]+", notes) if w}
    return bool(words & tokens)


def _has_no_lunch_note(notes: str | None) -> bool:
    if not notes:
        return False
    if re.search(r"\bno\s*[-_]?\s*lunch\b", notes, re.IGNORECASE):
        return True
    return _note_has_token(notes, NO_LUNCH_TOKENS)


def _parse_jc_time(notes: str | None) -> time | None:
    """Extract punch-out clock time from 'JC xxxx' or 'JC xx:xx' in notes."""
    if not notes:
        return None
    m = _JC_NOTE_RE.search(notes)
    if not m:
        return None
    return _parse_hhmm(m.group(1))


def _parse_sick_hours(notes: str | None, fallback_dur: float) -> float:
    """Extract 10h or 8h sick credit from day notes (or default to 10h unless unpaid)."""
    if _note_has_token(notes, {"UNPAID", "NOPAY"}):
        return 0.0
    if notes:
        m = _SICK_HRS_RE.search(notes)
        if m:
            return float(m.group(1))
    if fallback_dur > 0:
        return fallback_dur
    return 10.0


def _classify_area(name: str, abbr: str) -> str:
    code = abbr.strip().upper()
    title = name.strip().upper()
    if code in {"1H", "2H", "3H"} or title.endswith("H") or "HANGAR" in title:
        return "Hangar"
    if code in {"1T", "2T", "3T"} or title.endswith("T") or "TERMINAL" in title:
        return "Terminal"
    if "CLASS" in title or "PRAC" in code or "TEAM" in title or "TRAIN" in title:
        return "Training"
    if code in COMPANY_BUS_CODES or title in COMPANY_BUS_CODES:
        return "Company Business"
    return "ORD"


@dataclass
class ShiftType:
    shift_id: int
    name: str
    abbr: str
    start_time: time | None
    end_time: time | None
    duration_hours: float
    manual_calc: bool
    color_hex: str
    is_work: bool
    is_pto_paid: bool
    is_field_trip: bool
    is_sick: bool
    is_overtime_addon: bool
    area: str


@dataclass
class ScheduledItem:
    day: date
    shift: ShiftType
    is_work: bool
    all_day: bool
    start_dt: datetime | None
    end_dt: datetime | None
    effective_end_dt: datetime | None
    duration_hours: float
    base_scheduled_hours: float = 0.0
    worked_hours: float = 0.0
    paid_hours: float = 0.0
    overtime_hours: float = 0.0
    straight_1x_hours: float = 0.0
    holiday_1_5x_hours: float = 0.0
    ot_1_5x_hours: float = 0.0
    ft_1_75x_hours: float = 0.0
    dt_2x_hours: float = 0.0
    pto_paid_hours: float = 0.0
    jc_hours: float = 0.0
    class_guarantee_hours: float = 0.0
    pay_rule: str = "Unpaid"
    active_reset_time: str = "21:00"
    notes: str | None = None
    has_4_over: bool = False
    has_no_lunch: bool = False
    has_jc: bool = False
    is_day_trade: bool = False
    was_overlap_trimmed: bool = False


@dataclass
class HoursSummary:
    worked_hours: float = 0.0
    paid_hours: float = 0.0
    straight_1x_hours: float = 0.0
    holiday_1_5x_hours: float = 0.0
    ot_1_5x_hours: float = 0.0
    ft_1_75x_hours: float = 0.0
    dt_2x_hours: float = 0.0
    pto_paid_hours: float = 0.0
    jc_hours: float = 0.0
    class_guarantee_hours: float = 0.0
    shifts_count: int = 0

    def as_attributes(self) -> dict[str, Any]:
        return {
            "worked_hours": round(self.worked_hours, 2),
            "worked_hhmm": _format_hhmm_total(self.worked_hours),
            "paid_hours": round(self.paid_hours, 2),
            "paid_hhmm": _format_hhmm_total(self.paid_hours),
            "bonus_premium_hours": round(self.paid_hours - self.worked_hours, 2),
            "straight_1x_hours": round(self.straight_1x_hours, 2),
            "holiday_1_5x_hours": round(self.holiday_1_5x_hours, 2),
            "overtime_1_5x_hours": round(self.ot_1_5x_hours, 2),
            "field_trip_1_75x_hours": round(self.ft_1_75x_hours, 2),
            "double_time_2x_hours": round(self.dt_2x_hours, 2),
            "job_continuation_hours": round(self.jc_hours, 2),
            "class_guarantee_hours": round(self.class_guarantee_hours, 2),
            "pto_paid_hours": round(self.pto_paid_hours, 2),
            "shifts_worked": self.shifts_count,
        }


@dataclass
class ScheduleSnapshot:
    calendar_name: str
    source_file: str
    file_mtime: datetime
    active_day_reset: str = "21:00"
    items: list[ScheduledItem] = field(default_factory=list)

    def summarize_range(self, start_day: date, end_day: date) -> HoursSummary:
        tot = HoursSummary()
        for i in self.items:
            if not (start_day <= i.day <= end_day):
                continue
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
        return tot


class WscShifterClient:
    """Syncs and parses LRHSoft Work Shift Calendar SQLite backups with United OT rules."""

    def __init__(
        self,
        backup_dir: str | Path,
        cloud_url: str | None = None,
        tz_name: str = "America/Chicago",
        day_reset_schedule: str = DEFAULT_DAY_RESET_SCHEDULE,
    ) -> None:
        self.backup_dir = Path(backup_dir)
        self.cloud_url = (cloud_url or "").strip()
        self.tz = ZoneInfo(tz_name)
        self.base_reset_rules = parse_day_reset_schedule(day_reset_schedule)

    async def async_fetch_cloud_payload(
        self, session: aiohttp.ClientSession
    ) -> tuple[str, bytes] | None:
        if not self.cloud_url:
            return None
        async with session.get(
            self.cloud_url,
            timeout=aiohttp.ClientTimeout(total=30),
            allow_redirects=True,
        ) as resp:
            resp.raise_for_status()
            payload = await resp.json(content_type=None)

        if payload.get("error"):
            raise RuntimeError(f"Cloud bridge returned error: {payload['error']}")

        filename = payload.get("name") or "WSC_backup_cloud.db"
        b64_data = payload.get("content_b64")
        if not b64_data:
            raise RuntimeError("Cloud bridge returned empty content_b64")

        raw_bytes = base64.b64decode(b64_data)
        if not raw_bytes.startswith(b"SQLite format 3"):
            raise RuntimeError("Downloaded file is not a valid SQLite 3 database")
        return filename, raw_bytes

    def save_and_prune_backup(self, filename: str, raw_bytes: bytes) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name
        target = self.backup_dir / safe_name
        if not target.exists() or target.stat().st_size != len(raw_bytes):
            target.write_bytes(raw_bytes)

        backups = sorted(
            [
                p
                for p in self.backup_dir.iterdir()
                if p.is_file() and p.name.startswith("WSC_backup")
            ],
            key=lambda x: (x.name, x.stat().st_mtime),
            reverse=True,
        )
        for stale in backups[MAX_RETAINED_BACKUPS:]:
            stale.unlink(missing_ok=True)
        return target

    def find_latest_backup(self) -> Path:
        if self.backup_dir.is_file():
            return self.backup_dir
        if not self.backup_dir.exists():
            raise FileNotFoundError(f"Backup directory missing: {self.backup_dir}")

        candidates = [
            p
            for p in self.backup_dir.iterdir()
            if p.is_file()
            and (p.name.startswith("WSC_backup") or p.suffix in {".db", ".sqlite"})
        ]
        if not candidates:
            raise FileNotFoundError(f"No WSC_backup files found in {self.backup_dir}")

        candidates.sort(key=lambda x: (x.name, x.stat().st_mtime), reverse=True)
        return candidates[0]

    def _build_merged_reset_rules(
        self, items: list[ScheduledItem]
    ) -> list[tuple[date, time]]:
        """Merge configured YYYY-MM-DD=HH:MM rules with inline 'RESET HH:MM' day notes."""
        rule_map: dict[date, time] = dict(self.base_reset_rules)
        for item in items:
            if item.notes:
                m = _NOTE_RESET_RE.search(item.notes)
                if m:
                    t_parsed = _parse_hhmm(m.group(1))
                    if t_parsed is not None:
                        rule_map[item.day] = t_parsed
        return sorted(rule_map.items(), key=lambda x: x[0])

    def _apply_training_week_40h_guarantee(self, items: list[ScheduledItem]) -> None:
        """Pre-adjust Class/Training shifts evenly so any Sun-Sat training week hits 40h base.

        Runs BEFORE overlap resolution, JC punches, and OT state machine so each Class
        day's base_scheduled_hours, duration_hours, and effective_end_dt reflect the
        backend time adjustment—meaning OT and JC only begin AFTER the adjusted backend time!
        """
        weeks: dict[date, list[ScheduledItem]] = {}
        for item in items:
            sun = _sunday_of_week(item.day)
            weeks.setdefault(sun, []).append(item)

        for _, wk_items in weeks.items():
            class_items = [
                i
                for i in wk_items
                if i.is_work
                and i.shift.area == "Training"
                and not _note_has_token(i.notes, DAY_TRADE_TOKENS)
                and not _note_has_token(i.notes, OT_NOTE_TOKENS)
            ]
            if not class_items:
                continue

            sched_base_hours = 0.0
            unpaid_absence_hours = 0.0

            # Track seen workdays so a second shift on the same day doesn't inflate base schedule
            seen_work_days: set[date] = set()

            for i in wk_items:
                if _note_has_token(i.notes, DAY_TRADE_TOKENS) or _note_has_token(
                    i.notes, OT_NOTE_TOKENS
                ):
                    continue

                upper_codes = {i.shift.abbr.upper(), i.shift.name.upper()}

                if i.shift.is_pto_paid:
                    sched_base_hours += i.duration_hours or 10.0
                elif i.shift.is_sick:
                    s_hrs = _parse_sick_hours(i.notes, i.duration_hours)
                    if s_hrs > 0:
                        sched_base_hours += s_hrs
                    else:
                        unpaid_absence_hours += 8.0
                elif bool(upper_codes & UNPAID_LEAVE_CODES):
                    unpaid_absence_hours += _parse_sick_hours(i.notes, 8.0) or 8.0
                elif i.is_work and not i.shift.is_field_trip and i.day not in seen_work_days:
                    seen_work_days.add(i.day)
                    sched_base_hours += i.base_scheduled_hours or i.shift.duration_hours or 8.0

            weekly_target = max(0.0, 40.0 - unpaid_absence_hours)
            shortfall = weekly_target - sched_base_hours
            if shortfall <= 1e-6:
                continue

            per_class_adj = shortfall / len(class_items)
            adj_delta = timedelta(hours=per_class_adj)

            for c_item in class_items:
                c_item.class_guarantee_hours += per_class_adj
                c_item.base_scheduled_hours += per_class_adj
                c_item.duration_hours += per_class_adj
                if not c_item.all_day:
                    if c_item.end_dt is not None:
                        c_item.end_dt = c_item.end_dt + adj_delta
                    if c_item.effective_end_dt is not None:
                        c_item.effective_end_dt = c_item.effective_end_dt + adj_delta

    def _resolve_shift_overlaps(self, items: list[ScheduledItem]) -> None:
        """Trim overlapping back-to-back doubles (e.g., 3H->1H or 1H->2H).

        - Overtime Double: Meals are paid -> credits full remaining wall-clock span.
        - Day-Trade Double ('DT' in notes): No paid meal and no change in end time ->
          subtracts overlap_hrs from the traded shift's paid duration.
        """
        timed_work = [
            i
            for i in items
            if i.is_work and not i.all_day and i.start_dt and i.effective_end_dt
        ]
        timed_work.sort(key=lambda x: x.start_dt)  # type: ignore[arg-type]

        prev: ScheduledItem | None = None
        for cur in timed_work:
            if prev is not None and prev.effective_end_dt and cur.start_dt:
                if cur.start_dt < prev.effective_end_dt:
                    overlap_hrs = (
                        prev.effective_end_dt - cur.start_dt
                    ).total_seconds() / 3600.0
                    cur.start_dt = prev.effective_end_dt
                    cur.was_overlap_trimmed = True

                    is_dt_double = _note_has_token(
                        cur.notes, DAY_TRADE_TOKENS
                    ) or _note_has_token(prev.notes, DAY_TRADE_TOKENS)

                    if cur.effective_end_dt and cur.effective_end_dt <= cur.start_dt:
                        cur.duration_hours = 0.0
                        cur.base_scheduled_hours = 0.0
                    elif is_dt_double:
                        cur.duration_hours = max(0.0, cur.duration_hours - overlap_hrs)
                        cur.base_scheduled_hours = max(
                            0.0, cur.base_scheduled_hours - overlap_hrs
                        )
                    else:
                        rem_hrs = (
                            cur.effective_end_dt - cur.start_dt
                        ).total_seconds() / 3600.0
                        cur.duration_hours = max(0.0, rem_hrs)
                        base_wall_end = cur.end_dt or cur.effective_end_dt
                        cur.base_scheduled_hours = max(
                            0.0, (base_wall_end - cur.start_dt).total_seconds() / 3600.0
                        )

            if cur.duration_hours > 0:
                prev = cur

    def _apply_job_continuations(self, items: list[ScheduledItem]) -> None:
        """Apply 'JC xxxx' punch-out rules relative to scheduled shift/class-adj/4-over/double end.

        - Clocked out <= 60 min after scheduled end: credits 1.0 physical hour.
        - Clocked out > 60 min after scheduled end: credits exact physical minutes (min / 60).
        """
        timed_work = [
            i
            for i in items
            if i.is_work
            and not i.all_day
            and i.duration_hours > 0
            and i.start_dt
            and i.effective_end_dt
        ]
        timed_work.sort(key=lambda x: x.start_dt)  # type: ignore[arg-type]

        for idx, item in enumerate(timed_work):
            jc_time = _parse_jc_time(item.notes)
            if jc_time is None or item.effective_end_dt is None:
                continue

            target = item
            if idx + 1 < len(timed_work):
                nxt = timed_work[idx + 1]
                if (
                    nxt.was_overlap_trimmed
                    and nxt.start_dt == item.effective_end_dt
                    and _parse_jc_time(nxt.notes) is None
                ):
                    target = nxt

            sched_end = target.effective_end_dt
            if sched_end is None:
                continue

            punch_dt = datetime.combine(sched_end.date(), jc_time, tzinfo=self.tz)
            if punch_dt <= sched_end:
                if (sched_end - punch_dt) > timedelta(hours=12):
                    punch_dt += timedelta(days=1)
                else:
                    continue

            elapsed_minutes = (punch_dt - sched_end).total_seconds() / 60.0
            if elapsed_minutes <= 0 or elapsed_minutes > 16 * 60:
                continue

            if elapsed_minutes <= 60.0:
                jc_phys_hrs = 1.0
            else:
                jc_phys_hrs = elapsed_minutes / 60.0

            target.has_jc = True
            target.jc_hours += jc_phys_hrs
            target.duration_hours += jc_phys_hrs
            target.effective_end_dt = punch_dt

    def _apply_field_trip_math(self, items: list[ScheduledItem]) -> None:
        """Compute 1.75x portal-to-portal (-2h dep to +1h arr) across consecutive FT days."""
        ft_items = [i for i in items if i.shift.is_field_trip]
        if not ft_items:
            return

        groups: list[list[ScheduledItem]] = []
        for item in ft_items:
            if groups and (item.day - groups[-1][-1].day).days == 1:
                groups[-1].append(item)
            else:
                groups.append([item])

        for grp in groups:
            first, last = grp[0], grp[-1]
            dep_t: time | None = None
            arr_t: time | None = None

            if len(grp) == 1:
                m = _TIME_SPAN_RE.search(first.notes or "")
                if m:
                    dep_t = _parse_hhmm(m.group(1))
                    arr_t = _parse_hhmm(m.group(2))
            else:
                m_dep = _DEP_TIME_RE.search(first.notes or "")
                m_arr = _ARR_TIME_RE.search(last.notes or "")
                if m_dep:
                    dep_t = _parse_hhmm(m_dep.group(1))
                if m_arr:
                    arr_t = _parse_hhmm(m_arr.group(1))

            if dep_t and arr_t:
                pay_start = datetime.combine(first.day, dep_t, tzinfo=self.tz) - timedelta(hours=2)
                pay_end = datetime.combine(last.day, arr_t, tzinfo=self.tz) + timedelta(hours=1)
                if pay_end <= pay_start:
                    pay_end += timedelta(days=1)

                for idx, g_item in enumerate(grp):
                    win_start = (
                        pay_start
                        if idx == 0
                        else datetime.combine(g_item.day, time(0, 0), tzinfo=self.tz)
                    )
                    win_end = (
                        pay_end
                        if idx == len(grp) - 1
                        else datetime.combine(
                            g_item.day + timedelta(days=1), time(0, 0), tzinfo=self.tz
                        )
                    )
                    hrs = max(0.0, (win_end - win_start).total_seconds() / 3600.0)
                    g_item.worked_hours = hrs
                    g_item.ft_1_75x_hours = hrs
                    g_item.paid_hours = hrs * 1.75
                    g_item.overtime_hours = hrs
                    g_item.pay_rule = "Field Trip (1.75x)"
            else:
                for g_item in grp:
                    hrs = g_item.duration_hours or 10.0
                    g_item.worked_hours = hrs
                    g_item.ft_1_75x_hours = hrs
                    g_item.paid_hours = hrs * 1.75
                    g_item.overtime_hours = hrs
                    g_item.pay_rule = "Field Trip Est. (1.75x)"

    def _apply_overtime_state_machine(
        self, items: list[ScheduledItem], reset_rules: list[tuple[date, time]]
    ) -> None:
        """Apply United Tech Ops 1x / 1.5x / 2x rules using date-effective 24h day resets."""
        holiday_cache: dict[int, set[date]] = {}
        rdo_ot_workdays_in_off_block = 0
        last_rdo_bucket: datetime | None = None

        current_bucket: datetime | None = None
        bucket_prior_worked: float = 0.0

        for item in items:
            rst_t = resolve_reset_time(item.day, reset_rules)
            item.active_reset_time = rst_t.strftime("%H:%M")

            if item.shift.is_field_trip:
                continue

            # 1. Paid PTO / Holidays Off (VDAT, FloH) -> 0h Worked, 1.0x Paid
            if item.shift.is_pto_paid:
                rdo_ot_workdays_in_off_block = 0
                last_rdo_bucket = None
                hrs = item.duration_hours or 10.0
                item.worked_hours = 0.0
                item.pto_paid_hours = hrs
                item.paid_hours = hrs
                item.pay_rule = f"PTO ({item.shift.abbr} 1.0x)"
                continue

            # 2. Sick Day -> Replaces scheduled shift; reads '10' or '8' from note
            if item.shift.is_sick:
                rdo_ot_workdays_in_off_block = 0
                last_rdo_bucket = None
                hrs = _parse_sick_hours(item.notes, item.duration_hours)
                item.worked_hours = 0.0
                item.duration_hours = hrs
                item.pto_paid_hours = hrs
                item.paid_hours = hrs
                item.pay_rule = f"Sick ({hrs:g}h @ 1.0x)" if hrs > 0 else "Sick (Unpaid)"
                continue

            if not item.is_work or item.duration_hours <= 0:
                continue

            # 3. Company Business -> Paid & Worked at 1.0x
            if (
                item.shift.abbr.upper() in COMPANY_BUS_CODES
                or item.shift.name.upper() in COMPANY_BUS_CODES
            ):
                rdo_ot_workdays_in_off_block = 0
                last_rdo_bucket = None
                hrs = item.duration_hours or 10.0
                item.worked_hours = hrs
                item.straight_1x_hours = hrs
                item.paid_hours = hrs
                item.pay_rule = "Company Business (1.0x)"
                continue

            # 4. Physical Shift: Compute exact 24h workday bucket from active reset time
            ref_dt = item.start_dt or datetime.combine(item.day, rst_t, tzinfo=self.tz)
            bucket = compute_workday_bucket(ref_dt, rst_t)
            if bucket != current_bucket:
                current_bucket = bucket
                bucket_prior_worked = 0.0

            is_ot_note = _note_has_token(item.notes, OT_NOTE_TOKENS)
            is_dt_force = _note_has_token(item.notes, {"2X", "DT2X", "DOUBLETIME"})
            is_day_trade = _note_has_token(item.notes, DAY_TRADE_TOKENS)
            item.is_day_trade = is_day_trade

            yr = item.day.year
            if yr not in holiday_cache:
                holiday_cache[yr] = united_contract_holidays(yr)
            is_holiday = (item.day in holiday_cache[yr]) or _note_has_token(
                item.notes, {"HOL", "HOLIDAY"}
            )

            no_lunch_bonus = 0.5 if (item.has_no_lunch and not item.was_overlap_trimmed) else 0.0
            total_worked = item.duration_hours + no_lunch_bonus
            base_shift_hrs = item.base_scheduled_hours or item.shift.duration_hours or 10.0
            item.worked_hours = total_worked

            start_cum = bucket_prior_worked
            end_cum = bucket_prior_worked + total_worked
            bucket_prior_worked = end_cum

            is_same_bucket_continuation = start_cum > 0.0
            jc_suffix = f" + JC ({_format_hhmm_total(item.jc_hours)})" if item.has_jc else ""
            cls_suffix = (
                f" (+{_format_hhmm_total(item.class_guarantee_hours)} Class Adj)"
                if item.class_guarantee_hours > 0
                else ""
            )

            if is_day_trade or (
                is_same_bucket_continuation
                and item.was_overlap_trimmed
                and not is_ot_note
                and item.base_scheduled_hours < (item.shift.duration_hours or 10.0)
            ):
                item.is_day_trade = True
                trade_base_hrs = min(total_worked, base_shift_hrs)
                extra_beyond_trade = max(0.0, total_worked - trade_base_hrs)

                if is_holiday:
                    item.holiday_1_5x_hours = trade_base_hrs
                    base_paid = trade_base_hrs * 1.5
                    rule_prefix = (
                        "Holiday Day-Trade Double (1.5x)"
                        if is_same_bucket_continuation
                        else "Holiday Day-Trade (1.5x)"
                    )
                else:
                    item.straight_1x_hours = trade_base_hrs
                    base_paid = trade_base_hrs * 1.0
                    rule_prefix = (
                        "Day-Trade Double (1.0x)"
                        if is_same_bucket_continuation
                        else "Day-Trade (1.0x)"
                    )

                ot_win_start = start_cum + trade_base_hrs
                hrs_15 = (
                    max(0.0, min(end_cum, 12.0) - ot_win_start)
                    if (extra_beyond_trade > 0 and ot_win_start < 12.0)
                    else 0.0
                )
                hrs_20 = (
                    max(0.0, end_cum - max(ot_win_start, 12.0))
                    if extra_beyond_trade > 0
                    else 0.0
                )
                item.ot_1_5x_hours = hrs_15
                item.dt_2x_hours = hrs_20
                item.overtime_hours = hrs_15 + hrs_20
                item.paid_hours = base_paid + hrs_15 * 1.5 + hrs_20 * 2.0
                item.pay_rule = (
                    f"{rule_prefix}{jc_suffix}"
                    if item.has_jc
                    else (f"{rule_prefix} + OT" if extra_beyond_trade > 0 else rule_prefix)
                )

            elif is_ot_note and not is_same_bucket_continuation:
                if last_rdo_bucket != bucket:
                    rdo_ot_workdays_in_off_block += 1
                    last_rdo_bucket = bucket

                if rdo_ot_workdays_in_off_block >= 2 or is_dt_force:
                    item.dt_2x_hours = total_worked
                    item.overtime_hours = total_worked
                    item.paid_hours = total_worked * 2.0
                    item.pay_rule = f"RDO OT #2+ (2.0x){jc_suffix}"
                else:
                    hrs_15 = max(0.0, min(end_cum, 12.0) - start_cum)
                    hrs_20 = max(0.0, end_cum - max(start_cum, 12.0))
                    item.ot_1_5x_hours = hrs_15
                    item.dt_2x_hours = hrs_20
                    item.overtime_hours = total_worked
                    item.paid_hours = hrs_15 * 1.5 + hrs_20 * 2.0
                    item.pay_rule = f"RDO OT #1 (1.5x / 2.0x >12h){jc_suffix}"
            elif (
                is_same_bucket_continuation
                and last_rdo_bucket == bucket
                and rdo_ot_workdays_in_off_block >= 2
            ):
                item.dt_2x_hours = total_worked
                item.overtime_hours = total_worked
                item.paid_hours = total_worked * 2.0
                item.pay_rule = f"RDO Double Continuation (2.0x){jc_suffix}"
            else:
                if not is_same_bucket_continuation:
                    rdo_ot_workdays_in_off_block = 0
                    last_rdo_bucket = None

                reg_cap = base_shift_hrs if not is_same_bucket_continuation else 0.0
                reg_hrs = max(0.0, min(end_cum, reg_cap) - start_cum)
                ot_start = max(start_cum, reg_cap)
                hrs_15 = max(0.0, min(end_cum, 12.0) - ot_start) if ot_start < 12.0 else 0.0
                hrs_20 = max(0.0, end_cum - max(ot_start, 12.0))

                if is_holiday and reg_hrs > 0:
                    item.holiday_1_5x_hours = reg_hrs
                    reg_paid = reg_hrs * 1.5
                    rule_prefix = f"Holiday (1.5x){cls_suffix}"
                elif reg_hrs > 0:
                    item.straight_1x_hours = reg_hrs
                    reg_paid = reg_hrs * 1.0
                    rule_prefix = f"Regular (1.0x){cls_suffix}"
                else:
                    reg_paid = 0.0
                    rule_prefix = "Double Continuation"

                item.ot_1_5x_hours = hrs_15
                item.dt_2x_hours = hrs_20
                item.overtime_hours = hrs_15 + hrs_20
                item.paid_hours = reg_paid + hrs_15 * 1.5 + hrs_20 * 2.0

                if is_same_bucket_continuation:
                    item.pay_rule = f"Double Shift OT (1.5x <=12h / 2.0x >12h){jc_suffix}"
                elif (hrs_15 + hrs_20) > 0:
                    tags: list[str] = []
                    if no_lunch_bonus > 0:
                        tags.append("No-Lunch")
                    if item.has_4_over or (hrs_15 + hrs_20 - no_lunch_bonus - item.jc_hours) > 0.01:
                        tags.append("OT")
                    if item.has_jc:
                        tags.append(f"JC {_format_hhmm_total(item.jc_hours)}")
                    suffix = " + " + " + ".join(tags) if tags else " + OT"
                    item.pay_rule = f"{rule_prefix}{suffix}"
                else:
                    item.pay_rule = rule_prefix

    def load_snapshot(self) -> ScheduleSnapshot:
        """Parse shift types, calendar days, class 40h guarantee, overlaps, JC, and OT math."""
        db_path = self.find_latest_backup()
        mtime = datetime.fromtimestamp(db_path.stat().st_mtime, tz=self.tz)

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            cur = conn.cursor()
            cal_row = cur.execute("SELECT nombre FROM nombreCalendario LIMIT 1").fetchone()
            cal_name = cal_row[0] if cal_row and cal_row[0] else "Work Shift Calendar"

            shifts: dict[int, ShiftType] = {}
            for r in cur.execute(
                """SELECT _id, texto, abreviatura, horaInicio1, horaFinal1,
                          tiempoTurno, calcularTiempoTurnoManual, color
                   FROM tablaTurnos"""
            ):
                sid = int(r[0])
                name = (r[1] or f"Shift {sid}").strip()
                abbr = (r[2] or name).strip()
                st = _parse_hhmm(r[3])
                et = _parse_hhmm(r[4])
                dur = _parse_duration_hours(r[5])
                manual = bool(r[6])
                color_hex = (
                    f"#{int(r[7]) & 0xFFFFFF:06X}" if isinstance(r[7], int) else "#607D8B"
                )

                upper_keys = {name.upper(), abbr.upper()}
                is_ot_addon = bool(upper_keys & OVERTIME_ADDON_CODES)
                is_pto_paid = bool(upper_keys & PTO_PAID_CODES)
                is_ft = bool(upper_keys & FIELD_TRIP_CODES)
                is_sick = bool(upper_keys & SICK_CODES)
                is_non_duty = bool(upper_keys & NON_DUTY_CODES)

                has_span = st is not None and et is not None and st != et
                is_cb = bool(upper_keys & COMPANY_BUS_CODES)
                is_work = (not is_non_duty) and (not is_ot_addon) and (has_span or is_cb)

                if dur == 0.0 and has_span and st and et:
                    dt0 = datetime.combine(date(2026, 1, 1), st)
                    dt1 = datetime.combine(
                        date(2026, 1, 2) if et <= st else date(2026, 1, 1), et
                    )
                    dur = (dt1 - dt0).total_seconds() / 3600.0

                shifts[sid] = ShiftType(
                    shift_id=sid,
                    name=name,
                    abbr=abbr,
                    start_time=st,
                    end_time=et,
                    duration_hours=dur,
                    manual_calc=manual,
                    color_hex=color_hex,
                    is_work=is_work,
                    is_pto_paid=is_pto_paid,
                    is_field_trip=is_ft,
                    is_sick=is_sick,
                    is_overtime_addon=is_ot_addon,
                    area=_classify_area(name, abbr) if is_work else "None",
                )

            items: list[ScheduledItem] = []
            for r in cur.execute(
                """SELECT fecha, turno1, turno2, notas, horasExtraT1, horasExtraT2, salidaAnticipadaT1
                   FROM dias ORDER BY fecha"""
            ):
                raw_date = int(r[0])
                yr = raw_date // 10000
                m0 = (raw_date % 10000) // 100
                dy = raw_date % 100
                try:
                    d_obj = date(yr, m0 + 1, dy)
                except ValueError:
                    continue

                t_ids = [tid for tid in (r[1], r[2]) if tid is not None and tid in shifts]
                if not t_ids:
                    continue

                notes = r[3].strip() if isinstance(r[3], str) and r[3].strip() else None
                no_lunch_flag = _has_no_lunch_note(notes)
                extra_ot = _parse_duration_hours(r[4]) + _parse_duration_hours(r[5])
                early_out_min = _parse_duration_hours(r[6])
                early_out_hrs = early_out_min / 60.0 if early_out_min > 12 else early_out_min

                day_shifts = [shifts[tid] for tid in t_ids]
                ot_addons = [s for s in day_shifts if s.is_overtime_addon]
                work_shifts = [s for s in day_shifts if s.is_work]
                addon_hours = sum(s.duration_hours for s in ot_addons)

                for idx, s in enumerate(day_shifts):
                    if s.is_overtime_addon and work_shifts:
                        continue

                    has_span = (
                        s.is_work
                        and s.start_time is not None
                        and s.end_time is not None
                        and s.start_time != s.end_time
                    )
                    if has_span and s.start_time and s.end_time:
                        st_dt = datetime.combine(d_obj, s.start_time, tzinfo=self.tz)
                        end_day = (
                            d_obj + timedelta(days=1) if s.end_time <= s.start_time else d_obj
                        )
                        en_dt = datetime.combine(end_day, s.end_time, tzinfo=self.tz)
                        has_4 = bool(ot_addons) and s == work_shifts[0]
                        holdover_hrs = (addon_hours if has_4 else 0.0) + (
                            extra_ot if idx == 0 else 0.0
                        )
                        eff_end = en_dt + timedelta(hours=holdover_hrs - early_out_hrs)
                        tot_dur = max(0.0, s.duration_hours + holdover_hrs - early_out_hrs)
                        base_sched = max(0.0, (s.duration_hours or 10.0) - early_out_hrs)
                        items.append(
                            ScheduledItem(
                                day=d_obj,
                                shift=s,
                                is_work=True,
                                all_day=False,
                                start_dt=st_dt,
                                end_dt=en_dt,
                                effective_end_dt=eff_end,
                                duration_hours=tot_dur,
                                base_scheduled_hours=base_sched,
                                notes=notes,
                                has_4_over=has_4,
                                has_no_lunch=(no_lunch_flag and idx == 0),
                            )
                        )
                    else:
                        st_dt = datetime.combine(d_obj, time(0, 0), tzinfo=self.tz)
                        en_dt = datetime.combine(
                            d_obj + timedelta(days=1), time(0, 0), tzinfo=self.tz
                        )
                        standalone_ot = s.is_overtime_addon and not work_shifts
                        items.append(
                            ScheduledItem(
                                day=d_obj,
                                shift=s,
                                is_work=s.is_work or standalone_ot,
                                all_day=True,
                                start_dt=st_dt,
                                end_dt=en_dt,
                                effective_end_dt=en_dt if s.is_work else None,
                                duration_hours=s.duration_hours + (extra_ot if idx == 0 else 0.0),
                                base_scheduled_hours=s.duration_hours,
                                notes=("OT " + (notes or "")).strip() if standalone_ot else notes,
                            )
                        )
        finally:
            conn.close()

        merged_rules = self._build_merged_reset_rules(items)
        self._apply_training_week_40h_guarantee(items)
        self._resolve_shift_overlaps(items)
        self._apply_job_continuations(items)
        self._apply_field_trip_math(items)
        self._apply_overtime_state_machine(items, merged_rules)
        today_reset = resolve_reset_time(datetime.now(self.tz).date(), merged_rules)

        return ScheduleSnapshot(
            calendar_name=cal_name,
            source_file=db_path.name,
            file_mtime=mtime,
            active_day_reset=today_reset.strftime("%H:%M"),
            items=items,
        )

"""Standalone SQLite & Google Drive Bridge client for LRHSoft Work Shift Calendar."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from .const import MAX_RETAINED_BACKUPS

NON_WORK_CODES = {
    "VDAT", "FLOH", "FLOATING HOLIDAY", "PAYDAY", "$$$",
    "HOFF", "PCL", "SCK", "SICK DAY", "FT", "FIELD TRIP",
}
OVERTIME_ADDON_CODES = {"4OVER", "4-OVER"}


def _parse_hhmm(val: Any) -> time | None:
    if not val or not isinstance(val, str) or ":" not in val:
        return None
    try:
        h, m = val.strip().split(":", 1)
        return time(int(h), int(m))
    except ValueError:
        return None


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


def _classify_area(name: str, abbr: str) -> str:
    code = abbr.strip().upper()
    title = name.strip().upper()
    if code in {"1H", "2H", "3H"} or title.endswith("H"):
        return "Hangar"
    if code in {"1T", "2T", "3T"} or title.endswith("T"):
        return "Terminal"
    if "CLASS" in title or "PRAC" in code or "TEAM" in title:
        return "Training"
    if code == "CB" or "COMPANY BUSINESS" in title:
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
    overtime_hours: float
    notes: str | None = None
    has_4_over: bool = False


@dataclass
class ScheduleSnapshot:
    calendar_name: str
    source_file: str
    file_mtime: datetime
    items: list[ScheduledItem] = field(default_factory=list)


class WscShifterClient:
    """Syncs and parses LRHSoft Work Shift Calendar SQLite backups."""

    def __init__(
        self,
        backup_dir: str | Path,
        cloud_url: str | None = None,
        tz_name: str = "America/Chicago",
    ) -> None:
        self.backup_dir = Path(backup_dir)
        self.cloud_url = (cloud_url or "").strip()
        self.tz = ZoneInfo(tz_name)

    async def async_fetch_cloud_payload(
        self, session: aiohttp.ClientSession
    ) -> tuple[str, bytes] | None:
        """Download newest backup bytes from Google Apps Script Web App."""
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
        """Blocking disk write + old backup cleanup (run in executor)."""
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
        """Locate the newest WSC_backup_* SQLite file on disk."""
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

    def load_snapshot(self) -> ScheduleSnapshot:
        """Parse shift types and calendar days from SQLite."""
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
                is_non_work = bool(upper_keys & NON_WORK_CODES)

                has_span = st is not None and et is not None and st != et
                is_cb = "COMPANY BUSINESS" in name.upper() or abbr.upper() == "CB"
                is_work = (not is_non_work) and (not is_ot_addon) and (has_span or is_cb)

                if dur == 0.0 and has_span and st and et:
                    dt0 = datetime.combine(date(2026, 1, 1), st)
                    dt1 = datetime.combine(
                        date(2026, 1, 2) if et <= st else date(2026, 1, 1), et
                    )
                    dur = round((dt1 - dt0).total_seconds() / 3600.0, 2)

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
                    is_overtime_addon=is_ot_addon,
                    area=_classify_area(name, abbr) if is_work else "None",
                )

            items: list[ScheduledItem] = []
            for r in cur.execute(
                """SELECT fecha, turno1, turno2, notas, horasExtraT1, horasExtraT2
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

                notes = r[3] if r[3] else None
                extra_ot = _parse_duration_hours(r[4]) + _parse_duration_hours(r[5])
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
                        eff_end = en_dt + timedelta(hours=addon_hours) if has_4 else en_dt
                        ot_total = (extra_ot if idx == 0 else 0.0) + (
                            addon_hours if has_4 else 0.0
                        )
                        items.append(
                            ScheduledItem(
                                day=d_obj,
                                shift=s,
                                is_work=True,
                                all_day=False,
                                start_dt=st_dt,
                                end_dt=en_dt,
                                effective_end_dt=eff_end,
                                duration_hours=s.duration_hours + (addon_hours if has_4 else 0.0),
                                overtime_hours=ot_total,
                                notes=notes,
                                has_4_over=has_4,
                            )
                        )
                    else:
                        st_dt = datetime.combine(d_obj, time(0, 0), tzinfo=self.tz)
                        en_dt = datetime.combine(
                            d_obj + timedelta(days=1), time(0, 0), tzinfo=self.tz
                        )
                        items.append(
                            ScheduledItem(
                                day=d_obj,
                                shift=s,
                                is_work=s.is_work,
                                all_day=True,
                                start_dt=st_dt,
                                end_dt=en_dt,
                                effective_end_dt=en_dt if s.is_work else None,
                                duration_hours=s.duration_hours,
                                overtime_hours=s.duration_hours if s.is_overtime_addon else 0.0,
                                notes=notes,
                            )
                        )
        finally:
            conn.close()

        return ScheduleSnapshot(
            calendar_name=cal_name,
            source_file=db_path.name,
            file_mtime=mtime,
            items=items,
        )

"""DataUpdateCoordinator for Work Shift Calendar."""
from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ScheduleSnapshot, WscShifterClient
from .const import (
    CONF_BACKUP_DIR,
    CONF_CLOUD_URL,
    CONF_COMMUTE_AFTER_MIN,
    CONF_COMMUTE_BEFORE_MIN,
    CONF_DAY_RESET_SCHEDULE,
    DEFAULT_BACKUP_SUBDIR,
    DEFAULT_COMMUTE_AFTER_MIN,
    DEFAULT_COMMUTE_BEFORE_MIN,
    DEFAULT_DAY_RESET_SCHEDULE,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class WscShifterCoordinator(DataUpdateCoordinator[ScheduleSnapshot]):
    """Coordinator managing cloud backup sync and SQLite parsing."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        cfg = {**entry.data, **entry.options}
        default_dir = hass.config.path(DEFAULT_BACKUP_SUBDIR)
        self.backup_dir: str = cfg.get(CONF_BACKUP_DIR) or default_dir
        self.cloud_url: str = cfg.get(CONF_CLOUD_URL, "")
        self.day_reset_schedule: str = cfg.get(
            CONF_DAY_RESET_SCHEDULE, DEFAULT_DAY_RESET_SCHEDULE
        )
        self.commute_before = timedelta(
            minutes=int(cfg.get(CONF_COMMUTE_BEFORE_MIN, DEFAULT_COMMUTE_BEFORE_MIN))
        )
        self.commute_after = timedelta(
            minutes=int(cfg.get(CONF_COMMUTE_AFTER_MIN, DEFAULT_COMMUTE_AFTER_MIN))
        )
        self.client = WscShifterClient(
            backup_dir=self.backup_dir,
            cloud_url=self.cloud_url,
            tz_name=hass.config.time_zone or "America/Chicago",
            day_reset_schedule=self.day_reset_schedule,
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=DEFAULT_SCAN_INTERVAL_MIN),
        )

    async def _async_update_data(self) -> ScheduleSnapshot:
        try:
            if self.cloud_url:
                session = async_get_clientsession(self.hass)
                try:
                    res = await self.client.async_fetch_cloud_payload(session)
                    if res:
                        fname, raw_bytes = res
                        await self.hass.async_add_executor_job(
                            self.client.save_and_prune_backup, fname, raw_bytes
                        )
                except Exception as cloud_err:
                    _LOGGER.warning(
                        "Cloud sync skipped, using cached local backup: %s", cloud_err
                    )

            return await self.hass.async_add_executor_job(self.client.load_snapshot)
        except Exception as err:
            raise UpdateFailed(f"Failed to load Work Shift Calendar schedule: {err}") from err

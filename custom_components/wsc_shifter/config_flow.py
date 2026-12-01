"""Cloud-first Config Flow for Work Shift Calendar (Shifter)."""
from __future__ import annotations

from typing import Any
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import WscShifterClient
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
    DOMAIN,
)


class WscShifterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle UI configuration for Work Shift Calendar."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        default_dir = self.hass.config.path(DEFAULT_BACKUP_SUBDIR)

        if user_input is not None:
            backup_dir = user_input.get(CONF_BACKUP_DIR) or default_dir
            cloud_url = user_input.get(CONF_CLOUD_URL, "").strip()
            reset_sched = user_input.get(
                CONF_DAY_RESET_SCHEDULE, DEFAULT_DAY_RESET_SCHEDULE
            )
            client = WscShifterClient(
                backup_dir=backup_dir,
                cloud_url=cloud_url,
                tz_name=self.hass.config.time_zone or "America/Chicago",
                day_reset_schedule=reset_sched,
            )
            try:
                if cloud_url:
                    session = async_get_clientsession(self.hass)
                    res = await client.async_fetch_cloud_payload(session)
                    if res:
                        await self.hass.async_add_executor_job(
                            client.save_and_prune_backup, res[0], res[1]
                        )
                snap = await self.hass.async_add_executor_job(client.load_snapshot)
            except Exception:
                errors["base"] = "cannot_connect_or_parse"
            else:
                await self.async_set_unique_id(
                    f"wsc_{snap.calendar_name.lower().replace(' ', '_')}"
                )
                self._abort_if_unique_id_configured()
                user_input[CONF_BACKUP_DIR] = backup_dir
                return self.async_create_entry(title=snap.calendar_name, data=user_input)

        schema = vol.Schema(
            {
                vol.Optional(CONF_CLOUD_URL, default=""): str,
                vol.Required(CONF_BACKUP_DIR, default=default_dir): str,
                vol.Required(CONF_COMMUTE_BEFORE_MIN, default=DEFAULT_COMMUTE_BEFORE_MIN): int,
                vol.Required(CONF_COMMUTE_AFTER_MIN, default=DEFAULT_COMMUTE_AFTER_MIN): int,
                vol.Required(
                    CONF_DAY_RESET_SCHEDULE, default=DEFAULT_DAY_RESET_SCHEDULE
                ): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return WscShifterOptionsFlow()


class WscShifterOptionsFlow(OptionsFlow):
    """Edit Cloud Bridge URL, backup folder, commute buffers, and day-reset schedule."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        cfg = {**self.config_entry.data, **self.config_entry.options}
        default_dir = self.hass.config.path(DEFAULT_BACKUP_SUBDIR)
        schema = vol.Schema(
            {
                vol.Optional(CONF_CLOUD_URL, default=cfg.get(CONF_CLOUD_URL, "")): str,
                vol.Required(
                    CONF_BACKUP_DIR, default=cfg.get(CONF_BACKUP_DIR, default_dir)
                ): str,
                vol.Required(
                    CONF_COMMUTE_BEFORE_MIN,
                    default=cfg.get(CONF_COMMUTE_BEFORE_MIN, DEFAULT_COMMUTE_BEFORE_MIN),
                ): int,
                vol.Required(
                    CONF_COMMUTE_AFTER_MIN,
                    default=cfg.get(CONF_COMMUTE_AFTER_MIN, DEFAULT_COMMUTE_AFTER_MIN),
                ): int,
                vol.Required(
                    CONF_DAY_RESET_SCHEDULE,
                    default=cfg.get(CONF_DAY_RESET_SCHEDULE, DEFAULT_DAY_RESET_SCHEDULE),
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

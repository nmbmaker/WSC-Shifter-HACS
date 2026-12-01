"""Constants for Work Shift Calendar (Shifter)."""
DOMAIN = "wsc_shifter"

CONF_CLOUD_URL = "cloud_url"
CONF_BACKUP_DIR = "backup_dir"
CONF_COMMUTE_BEFORE_MIN = "commute_before_minutes"
CONF_COMMUTE_AFTER_MIN = "commute_after_minutes"
CONF_DAY_RESET_SCHEDULE = "day_reset_schedule"

DEFAULT_BACKUP_SUBDIR = "wsc_backups"
DEFAULT_COMMUTE_BEFORE_MIN = 120
DEFAULT_COMMUTE_AFTER_MIN = 30
DEFAULT_DAY_RESET_SCHEDULE = "2024-01-01=21:00"
DEFAULT_SCAN_INTERVAL_MIN = 15
MAX_RETAINED_BACKUPS = 3

"""Constants for Claude Usage integration."""

DOMAIN = "hass_claude_usage"

# OAuth
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
# Same endpoints Claude Code uses. console.anthropic.com moved to
# platform.claude.com; its callback page now only redirects there.
OAUTH_AUTHORIZE_URL = "https://claude.com/cai/oauth/authorize"
OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
OAUTH_SCOPES = "user:profile"

# API
USAGE_API_URL = "https://api.anthropic.com/api/oauth/usage"
PROFILE_API_URL = "https://api.anthropic.com/api/oauth/profile"
API_BETA_HEADER = "oauth-2025-04-20"

# Admin API (organization API usage per API key)
ADMIN_API_BASE = "https://api.anthropic.com"
ADMIN_API_VERSION = "2026-10-21"
ADMIN_ANALYTICS_BETA = "analytics-usage-cost-2026-08-24"

# Defaults
DEFAULT_UPDATE_INTERVAL = 300  # seconds
DEFAULT_ADMIN_UPDATE_INTERVAL = 3600  # seconds; analytics data refreshes every few hours

# Poll interval choices, in minutes, offered by the options flow and the
# "Update interval" select entity.
OAUTH_INTERVAL_CHOICES = [1, 2, 5, 10, 15, 30, 60]
ADMIN_INTERVAL_CHOICES = [5, 15, 30, 60]

# Config keys
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_EXPIRES_AT = "expires_at"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_ACCOUNT_ID = "account_id"
CONF_ACCOUNT_NAME = "account_name"
CONF_ACCOUNT_EMAIL = "account_email"
CONF_SUBSCRIPTION_LEVEL = "subscription_level"
CONF_ORGANIZATION_ID = "organization_id"
CONF_ORGANIZATION_NAME = "organization_name"
CONF_ORGANIZATION_TYPE = "organization_type"

# Entry kinds. OAuth account entries predate this key and have no value.
CONF_ENTRY_TYPE = "entry_type"
ENTRY_TYPE_ADMIN = "admin_api"
CONF_ADMIN_API_KEY = "admin_api_key"

# Sensor definitions: (key, name, unit, icon, device_class)
# key corresponds to a path in the parsed usage data dict
SENSOR_DEFINITIONS = [
    ("session_usage_percent", "Session Usage", "%", "mdi:timer-sand", None),
    (
        "session_reset_time",
        "Session Reset Time",
        None,
        "mdi:timer-refresh",
        "timestamp",
    ),
    ("session_usage_pace", "Session Usage Pace", "%", "mdi:speedometer", None),
    ("week_usage_percent", "Week Usage", "%", "mdi:calendar-week", None),
    ("week_usage_pace", "Week Usage Pace", "%", "mdi:speedometer", None),
    ("week_reset_time", "Weekly Reset Time", None, "mdi:calendar-clock", "timestamp"),
    (
        "week_sonnet_usage_percent",
        "Weekly Sonnet Usage",
        "%",
        "mdi:calendar-week",
        None,
    ),
    (
        "week_sonnet_reset_time",
        "Weekly Sonnet Reset Time",
        None,
        "mdi:calendar-clock",
        "timestamp",
    ),
    ("extra_usage_enabled", "Extra Usage Enabled", None, "mdi:toggle-switch", None),
    ("extra_usage_percent", "Extra Usage", "%", "mdi:credit-card", None),
    (
        "extra_usage_credits",
        "Extra Usage Credits",
        "credits",
        "mdi:credit-card-outline",
        None,
    ),
    (
        "extra_usage_limit",
        "Extra Usage Limit",
        "credits",
        "mdi:credit-card-settings",
        None,
    ),
    ("credit_remaining", "Credit Remaining", "USD", "mdi:cash", None),
    ("credit_limit", "Credit Limit", "USD", "mdi:cash-multiple", None),
    ("credit_reset_time", "Credit Reset Time", None, "mdi:cash-clock", "timestamp"),
    ("api_error", "API Error", "errors", "mdi:alert-circle", None),
]

"""Diagnostics for Claude Usage.

Diagnostics end up in public bug reports, so secrets and anything that
identifies a person or an organization are redacted: tokens, the Admin API
key, the email, and the account and organization names and ids. The account
name and id fall back to the email when the profile has no display name.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import ClaudeUsageConfigEntry, is_admin_entry
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_EMAIL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_NAME,
    CONF_ADMIN_API_KEY,
    CONF_ORGANIZATION_ID,
    CONF_ORGANIZATION_NAME,
    CONF_REFRESH_TOKEN,
)

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_ADMIN_API_KEY,
    CONF_ACCOUNT_EMAIL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_NAME,
    CONF_ORGANIZATION_ID,
    CONF_ORGANIZATION_NAME,
}
# Admin report: the organization's id and name, API key and workspace
# names, and the ids of the users who created the keys.
TO_REDACT_ADMIN_DATA = {"id", "name", "workspace_name", "created_by_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ClaudeUsageConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    if is_admin_entry(entry) and data is not None:
        data = async_redact_data(asdict(data), TO_REDACT_ADMIN_DATA)
    return {
        "entry": {
            "version": entry.version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "last_update_success": coordinator.last_update_success,
        "update_interval": str(coordinator.update_interval),
        "data": data,
    }

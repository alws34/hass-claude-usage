"""Coordinator for an "Organization API usage (Admin API key)" entry."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .admin_api import (
    AdminApiAuthError,
    AdminApiClient,
    AdminApiError,
    AdminApiPermissionError,
    AdminApiRateLimited,
    AdminReport,
)
from .const import CONF_ADMIN_API_KEY, DOMAIN

_LOGGER = logging.getLogger(__name__)

# On a 429 the poll interval is stretched to at least the server's
# Retry-After, doubling on each consecutive 429, up to this cap.
MAX_BACKOFF = timedelta(hours=6)


class AdminUsageCoordinator(DataUpdateCoordinator[AdminReport]):
    """Poll per-API-key cost and token usage for an organization."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        from . import entry_interval

        self.configured_interval = timedelta(seconds=entry_interval(entry))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_admin",
            update_interval=self.configured_interval,
            config_entry=entry,
        )
        self.backoff_until: datetime | None = None
        self.last_success: datetime | None = None
        self._consecutive_429 = 0

    def client(self) -> AdminApiClient:
        """Build a client with the entry's current key (it changes on reauth)."""
        from . import user_agent

        return AdminApiClient(
            aiohttp_client.async_get_clientsession(self.hass),
            self.config_entry.data[CONF_ADMIN_API_KEY],
            user_agent(self.hass),
        )

    async def _async_update_data(self) -> AdminReport:
        """Fetch the report; keep the last data through rate limits."""
        try:
            report = await self.client().fetch_report(datetime.now(UTC))
        except (AdminApiAuthError, AdminApiPermissionError) as err:
            raise ConfigEntryAuthFailed(str(err)) from None
        except AdminApiRateLimited as err:
            self._consecutive_429 += 1
            stretch = max(
                timedelta(seconds=err.retry_after),
                self.configured_interval * (2 ** (self._consecutive_429 - 1)),
            )
            stretch = min(stretch, MAX_BACKOFF)
            self.update_interval = stretch
            self.backoff_until = datetime.now(UTC) + stretch
            _LOGGER.warning(
                "Admin API rate limited; next poll in %s (attempt %s)",
                stretch,
                self._consecutive_429,
            )
            if self.data is not None:
                # The numbers only change every few hours; stale beats unavailable.
                return self.data
            raise UpdateFailed(str(err)) from None
        except AdminApiError as err:
            raise UpdateFailed(str(err)) from None

        self._consecutive_429 = 0
        self.backoff_until = None
        self.update_interval = self.configured_interval
        self.last_success = datetime.fromtimestamp(time.time(), UTC)
        return report

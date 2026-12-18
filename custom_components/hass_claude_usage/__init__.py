"""Claude Usage integration for Home Assistant."""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import slugify

from .const import (
    ADMIN_INTERVAL_CHOICES,
    API_BETA_HEADER,
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_EMAIL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_NAME,
    CONF_ENTRY_TYPE,
    CONF_EXPIRES_AT,
    CONF_ORGANIZATION_ID,
    CONF_ORGANIZATION_NAME,
    CONF_ORGANIZATION_TYPE,
    CONF_REFRESH_TOKEN,
    CONF_SUBSCRIPTION_LEVEL,
    CONF_UPDATE_INTERVAL,
    DEFAULT_ADMIN_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE_ADMIN,
    OAUTH_CLIENT_ID,
    OAUTH_INTERVAL_CHOICES,
    OAUTH_TOKEN_URL,
    PROFILE_API_URL,
    USAGE_API_URL,
)
from .credit import parse_credit

if TYPE_CHECKING:
    from .admin_coordinator import AdminUsageCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SELECT, Platform.SENSOR]


def _token_retry_delay(value: str | None) -> float:
    """Parse Retry-After seconds or an HTTP date, with defensive bounds."""
    if not value:
        return 60
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            delay = retry_at.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return 60
    if not math.isfinite(delay):
        return 60
    return max(30, min(delay, 900))


type ClaudeUsageConfigEntry = ConfigEntry[ClaudeUsageCoordinator | AdminUsageCoordinator]


def is_admin_entry(entry: ConfigEntry) -> bool:
    """True for an "Organization API usage (Admin API key)" entry."""
    return entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_ADMIN


def default_interval(entry: ConfigEntry) -> int:
    """Default poll interval in seconds for this kind of entry."""
    return DEFAULT_ADMIN_UPDATE_INTERVAL if is_admin_entry(entry) else DEFAULT_UPDATE_INTERVAL


def entry_interval(entry: ConfigEntry) -> int:
    """Configured poll interval in seconds."""
    return int(entry.options.get(CONF_UPDATE_INTERVAL, default_interval(entry)))


def interval_choices(entry: ConfigEntry) -> list[int]:
    """Poll interval choices in minutes for this kind of entry."""
    return ADMIN_INTERVAL_CHOICES if is_admin_entry(entry) else OAUTH_INTERVAL_CHOICES


def user_agent(hass: HomeAssistant) -> str:
    """User-Agent for Admin API calls: hass-claude-usage/<version>."""
    from homeassistant.loader import async_get_loaded_integration

    try:
        version = async_get_loaded_integration(hass, DOMAIN).version
    except Exception:  # noqa: BLE001 - only used for a header
        version = None
    return f"hass-claude-usage/{version or 'dev'} (+https://github.com/alws34/hass-claude-usage)"


def profile_unique_id(profile: dict[str, Any]) -> str | None:
    """Key an entry by account and organization.

    One login can belong to several organizations (a personal Max plan and a
    Team seat on the same email), each with its own usage limits.
    """
    account = profile.get("account") or {}
    account_id = account.get("uuid") or account.get("id") or account.get("email")
    org_id = (profile.get("organization") or {}).get("uuid")
    if account_id and org_id:
        return f"{account_id}:{org_id}"
    return account_id


def profile_details(profile: dict[str, Any]) -> dict[str, Any]:
    """Pull the non-secret account and organization fields out of a profile."""
    account = profile.get("account") or {}
    organization = profile.get("organization") or {}
    email = account.get("email")
    org_type = organization.get("organization_type") or ""
    if "team" in org_type:
        level = "Team"
    elif account.get("has_claude_max"):
        level = "Max"
    elif account.get("has_claude_pro"):
        level = "Pro"
    else:
        level = None
    return {
        CONF_ACCOUNT_ID: account.get("uuid") or account.get("id") or email,
        CONF_ACCOUNT_NAME: account.get("display_name") or account.get("full_name") or email,
        CONF_ACCOUNT_EMAIL: email,
        CONF_SUBSCRIPTION_LEVEL: level,
        CONF_ORGANIZATION_ID: organization.get("uuid"),
        CONF_ORGANIZATION_NAME: organization.get("name"),
        CONF_ORGANIZATION_TYPE: organization.get("organization_type"),
    }


async def async_migrate_entry(hass: HomeAssistant, entry: ClaudeUsageConfigEntry) -> bool:
    """Migrate an old config entry to the current version.

    v1 entries were keyed by the static DOMAIN string (and, on installs created
    after multi-account support landed, by email). v2 keys each entry by a
    stable per-account identifier so the duplicate-account check works for
    installs that predate multi-account support, without requiring a reauth.
    v3 keys it by account and organization (#26) and records the organization.

    Migration approach contributed by @thematrixdev in #9.

    Only the config entry's unique_id changes. Entity unique_ids are built from
    the entry_id, so entity ids and history are untouched.
    """
    if entry.version > 2 or is_admin_entry(entry):
        return True

    _LOGGER.debug(
        "Migrating Claude Usage config entry %s from v%s to v3", entry.entry_id, entry.version
    )
    profile = await _fetch_profile_for_migration(hass, entry)
    unique_id = profile_unique_id(profile) if profile else None
    if unique_id:
        details = {k: v for k, v in profile_details(profile).items() if v is not None}
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, **details}, unique_id=unique_id, version=3
        )
        _LOGGER.info("Migrated Claude Usage config entry %s to v3", entry.entry_id)
        return True

    if entry.version == 1:
        # The v1 key is useless for duplicate detection; park the entry_id as a
        # placeholder that a later reauth replaces.
        _LOGGER.warning(
            "Migration could not identify the account; using entry_id as a placeholder. "
            "Re-authenticate the entry to assign its real account id."
        )
        hass.config_entries.async_update_entry(entry, unique_id=entry.entry_id, version=2)
    else:
        # A v2 entry already has its real account id: keep it and try again on
        # the next start instead of downgrading it to a placeholder.
        _LOGGER.warning(
            "Could not reach the profile API to migrate entry %s; will retry on next start",
            entry.entry_id,
        )
    return True


async def _fetch_profile_for_migration(
    hass: HomeAssistant, entry: ClaudeUsageConfigEntry
) -> dict[str, Any] | None:
    """Fetch the profile with the stored token, refreshing once on a 401."""
    session = aiohttp_client.async_get_clientsession(hass)
    access_token = entry.data.get(CONF_ACCESS_TOKEN)

    for attempt in ("current", "refreshed"):
        if not access_token:
            break
        try:
            async with session.get(
                PROFILE_API_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "anthropic-beta": API_BETA_HEADER,
                },
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as resp:
                if resp.status < 300:
                    profile = await resp.json()
                    return profile if isinstance(profile, dict) else None
                status = resp.status
        except (aiohttp.ClientError, TimeoutError, ValueError):
            _LOGGER.warning("Profile fetch failed during migration (attempt=%s)", attempt)
            break
        # An expired token returns 401 — refresh once and retry.
        if status == 401 and attempt == "current":
            access_token = await _refresh_token_for_migration(hass, session, entry)
            continue
        break
    return None


async def _refresh_token_for_migration(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    entry: ClaudeUsageConfigEntry,
) -> str | None:
    """Refresh the access token during migration; persist and return it, or None."""
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
    if not refresh_token:
        return None
    try:
        async with session.post(
            OAUTH_TOKEN_URL,
            json={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": OAUTH_CLIENT_ID,
            },
            timeout=aiohttp.ClientTimeout(total=15),
            allow_redirects=False,
        ) as resp:
            if resp.status >= 300:
                return None
            token_data = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError):
        _LOGGER.warning("Token refresh failed during migration")
        return None

    new_token = token_data.get("access_token") if isinstance(token_data, dict) else None
    if not new_token:
        return None
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_ACCESS_TOKEN: new_token,
            CONF_REFRESH_TOKEN: token_data.get("refresh_token") or refresh_token,
            CONF_EXPIRES_AT: time.time() + token_data.get("expires_in", 3600),
        },
    )
    return new_token


async def async_setup_entry(hass: HomeAssistant, entry: ClaudeUsageConfigEntry) -> bool:
    """Set up Claude Usage from a config entry."""
    if is_admin_entry(entry):
        from .admin_coordinator import AdminUsageCoordinator

        coordinator: ClaudeUsageCoordinator | AdminUsageCoordinator = AdminUsageCoordinator(
            hass, entry
        )
    else:
        coordinator = ClaudeUsageCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ClaudeUsageConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_shutdown()
    return unload_ok


@callback
def async_apply_interval(entry: ClaudeUsageConfigEntry, seconds: int) -> None:
    """Put a new poll interval into effect without reloading the entry.

    Called by the options flow and the Update Interval select. Refreshing now
    reschedules the next poll on the new interval; otherwise the old (possibly
    hour-long) timer would run out first.
    """
    if entry.state is not ConfigEntryState.LOADED:
        return
    coordinator = entry.runtime_data
    configured = timedelta(seconds=seconds)
    if coordinator.configured_interval == configured:
        return
    coordinator.configured_interval = configured
    backoff_until = getattr(coordinator, "backoff_until", None)
    if backoff_until and backoff_until > datetime.now(UTC):
        # Rate limited: the coordinator returns to the new interval after
        # its next successful poll.
        return
    coordinator.update_interval = configured
    entry.async_create_background_task(
        coordinator.hass, coordinator.async_request_refresh(), "claude_usage_interval_refresh"
    )


class ClaudeUsageCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator to fetch Claude usage data."""

    config_entry: ClaudeUsageConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ClaudeUsageConfigEntry) -> None:
        """Initialize the coordinator."""
        self.configured_interval = timedelta(seconds=entry_interval(entry))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=self.configured_interval,
            config_entry=entry,
            always_update=False,
        )
        self._token_retry_at = 0.0

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch usage data from the API.

        A 401 from the usage endpoint can mean the access token was revoked
        before its expiry, so refresh it once and retry before asking the
        user to sign in again.
        """
        await self._ensure_valid_token()
        status, raw = await self._fetch_usage()
        if status == 401:
            await self._ensure_valid_token(force=True)
            status, raw = await self._fetch_usage()
            if status == 401:
                raise ConfigEntryAuthFailed("Authentication failed - token may be invalid")
        return _parse_usage(raw)

    async def _fetch_usage(self) -> tuple[int, dict[str, Any]]:
        """GET the usage endpoint; returns (status, body). Raises UpdateFailed on errors."""
        access_token = self.config_entry.data[CONF_ACCESS_TOKEN]
        headers = {
            "Authorization": f"Bearer {access_token}",
            "anthropic-beta": API_BETA_HEADER,
        }
        try:
            session = aiohttp_client.async_get_clientsession(self.hass)
            async with session.get(
                USAGE_API_URL,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as resp:
                if resp.status == 401:
                    return 401, {}
                if resp.status >= 300:
                    raise UpdateFailed(f"Error fetching usage data (HTTP {resp.status})")
                raw = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise UpdateFailed(f"Error fetching usage data: {type(err).__name__}") from None
        if not isinstance(raw, dict):
            raise UpdateFailed("Usage endpoint returned an unexpected body")
        return resp.status, raw

    async def _ensure_valid_token(self, force: bool = False) -> None:
        """Refresh the access token if expired (or when forced after a 401)."""
        expires_at = self.config_entry.data.get(CONF_EXPIRES_AT, 0)
        if not force and time.time() < expires_at - 60:
            return

        refresh_token = self.config_entry.data.get(CONF_REFRESH_TOKEN)
        if not refresh_token:
            raise ConfigEntryAuthFailed("No refresh token available")

        if time.monotonic() < self._token_retry_at:
            raise UpdateFailed("Token refresh is temporarily deferred")

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": OAUTH_CLIENT_ID,
        }

        try:
            session = aiohttp_client.async_get_clientsession(self.hass)
            async with session.post(
                OAUTH_TOKEN_URL,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise ConfigEntryAuthFailed(f"Token refresh rejected ({resp.status})")
                if resp.status == 400:
                    try:
                        error_data = await resp.json()
                    except (aiohttp.ClientError, ValueError):
                        error_data = {}
                    error = error_data.get("error") if isinstance(error_data, dict) else None
                    if isinstance(error, dict):
                        error = error.get("type")
                    if error == "invalid_grant":
                        raise ConfigEntryAuthFailed("Refresh token rejected")
                if resp.status >= 300:
                    delay = _token_retry_delay(resp.headers.get("Retry-After"))
                    self._token_retry_at = time.monotonic() + delay
                    raise UpdateFailed(f"Token endpoint temporarily unavailable ({resp.status})")
                token_data = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            self._token_retry_at = time.monotonic() + 60
            raise UpdateFailed(f"Token refresh request failed: {type(err).__name__}") from None

        if (
            not isinstance(token_data, dict)
            or not isinstance(token_data.get("access_token"), str)
            or not token_data["access_token"]
        ):
            self._token_retry_at = time.monotonic() + 60
            raise UpdateFailed("Token refresh response missing a valid access token")

        try:
            expires_in = float(token_data.get("expires_in", 3600))
            if not math.isfinite(expires_in) or expires_in <= 0:
                raise ValueError
        except (TypeError, ValueError):
            self._token_retry_at = time.monotonic() + 60
            raise UpdateFailed("Token refresh response has an invalid expiration") from None

        new_refresh_token = token_data.get(CONF_REFRESH_TOKEN, refresh_token)
        if new_refresh_token is None:
            new_refresh_token = refresh_token
        if not isinstance(new_refresh_token, str) or not new_refresh_token:
            self._token_retry_at = time.monotonic() + 60
            raise UpdateFailed("Token refresh response has an invalid refresh token")

        self._token_retry_at = 0
        new_data = {
            **self.config_entry.data,
            CONF_ACCESS_TOKEN: token_data["access_token"],
            CONF_REFRESH_TOKEN: new_refresh_token,
            CONF_EXPIRES_AT: time.time() + expires_in,
        }
        self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)


SESSION_SECONDS = 5 * 60 * 60
WEEK_SECONDS = 7 * 24 * 60 * 60


def _usage_pace(
    utilization: float | None, resets_at: str | None, window_seconds: int
) -> float | None:
    """Percentage points used ahead (+) or behind (-) an even pace through the window.

    None when the window has no reset time (no active session) or the
    timestamp can't be parsed. Elapsed time is clamped to the window so a stale
    or far-off reset time can't produce a pace outside -100..+100.
    """
    if utilization is None or not resets_at:
        return None
    try:
        reset_dt = datetime.fromisoformat(resets_at)
        remaining = (reset_dt - datetime.now(UTC)).total_seconds()
    except (ValueError, TypeError):
        return None
    elapsed = min(max(window_seconds - remaining, 0), window_seconds)
    return round(utilization - elapsed / window_seconds * 100, 1)


def _parse_usage(raw: dict[str, Any]) -> dict[str, Any]:
    """Parse raw API response into flat sensor data dict."""
    data: dict[str, Any] = {}

    five_hour = raw.get("five_hour")
    if five_hour:
        data["session_usage_percent"] = five_hour.get("utilization")
        data["session_reset_time"] = five_hour.get("resets_at")
        pace = _usage_pace(
            five_hour.get("utilization"), five_hour.get("resets_at"), SESSION_SECONDS
        )
        if pace is not None:
            data["session_usage_pace"] = pace

    seven_day = raw.get("seven_day")
    if seven_day:
        utilization = seven_day.get("utilization")
        reset_time = seven_day.get("resets_at")
        data["week_usage_percent"] = utilization
        data["week_reset_time"] = reset_time
        pace = _usage_pace(utilization, reset_time, WEEK_SECONDS)
        if pace is not None:
            data["week_usage_pace"] = pace

    seven_day_sonnet = raw.get("seven_day_sonnet")
    if seven_day_sonnet:
        data["week_sonnet_usage_percent"] = seven_day_sonnet.get("utilization")
        data["week_sonnet_reset_time"] = seven_day_sonnet.get("resets_at")

    # Overage/extra usage. The older API exposes this under "extra_usage" with
    # credits in minor currency units; the newer API (mid-2026) moved it to a
    # top-level "spend" object. Read whichever is enabled.
    extra = raw.get("extra_usage")
    spend = raw.get("spend")
    if extra and extra.get("is_enabled"):
        divisor = 10 ** extra.get("decimal_places", 2)
        used = extra.get("used_credits")
        limit = extra.get("monthly_limit")
        used_value = used / divisor if used is not None else None
        limit_value = limit / divisor if limit is not None else None
        data["extra_usage_enabled"] = True
        data["extra_usage_percent"] = _percent_or_derive(
            extra.get("utilization"), used_value, limit_value
        )
        data["extra_usage_credits"] = used_value
        data["extra_usage_limit"] = limit_value
    elif spend and spend.get("enabled"):
        # In the "spend" schema both "used" and "limit" are money objects of the
        # form {"amount_minor": int, "currency": str, "exponent": int}; "limit"
        # may be null when no cap is set. "percent" is already 0-100.
        used = spend.get("used") or {}
        limit = spend.get("limit") or {}
        amount = used.get("amount_minor")
        limit_amount = limit.get("amount_minor")
        used_value = amount / 10 ** used.get("exponent", 2) if amount is not None else None
        limit_value = (
            limit_amount / 10 ** limit.get("exponent", 2) if limit_amount is not None else None
        )
        data["extra_usage_enabled"] = True
        data["extra_usage_percent"] = _percent_or_derive(
            spend.get("percent"), used_value, limit_value
        )
        data["extra_usage_credits"] = used_value
        data["extra_usage_limit"] = limit_value
    elif extra is not None or spend is not None:
        data["extra_usage_enabled"] = False

    data.update(parse_credit(raw))
    data["limits"] = _parse_limits(raw.get("limits"))
    data["promo_credits"] = _parse_promo_credits(raw.get("promo_credits"))

    return data


def _parse_promo_credits(promos: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Parse the top-level promo_credits[] array into a dict keyed by program_id.

    Promotional credit programs (e.g. Claude Duet's weekly $500) are covered
    usage that doesn't count toward the session/weekly limits. Each entry has
    a dollar allowance, a utilization percent, and a reset time. Programs come
    and go, so they're keyed by program_id like the limits[] buckets.
    """
    parsed: dict[str, dict[str, Any]] = {}
    for entry in promos or []:
        if not isinstance(entry, dict):
            continue
        program_id = entry.get("program_id")
        if not program_id:
            continue
        key = slugify(str(program_id))
        if key in parsed:
            continue
        # ISO-8601 strings in one format sort chronologically; the latest
        # period end is when the promo itself expires.
        ends = [
            p["ends_at"]
            for p in entry.get("periods") or []
            if isinstance(p, dict) and p.get("ends_at")
        ]
        parsed[key] = {
            "label": entry.get("label") or str(program_id),
            "used_dollars": entry.get("used_dollars"),
            "limit_dollars": entry.get("limit_dollars"),
            "utilization": entry.get("utilization"),
            "resets_at": entry.get("resets_at"),
            "program_id": program_id,
            "ends_at": max(ends, default=None),
            "terms_line": entry.get("terms_line"),
        }
    return parsed


def _percent_or_derive(
    percent: float | None, used: float | None, limit: float | None
) -> float | None:
    """Return the API's percent, or work it out from used / limit when it is null.

    The API sends a null utilization/percent while nothing has been spent in the
    current cycle, which would leave the Extra Usage sensor "unknown" even though
    the used and limit amounts are present.
    """
    if percent is not None:
        return percent
    if used is None or not limit:
        return None
    return round(used / limit * 100, 1)


def _parse_limits(limits: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Parse the top-level limits[] array into a dict keyed by stable bucket key.

    The flat seven_day_* keys in the payload are null placeholders on every
    account tested (they even include feature-flag codenames); the live
    per-scope meters exist only in this array. Buckets are keyed by
    kind + model + surface so new models/surfaces appear automatically.
    scope.model.id is null in current payloads, so display_name is the only
    model identifier — a model rename therefore creates a new bucket (the old
    one goes unavailable; recorder history is preserved).
    """
    parsed: dict[str, dict[str, Any]] = {}
    for entry in limits or []:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if not kind:
            continue
        scope = entry.get("scope") or {}
        model = (scope.get("model") or {}).get("display_name")
        surface = scope.get("surface")

        key_parts = [str(kind)]
        label_parts: list[str] = []
        if kind == "session":
            label_parts.append("Session Limit")
        elif kind == "weekly_all":
            label_parts.append("Weekly All Models Limit")
        elif kind == "weekly_scoped":
            label_parts.append("Weekly")
        else:
            label_parts.append(str(kind).replace("_", " ").title())
        if model:
            key_parts.append(slugify(model))
            if kind == "weekly_scoped":
                label_parts.append(f"{model} Limit")
            else:
                label_parts.append(model)
        elif kind == "weekly_scoped":
            label_parts.append("Scoped Limit")
        if surface:
            key_parts.append(slugify(str(surface)))
            label_parts.append(f"({surface})")

        key = "_".join(key_parts)
        if key in parsed:
            # Defensive: identical bucket appearing twice — keep the first.
            continue
        parsed[key] = {
            "label": " ".join(label_parts),
            "percent": entry.get("percent"),
            "resets_at": entry.get("resets_at"),
            "severity": entry.get("severity"),
            "is_active": entry.get("is_active"),
            "kind": kind,
            "group": entry.get("group"),
            "model": model,
            "surface": surface,
        }
    return parsed

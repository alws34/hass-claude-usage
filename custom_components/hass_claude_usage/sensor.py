"""Sensor platform for Claude Usage integration."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import ClaudeUsageConfigEntry, ClaudeUsageCoordinator, entry_interval, is_admin_entry
from .admin_coordinator import AdminUsageCoordinator
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_NAME,
    CONF_EXPIRES_AT,
    CONF_ORGANIZATION_ID,
    CONF_ORGANIZATION_NAME,
    CONF_ORGANIZATION_TYPE,
    CONF_SUBSCRIPTION_LEVEL,
    SENSOR_DEFINITIONS,
)
from .entity import build_device_info

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClaudeUsageConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Claude Usage sensors."""
    if is_admin_entry(entry):
        _setup_admin_sensors(entry, async_add_entities)
        return

    coordinator = entry.runtime_data
    async_add_entities(
        ClaudeUsageSensor(coordinator, entry, key, name, unit, icon, device_class)
        for key, name, unit, icon, device_class in SENSOR_DEFINITIONS
    )
    async_add_entities(
        [
            ClaudeAccountInfoSensor(coordinator, entry, "account_info", "Account"),
            ClaudeAccountInfoSensor(coordinator, entry, "plan", "Plan"),
        ]
    )

    # Dynamic per-bucket limit sensors from the payload's limits[] array.
    # Buckets can appear at any time (new model, new surface, plan change),
    # so re-sync on every coordinator update and add entities for unseen
    # bucket keys. Buckets that later VANISH from the payload are never
    # removed — their sensors read unavailable and recorder history survives.
    known_limit_keys: set[str] = set()

    def _sync_limit_entities() -> None:
        limits = (coordinator.data or {}).get("limits") or {}
        new_entities = [
            ClaudeUsageLimitSensor(coordinator, entry, key, meta["label"])
            for key, meta in limits.items()
            if key not in known_limit_keys
        ]
        if new_entities:
            known_limit_keys.update(e.limit_key for e in new_entities)
            async_add_entities(new_entities)

    _sync_limit_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_limit_entities))

    # Promotional credit programs (e.g. Claude Duet) work the same way:
    # one sensor per program_id, added as programs appear, left unavailable
    # once a program drops out of the payload.
    known_promo_keys: set[str] = set()

    def _sync_promo_entities() -> None:
        promos = (coordinator.data or {}).get("promo_credits") or {}
        new_entities = [
            ClaudeUsagePromoSensor(coordinator, entry, key, meta["label"])
            for key, meta in promos.items()
            if key not in known_promo_keys
        ]
        if new_entities:
            known_promo_keys.update(e.promo_key for e in new_entities)
            async_add_entities(new_entities)

    _sync_promo_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_promo_entities))


class ClaudeUsageSensor(CoordinatorEntity[ClaudeUsageCoordinator], SensorEntity):
    """A sensor for a Claude usage metric."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ClaudeUsageCoordinator,
        entry: ClaudeUsageConfigEntry,
        key: str,
        name: str,
        unit: str | None,
        icon: str,
        device_class: str | None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._key = key
        self._is_timestamp = device_class == "timestamp"
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        if self._is_timestamp:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif unit is not None:
            self._attr_state_class = SensorStateClass.MEASUREMENT

        self._attr_device_info = build_device_info(entry)

    @property
    def available(self) -> bool:
        """Return True if the sensor value is present in coordinator data."""
        if self._key == "api_error":
            return True
        if not super().available:
            return False
        if self.coordinator.data is None:
            return False
        return self._key in self.coordinator.data

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        if self._key == "api_error":
            return 0 if self.coordinator.last_update_success else 1
        if self.coordinator.data is None:
            return None
        value = self.coordinator.data.get(self._key)
        if value is not None and self._is_timestamp:
            try:
                return datetime.fromisoformat(value)
            except (ValueError, TypeError):
                _LOGGER.warning("Invalid timestamp value for %s: %s", self._key, value)
                return None
        return value


class ClaudeUsageLimitSensor(CoordinatorEntity[ClaudeUsageCoordinator], SensorEntity):
    """A dynamically-created sensor for one bucket of the limits[] array.

    State is the bucket's percent; resets_at / severity / is_active and the
    scope fields ride along as attributes. The reset time is deliberately an
    attribute rather than a companion sensor so a payload with many scoped
    buckets doesn't double the entity count.
    """

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:gauge"

    def __init__(
        self,
        coordinator: ClaudeUsageCoordinator,
        entry: ClaudeUsageConfigEntry,
        key: str,
        label: str,
    ) -> None:
        """Initialize the limit sensor."""
        super().__init__(coordinator)
        self.limit_key = key
        self._attr_unique_id = f"{entry.entry_id}_limit_{key}"
        self._attr_name = f"{label} Usage"

        self._attr_device_info = build_device_info(entry)

    def _bucket(self) -> dict[str, Any] | None:
        limits = (self.coordinator.data or {}).get("limits") or {}
        return limits.get(self.limit_key)

    @property
    def available(self) -> bool:
        """Available while the bucket is present in the current payload."""
        return super().available and self._bucket() is not None

    @property
    def native_value(self) -> Any:
        """Return the bucket's percent."""
        bucket = self._bucket()
        return None if bucket is None else bucket.get("percent")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the rest of the bucket alongside the percent."""
        bucket = self._bucket()
        if bucket is None:
            return None
        return {
            "resets_at": bucket.get("resets_at"),
            "severity": bucket.get("severity"),
            "is_active": bucket.get("is_active"),
            "kind": bucket.get("kind"),
            "group": bucket.get("group"),
            "model": bucket.get("model"),
            "surface": bucket.get("surface"),
        }


class ClaudeUsagePromoSensor(CoordinatorEntity[ClaudeUsageCoordinator], SensorEntity):
    """A dynamically-created sensor for one promotional credit program.

    State is dollars used this period; the allowance, percent, and reset
    time ride along as attributes.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = "USD"
    _attr_icon = "mdi:gift-outline"

    def __init__(
        self,
        coordinator: ClaudeUsageCoordinator,
        entry: ClaudeUsageConfigEntry,
        key: str,
        label: str,
    ) -> None:
        """Initialize the promo sensor."""
        super().__init__(coordinator)
        self.promo_key = key
        self._attr_unique_id = f"{entry.entry_id}_promo_{key}"
        self._attr_name = f"{label} Promo Credits"
        self._attr_device_info = build_device_info(entry)

    def _promo(self) -> dict[str, Any] | None:
        promos = (self.coordinator.data or {}).get("promo_credits") or {}
        return promos.get(self.promo_key)

    @property
    def available(self) -> bool:
        """Available while the program is present in the current payload."""
        return super().available and self._promo() is not None

    @property
    def native_value(self) -> Any:
        """Return dollars used this period."""
        promo = self._promo()
        return None if promo is None else promo.get("used_dollars")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the allowance, percent, and timing alongside the spend."""
        promo = self._promo()
        if promo is None:
            return None
        return {
            "limit_dollars": promo.get("limit_dollars"),
            "utilization": promo.get("utilization"),
            "resets_at": promo.get("resets_at"),
            "ends_at": promo.get("ends_at"),
            "program_id": promo.get("program_id"),
            "terms_line": promo.get("terms_line"),
        }


class ClaudeAccountInfoSensor(CoordinatorEntity[ClaudeUsageCoordinator], SensorEntity):
    """Diagnostic sensors that surface an account entry's settings.

    "Account" carries every non-secret setting of the config entry as
    attributes; "Plan" is the subscription tier on its own. Tokens are never
    exposed, not even masked.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: ClaudeUsageCoordinator,
        entry: ClaudeUsageConfigEntry,
        key: str,
        name: str,
    ) -> None:
        """Initialize the info sensor."""
        super().__init__(coordinator)
        self._key = key
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_icon = (
            "mdi:account-circle" if key == "account_info" else "mdi:card-account-details-star"
        )
        self._attr_device_info = build_device_info(entry)

    @property
    def available(self) -> bool:
        """Settings are known even while the API is down."""
        return True

    @property
    def native_value(self) -> Any:
        """Account name, or the plan tier."""
        data = self._entry.data
        if self._key == "plan":
            return data.get(CONF_SUBSCRIPTION_LEVEL)
        return _no_email(data.get(CONF_ACCOUNT_NAME)) or "Claude account"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Every non-secret setting of the entry."""
        if self._key != "account_info":
            return None
        data = self._entry.data
        expires_at = data.get(CONF_EXPIRES_AT)
        return {
            "account_name": _no_email(data.get(CONF_ACCOUNT_NAME)),
            "account_id": data.get(CONF_ACCOUNT_ID),
            "organization_id": data.get(CONF_ORGANIZATION_ID),
            "organization_name": _no_email(data.get(CONF_ORGANIZATION_NAME)),
            "organization_type": data.get(CONF_ORGANIZATION_TYPE),
            "subscription_level": data.get(CONF_SUBSCRIPTION_LEVEL),
            "update_interval_minutes": round(entry_interval(self._entry) / 60, 2),
            "access_token_expires_at": (
                datetime.fromtimestamp(expires_at, UTC).isoformat() if expires_at else None
            ),
            "entry_title": _no_email(self._entry.title),
            "last_update_success": self.coordinator.last_update_success,
        }


def _no_email(value: Any) -> Any:
    """Hide a value that is an email address.

    Entity states and attributes are readable by every Home Assistant user and
    kept by the recorder, so the account email never goes into them.
    """
    if isinstance(value, str) and "@" in value:
        return None
    return value


# --- Organization API usage (Admin API key) ---------------------------------


def _setup_admin_sensors(
    entry: ClaudeUsageConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: AdminUsageCoordinator = entry.runtime_data
    async_add_entities(
        [
            AdminOrgSensor(coordinator, entry, "org_cost_mtd", "Organization Cost Month to Date"),
            AdminOrgSensor(coordinator, entry, "org_cost_today", "Organization Cost Today"),
            AdminOrgSensor(coordinator, entry, "organization", "Organization"),
            AdminOrgSensor(coordinator, entry, "data_refreshed_at", "Data Refreshed At"),
        ]
    )

    # One set of sensors per API key, added as keys appear (new key, first
    # usage). Keys that drop out keep their sensors, which read unavailable.
    known: set[str] = set()

    def _sync() -> None:
        report = coordinator.data
        if report is None:
            return
        new = [kid for kid in report.keys if kid not in known]
        if not new:
            return
        known.update(new)
        async_add_entities(
            AdminKeySensor(coordinator, entry, kid, metric)
            for kid in sorted(new)
            for metric in ADMIN_KEY_METRICS
        )

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


# metric key -> (name suffix, unit, icon, is_money, period)
ADMIN_KEY_METRICS: dict[str, tuple[str, str, str, bool, str]] = {
    "cost_mtd": ("Cost Month to Date", "USD", "mdi:cash", True, "month"),
    "cost_today": ("Cost Today", "USD", "mdi:cash-clock", True, "day"),
    "input_tokens_mtd": ("Input Tokens Month to Date", "tokens", "mdi:import", False, "month"),
    "output_tokens_mtd": ("Output Tokens Month to Date", "tokens", "mdi:export", False, "month"),
}

_KEY_META_ATTRS = (
    "api_key_id",
    "status",
    "key_type",
    "scope",
    "workspace_id",
    "workspace_name",
    "created_at",
    "expires_at",
    "created_by_type",
    "created_by_id",
)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class AdminKeySensor(CoordinatorEntity[AdminUsageCoordinator], SensorEntity):
    """Cost or tokens for one API key, month to date (UTC) or today (UTC)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AdminUsageCoordinator,
        entry: ClaudeUsageConfigEntry,
        key_id: str,
        metric: str,
    ) -> None:
        """Initialize the per-key sensor. unique_id: <entry>_<apikey_id>_<metric>."""
        super().__init__(coordinator)
        self.key_id = key_id
        self._metric = metric
        suffix, unit, icon, is_money, self._period = ADMIN_KEY_METRICS[metric]
        self._suffix = suffix
        self._attr_unique_id = f"{entry.entry_id}_{key_id}_{metric}"
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_state_class = SensorStateClass.TOTAL
        if is_money:
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 2
        self._attr_device_info = build_device_info(entry)

    def _key(self) -> dict[str, Any] | None:
        report = self.coordinator.data
        return None if report is None else report.keys.get(self.key_id)

    @property
    def name(self) -> str:
        """Named after the key's current name, so a rename in the Console shows up."""
        key = self._key()
        key_name = (key or {}).get("name") or self.key_id
        return f"{key_name} {self._suffix}"

    @property
    def available(self) -> bool:
        """Available while the key is in the report."""
        return super().available and self._key() is not None

    @property
    def native_value(self) -> Any:
        """Cost in USD, or a token count."""
        key = self._key()
        return None if key is None else key.get(self._metric)

    @property
    def last_reset(self) -> datetime | None:
        """Start of the UTC month or day the total covers."""
        report = self.coordinator.data
        if report is None:
            return None
        return _parse_ts(report.month_start if self._period == "month" else report.day_start)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Key metadata, the token breakdown and the data watermark."""
        key = self._key()
        report = self.coordinator.data
        if key is None or report is None:
            return None
        attrs: dict[str, Any] = {
            "key_name": key.get("name"),
            "period_start": report.month_start if self._period == "month" else report.day_start,
            "data_refreshed_at": report.data_refreshed_at,
        }
        if self._metric == "cost_mtd":
            attrs.update({a: key.get(a) for a in _KEY_META_ATTRS})
            attrs.update(
                {
                    "list_cost_usd": key.get("list_cost_mtd"),
                    "requests": key.get("requests_mtd"),
                    "input_tokens": key.get("input_tokens_mtd"),
                    "uncached_input_tokens": key.get("uncached_input_tokens_mtd"),
                    "cache_creation_input_tokens": key.get("cache_creation_input_tokens_mtd"),
                    "cache_read_input_tokens": key.get("cache_read_input_tokens_mtd"),
                    "output_tokens": key.get("output_tokens_mtd"),
                    "web_search_requests": key.get("web_search_requests_mtd"),
                }
            )
        elif self._metric == "input_tokens_mtd":
            attrs.update(
                {
                    "uncached_input_tokens": key.get("uncached_input_tokens_mtd"),
                    "cache_creation_input_tokens": key.get("cache_creation_input_tokens_mtd"),
                    "cache_read_input_tokens": key.get("cache_read_input_tokens_mtd"),
                    "requests": key.get("requests_mtd"),
                }
            )
        else:
            attrs["api_key_id"] = key.get("api_key_id")
        return attrs


class AdminOrgSensor(CoordinatorEntity[AdminUsageCoordinator], SensorEntity):
    """Organization-wide totals, plus the entry's settings as a diagnostic sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AdminUsageCoordinator,
        entry: ClaudeUsageConfigEntry,
        key: str,
        name: str,
    ) -> None:
        """Initialize the organization sensor."""
        super().__init__(coordinator)
        self._key = key
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        if key in ("org_cost_mtd", "org_cost_today"):
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_native_unit_of_measurement = "USD"
            self._attr_suggested_display_precision = 2
            self._attr_icon = "mdi:cash-multiple"
        elif key == "data_refreshed_at":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        else:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            self._attr_icon = "mdi:domain"
        self._attr_device_info = build_device_info(entry)

    @property
    def available(self) -> bool:
        """The settings sensor stays available; the rest follow the coordinator."""
        if self._key == "organization":
            return True
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> Any:
        """Organization totals, its name, or the data watermark."""
        report = self.coordinator.data
        if self._key == "organization":
            return self._entry.data.get(CONF_ORGANIZATION_NAME)
        if report is None:
            return None
        if self._key == "data_refreshed_at":
            return _parse_ts(report.data_refreshed_at)
        return report.org.get("cost_mtd" if self._key == "org_cost_mtd" else "cost_today")

    @property
    def last_reset(self) -> datetime | None:
        """Start of the UTC month or day for the cost totals."""
        report = self.coordinator.data
        if report is None or self._key not in ("org_cost_mtd", "org_cost_today"):
            return None
        return _parse_ts(report.month_start if self._key == "org_cost_mtd" else report.day_start)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Totals' context, or every non-secret setting of the entry."""
        report = self.coordinator.data
        if self._key == "organization":
            org = report.org if report else {}
            backoff = self.coordinator.backoff_until
            last = self.coordinator.last_success
            return {
                "organization_id": self._entry.data.get(CONF_ORGANIZATION_ID),
                "organization_name": self._entry.data.get(CONF_ORGANIZATION_NAME),
                "update_interval_minutes": round(entry_interval(self._entry) / 60, 2),
                "api_key_count": org.get("api_key_count"),
                "active_api_key_count": org.get("active_api_key_count"),
                "workspace_count": org.get("workspace_count"),
                "data_refreshed_at": report.data_refreshed_at if report else None,
                "last_successful_poll": last.isoformat() if last else None,
                "rate_limited_until": backoff.isoformat() if backoff else None,
                "time_zone_for_periods": "UTC",
                "entry_title": self._entry.title,
            }
        if report is None or self._key == "data_refreshed_at":
            return None
        mtd = self._key == "org_cost_mtd"
        attrs: dict[str, Any] = {
            "period_start": report.month_start if mtd else report.day_start,
            "data_refreshed_at": report.data_refreshed_at,
        }
        if mtd:
            attrs.update(
                {
                    "list_cost_usd": report.org.get("list_cost_mtd"),
                    "requests": report.org.get("requests_mtd"),
                    "input_tokens": report.org.get("input_tokens_mtd"),
                    "cache_read_input_tokens": report.org.get("cache_read_input_tokens_mtd"),
                    "output_tokens": report.org.get("output_tokens_mtd"),
                }
            )
        return attrs

"""Update interval select for Claude Usage entries."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ClaudeUsageConfigEntry, async_apply_interval, entry_interval, interval_choices
from .const import CONF_UPDATE_INTERVAL
from .entity import build_device_info


def minutes_label(seconds: int) -> str:
    """60 -> "1 min", 3600 -> "60 min", 90 -> "1.5 min"."""
    minutes = seconds / 60
    return f"{minutes:g} min"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClaudeUsageConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the update interval select."""
    async_add_entities([UpdateIntervalSelect(entry)])


class UpdateIntervalSelect(SelectEntity):
    """Poll interval, stored in the entry options like the options flow does.

    Changing it reschedules the coordinator right away.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:timer-cog-outline"
    _attr_name = "Update Interval"

    def __init__(self, entry: ClaudeUsageConfigEntry) -> None:
        """Initialize the select."""
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_update_interval"
        self._attr_device_info = build_device_info(entry)

    def _choices(self) -> dict[str, int]:
        return {minutes_label(m * 60): m * 60 for m in interval_choices(self._entry)}

    @property
    def options(self) -> list[str]:
        """Preset choices, plus the current value if it was set to something else."""
        choices = list(self._choices())
        current = minutes_label(entry_interval(self._entry))
        if current not in choices:
            choices.append(current)
        return choices

    @property
    def current_option(self) -> str | None:
        """The configured interval."""
        return minutes_label(entry_interval(self._entry))

    async def async_select_option(self, option: str) -> None:
        """Store the new interval in the entry options."""
        seconds = self._choices().get(option)
        if seconds is None:
            return
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, CONF_UPDATE_INTERVAL: seconds}
        )
        async_apply_interval(self._entry, seconds)
        self.async_write_ha_state()

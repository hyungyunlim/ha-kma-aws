"""Rain: on from the first minute the station measures rain (or its detector, where it reports one, sees it,
or the radar shows 0.5 mm/h or more there), off after 20 dry minutes."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import KmaEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([KmaRain(entry.runtime_data, "rain", "binary_sensor")])


class KmaRain(KmaEntity, BinarySensorEntity):
    # The 2-hour bins change every minute while it rains; history has the sensors for that
    _unrecorded_attributes = frozenset({"recent", "wet"})

    @property
    def is_on(self) -> bool:
        return self.coordinator.data["raining"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        return {
            "started": data["started"] and data["started"].isoformat(),  # the current or last spell
            "stopped": data["stopped"] and data["stopped"].isoformat(),  # None while it rains
            "rain_15m": data["rain_15m"],
            "rain_60m": data["rain_60m"],
            "rain_today": data["rain_today"],
            "radar": data.get("radar"),  # mm/h on the radar at the station, every 5 minutes
            "recent": data["recent"],  # mm per 10 minutes over the last 2 hours, oldest first
            "wet": data["wet"],  # minutes with rain in each of those bins
            "station": self.coordinator.station["ko"],
        }

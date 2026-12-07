"""Rainfall over 15 minutes, 60 minutes and since midnight, plus temperature and humidity."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfPrecipitationDepth, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import KmaEntity

# Gauges count 0.1 mm: without one decimal HA would show a first 0.5 mm as "1 mm"
RAIN = (SensorDeviceClass.PRECIPITATION, UnitOfPrecipitationDepth.MILLIMETERS)
SENSORS = {
    "rain_15m": (*RAIN, SensorStateClass.MEASUREMENT, 1),
    "rain_60m": (*RAIN, SensorStateClass.MEASUREMENT, 1),
    "rain_today": (*RAIN, SensorStateClass.TOTAL_INCREASING, 1),
    "temperature": (SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS, SensorStateClass.MEASUREMENT, 1),
    "humidity": (SensorDeviceClass.HUMIDITY, PERCENTAGE, SensorStateClass.MEASUREMENT, 0),
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities(KmaSensor(entry.runtime_data, key, "sensor") for key in SENSORS)


class KmaSensor(KmaEntity, SensorEntity):
    def __init__(self, coordinator, key: str, platform: str) -> None:
        super().__init__(coordinator, key, platform)
        (
            self._attr_device_class,
            self._attr_native_unit_of_measurement,
            self._attr_state_class,
            self._attr_suggested_display_precision,
        ) = SENSORS[key]

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data[self._key]

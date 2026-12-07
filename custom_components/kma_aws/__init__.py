"""KMA AWS Weather: rain detection and rainfall from the Korea Meteorological Administration's ground stations.

Polls the KMA API Hub's AWS minute data for one station every minute. Its rain gauge counts 0.1 mm,
so a nearby station says within minutes whether it is raining, which forecasts and models only guess.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from aiohttp import ClientError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import aws
from .const import CONF_STATION, DOMAIN

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
STALE_AFTER = timedelta(minutes=30)  # a station that stopped reporting shows as unavailable


class KmaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(minutes=1))
        self.station: dict[str, Any] = entry.data[CONF_STATION]

    async def _async_update_data(self) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        try:
            minutes = await aws.fetch_minutes(session, self.config_entry.data[CONF_API_KEY], self.station["id"], dt_util.now())
            data = aws.summarize(minutes)
        except aws.KmaError as err:
            raise UpdateFailed(f"KMA API Hub: {err.reason} {err}") from err
        except (ClientError, TimeoutError) as err:
            raise UpdateFailed(f"KMA API Hub unreachable: {err}") from err
        if dt_util.now() - data["observed"] > STALE_AFTER:
            raise UpdateFailed(f"Station {self.station['id']} has not reported since {data['observed']}")
        return data


class KmaEntity(CoordinatorEntity[KmaCoordinator]):
    _attr_has_entity_name = True
    _attr_attribution = "기상청 API허브"

    def __init__(self, coordinator: KmaCoordinator, key: str, platform: str) -> None:
        super().__init__(coordinator)
        station = coordinator.station
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{station['id']}_{key}"
        # Latin ids whatever the UI language (stations have no English names): binary_sensor.kma_gangnam_rain
        self.entity_id = f"{platform}.kma_{slugify(station['en'] or station['ko']) or station['id']}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(station["id"]))},
            name=f"기상청 {station['ko']}",
            manufacturer="기상청",
            model=f"AWS {station['id']}",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://apihub.kma.go.kr",
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = KmaCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

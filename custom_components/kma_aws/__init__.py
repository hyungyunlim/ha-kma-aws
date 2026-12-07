"""KMA AWS Weather: rain detection and rainfall from the Korea Meteorological Administration's ground stations.

Polls the KMA API Hub's AWS minute data for one station every minute. Its rain gauge counts 0.1 mm
(some 0.5 mm), so a nearby station says within minutes whether it is raining, which forecasts and models
only guess. Every 5 minutes the radar composite at the station adds the light rain a coarse gauge misses.
"""

from __future__ import annotations

from datetime import datetime, timedelta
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
RADAR_EVERY = timedelta(minutes=5)  # the composite comes out every 10 minutes


class KmaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(minutes=1))
        self.station: dict[str, Any] = entry.data[CONF_STATION]
        self._radar: float | None = None  # mm/h at the station
        self._radar_tried: datetime | None = None
        self._radar_wet: list[datetime] = []  # when the radar showed rain here, the last 3 hours
        self._radar_off = False  # not applied for on the API Hub: the gauge alone

    async def _async_update_data(self) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        key, now = self.config_entry.data[CONF_API_KEY], dt_util.now()
        await self._update_radar(session, key, now)
        try:
            minutes = await aws.fetch_minutes(session, key, self.station["id"], now)
            data = aws.summarize(minutes, self._radar_wet)
        except (aws.KmaError, ClientError, TimeoutError) as err:
            hard = isinstance(err, aws.KmaError) and err.reason in ("invalid_auth", "not_applied")
            # The API Hub often answers 504 for a minute or two: keep the last reading rather than going unavailable
            if not hard and self.data and now - self.data["observed"] <= STALE_AFTER:
                _LOGGER.debug("KMA API Hub failed, keeping the last reading: %s", err)
                return self.data
            reason = f"{err.reason} {err}" if isinstance(err, aws.KmaError) else f"unreachable: {err}"
            raise UpdateFailed(f"KMA API Hub: {reason}") from err
        if now - data["observed"] > STALE_AFTER:
            raise UpdateFailed(f"Station {self.station['id']} has not reported since {data['observed']}")
        return {**data, "radar": self._radar}

    async def _update_radar(self, session: Any, key: str, now: datetime) -> None:
        if self._radar_off or (self._radar_tried and now - self._radar_tried < RADAR_EVERY):
            return
        self._radar_tried = now
        try:
            self._radar = await aws.fetch_radar(session, key, self.station["lat"], self.station["lon"], now)
        except aws.KmaError as err:
            if err.reason == "not_applied":
                self._radar_off = True
                _LOGGER.warning("Radar off: apply for 레이더 → 레이더 합성영상 (nph-rdr_cmp1_imgp) on the API Hub to catch light rain")
            else:
                _LOGGER.debug("Radar: %s", err)
            return
        except (ClientError, TimeoutError, ValueError, KeyError) as err:
            _LOGGER.debug("Radar: %s", err)  # extra to the gauge, so a miss only waits for the next try
            return
        if self._radar is not None and self._radar >= aws.RADAR_RAIN:
            self._radar_wet.append(now)
        self._radar_wet = [t for t in self._radar_wet if now - t <= timedelta(minutes=aws.WINDOW_MINUTES)]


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

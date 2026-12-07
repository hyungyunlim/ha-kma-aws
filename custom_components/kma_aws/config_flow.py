"""Config flow: the API Hub key, then a station (nearest to home first)."""

from __future__ import annotations

from dataclasses import asdict
import re
from typing import Any

from aiohttp import ClientError
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from . import aws
from .const import CONF_STATION, DOMAIN

KEY_SCHEMA = vol.Schema(
    {vol.Required(CONF_API_KEY): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))}
)


class KmaConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._key = ""
        self._stations: list[tuple[aws.Station, float]] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            key = user_input[CONF_API_KEY].strip()
            try:
                stations = await aws.fetch_stations(async_get_clientsession(self.hass), key)
            except aws.KmaError as err:
                errors["base"] = err.reason
            except (ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                if not stations:
                    errors["base"] = "no_data"
                else:
                    self._key = key
                    self._stations = aws.by_distance(stations, self.hass.config.latitude, self.hass.config.longitude)
                    return await self.async_step_station()
        return self.async_show_form(step_id="user", data_schema=KEY_SCHEMA, errors=errors)

    async def async_step_station(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            # A picked label ends in "(108)"; a typed station number works too
            match = re.search(r"(\d+)\)?\s*$", str(user_input[CONF_STATION]))
            station = next((s for s, _ in self._stations if match and s.id == int(match[1])), None)
            if station is None:
                errors["base"] = "unknown_station"
            else:
                await self.async_set_unique_id(str(station.id))
                self._abort_if_unique_id_configured()
                try:
                    aws.summarize(await aws.fetch_minutes(async_get_clientsession(self.hass), self._key, station.id, dt_util.now()))
                except aws.KmaError as err:
                    errors["base"] = err.reason
                except (ClientError, TimeoutError):
                    errors["base"] = "cannot_connect"
                else:
                    return self.async_create_entry(
                        title=f"기상청 {station.ko}", data={CONF_API_KEY: self._key, CONF_STATION: asdict(station)}
                    )
        # The label doubles as the value: with custom values on, the field shows the value, not the label
        labels = [f"{s.ko} · {km:.1f} km ({s.id})" for s, km in self._stations]
        options = [selector.SelectOptionDict(value=label, label=label) for label in labels]
        schema = vol.Schema(
            {
                vol.Required(CONF_STATION, default=options[0]["value"]): selector.SelectSelector(
                    # Typing filters the list, so a station far from home (another house) is easy to find too
                    selector.SelectSelectorConfig(options=options, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN)
                )
            }
        )
        return self.async_show_form(step_id="station", data_schema=schema, errors=errors)

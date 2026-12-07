"""KMA API Hub AWS minute data: fetch, parse, and turn into rain state.

No Home Assistant or aiohttp imports, so `python3 aws.py` runs the self-check.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import re
from typing import Any

BASE_URL = "https://apihub.kma.go.kr/api/typ01"
KST = timezone(timedelta(hours=9))
WINDOW_MINUTES = 180  # fetched every update, so a spell's start survives restarts
GAP_MINUTES = 20  # this long without rain ends a spell: in drizzle the 0.1 mm gauge tips only every few minutes
BINS = 12  # the last 2 hours in 10-minute bins, for the frames' bars
BIN_MINUTES = 10
HANGUL = re.compile("[가-힣]")


class KmaError(Exception):
    """reason is a config flow error key: invalid_auth, not_applied, cannot_connect, no_data."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason


@dataclass
class Station:
    id: int
    ko: str
    en: str
    lat: float
    lon: float


@dataclass
class Minute:
    time: datetime
    detect: float | None  # RE: 1 rain detected, 0 none; most stations send -99.9 (none) as of 2026-12
    rn15: float | None
    rn60: float | None
    day: float | None  # since midnight
    ta: float | None
    hm: float | None
    fell: float = 0.0  # mm in this minute, from the daily total
    wet: bool = False


async def fetch(session: Any, path: str, params: dict[str, Any], key: str) -> str:
    """GET a typ01 text API. session is an aiohttp ClientSession."""
    async with asyncio.timeout(20):
        async with session.get(f"{BASE_URL}/{path}", params={**params, "authKey": key}) as resp:
            status, body = resp.status, await resp.read()
    text = _decode(body)
    if text.lstrip().startswith("{"):  # errors come as {"result": {"status": 401, "message": ...}}
        try:
            status = int(json.loads(text)["result"]["status"])
        except (ValueError, KeyError, TypeError):
            pass
    if status == 401:
        raise KmaError("invalid_auth")
    if status == 403:
        raise KmaError("not_applied")
    if status != 200:
        raise KmaError("cannot_connect", f"HTTP {status}")
    return text


async def fetch_stations(session: Any, key: str) -> list[Station]:
    return parse_stations(await fetch(session, "url/stn_inf.php", {"inf": "AWS", "stn": "", "help": 0}, key))


async def fetch_minutes(session: Any, key: str, station: int, now: datetime) -> list[Minute]:
    end = now.astimezone(KST)
    params = {
        "tm1": (end - timedelta(minutes=WINDOW_MINUTES)).strftime("%Y%m%d%H%M"),
        "tm2": end.strftime("%Y%m%d%H%M"),
        "stn": station,
        "disp": 0,
        "help": 0,
    }
    return parse_minutes(await fetch(session, "cgi-bin/url/nph-aws2_min", params, key))


def _decode(body: bytes) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("euc-kr", errors="replace")  # older typ01 text pages


def parse_stations(text: str) -> list[Station]:
    """stn_inf.php rows: STN_ID LON LAT ... STN_KO STN_EN ... (only the id, position and names are kept)."""
    stations = []
    for line in text.splitlines():
        tokens = line.split()
        if len(tokens) < 4 or tokens[0].startswith("#"):
            continue
        try:
            station, a, b = int(tokens[0]), float(tokens[1]), float(tokens[2])
        except ValueError:
            continue
        ko = next((t for t in tokens[3:] if HANGUL.search(t)), None)
        if ko is None:
            continue
        after = tokens[tokens.index(ko) + 1 : tokens.index(ko) + 2]
        en = after[0] if after and re.fullmatch(r"[A-Za-z][\w.-]*", after[0]) else ""
        lon, lat = (a, b) if a > b else (b, a)  # in Korea the longitude is always the larger
        stations.append(Station(station, ko, en, lat, lon))
    return stations


def by_distance(stations: list[Station], lat: float, lon: float) -> list[tuple[Station, float]]:
    def km(s: Station) -> float:
        p1, p2 = math.radians(lat), math.radians(s.lat)
        h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(s.lon - lon) / 2) ** 2
        return 12742 * math.asin(math.sqrt(h))

    return sorted(((s, km(s)) for s in stations), key=lambda pair: pair[1])


def parse_minutes(text: str) -> list[Minute]:
    """nph-aws2_min (disp=0): a '#' header line names the columns, then one whitespace-separated row per minute."""
    header: list[str] | None = None
    minutes: dict[datetime, Minute] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            columns = stripped.lstrip("#").split()
            if "STN" in columns and "RE" in columns:
                header = columns
            continue
        values = stripped.rstrip("=").replace(",", " ").split()
        if header is None or len(values) < len(header):
            continue
        row = dict(zip(header, values))
        try:
            time = datetime.strptime(values[0], "%Y%m%d%H%M").replace(tzinfo=KST)
        except ValueError:
            continue
        minutes[time] = Minute(
            time=time,
            detect=_num(row.get("RE"), 0),
            rn15=_num(row.get("RN-15m"), 0),
            rn60=_num(row.get("RN-60m"), 0),
            day=_num(row.get("RN-DAY"), 0),
            ta=_num(row.get("TA"), -50),
            hm=_num(row.get("HM"), 0),
        )
    return [minutes[t] for t in sorted(minutes)]


def _num(value: str | None, low: float) -> float | None:
    """Missing values come as -99 and the like."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= low else None


def summarize(minutes: list[Minute]) -> dict[str, Any]:
    """The latest values plus the current or last rain spell and the last 2 hours in bins.

    A minute is wet when the daily total grew (0.1 mm gauges) or the detector saw rain. The newest
    minute often arrives with some or all values still missing, so each value comes from the newest
    minute that has it.
    """
    valid = [m for m in minutes if m.detect is not None or m.day is not None or m.ta is not None]
    if not valid:
        raise KmaError("no_data")
    last = valid[-1]
    previous = None
    for m in valid:
        if m.day is not None:
            if previous is not None:
                m.fell = round(m.day - previous if m.day >= previous else m.day, 1)  # restarts at midnight
            previous = m.day
        m.wet = m.detect == 1 or m.fell > 0
    gap = timedelta(minutes=GAP_MINUTES)
    wet = [m.time for m in valid if m.wet]
    raining = bool(wet) and last.time - wet[-1] <= gap
    started = stopped = None
    if wet:
        started = wet[-1]
        for time in reversed(wet[:-1]):
            if started - time > gap:
                break
            started = time
        if not raining:
            stopped = wet[-1] + timedelta(minutes=1)
    recent, wet_minutes = [0.0] * BINS, [0] * BINS
    for m in valid:
        index = BINS - 1 - int((last.time - m.time).total_seconds() // 60) // BIN_MINUTES
        if 0 <= index < BINS:
            recent[index] += m.fell
            wet_minutes[index] += m.wet
    return {
        "observed": last.time,
        "raining": raining,
        "started": started,
        "stopped": stopped,
        "rain_15m": _newest(valid, "rn15"),
        "rain_60m": _newest(valid, "rn60"),
        "rain_today": _newest(valid, "day"),
        "temperature": _newest(valid, "ta"),
        "humidity": _newest(valid, "hm"),
        "recent": [round(v, 1) for v in recent],
        "wet": wet_minutes,
    }


def _newest(minutes: list[Minute], field: str) -> float | None:
    return next((getattr(m, field) for m in reversed(minutes) if getattr(m, field) is not None), None)


def _demo() -> None:
    # Rows as nph-aws2_min sends them (2026-12): RE is -99.9, gauges count 0.1 mm, the newest minute may be empty
    header = "# YYMMDDHHMI   STN    WD1    WS1    WDS    WSS   WD10   WS10     TA     RE RN-15m RN-60m RN-12H RN-DAY     HM     PA     PS     TD"
    rows = ["#START7777", header, "#        KST    ID    deg    m/s    deg    m/s    deg    m/s      C      1     mm     mm     mm     mm      %    hPa    hPa     C"]
    start = datetime(2026, 7, 1, 13, 0, tzinfo=KST)
    day = 4.0
    for i in range(126):  # 13:00..15:05: rain 14:00-14:40 with a 12-minute lull, so one spell
        t = start + timedelta(minutes=i)
        if 60 <= i <= 100 and not 70 < i < 82 and i % 3 == 0:
            day += 0.1
        if i == 125:  # the newest minute has not arrived yet
            rows.append(f"{t:%Y%m%d%H%M}   108  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9  -99.9")
        elif i == 124:  # temperature in, rain not yet
            rows.append(f"{t:%Y%m%d%H%M}   108   87.4    1.5  102.6    2.8   83.1    2.4   11.6  -99.9  -99.9  -99.9  -99.9  -99.9   78.7 1011.0 1013.8    7.9")
        else:
            rows.append(f"{t:%Y%m%d%H%M}   108   87.4    1.5  102.6    2.8   83.1    2.4   11.5  -99.9    0.0    0.0    4.0 {day:6.1f}   78.7 1011.0 1013.8    7.9")
    rows.append("#7777END")
    minutes = parse_minutes("\n".join(rows))
    assert len(minutes) == 126 and minutes[0].detect is None and minutes[-1].ta is None
    s = summarize(minutes)
    assert s["observed"] == start + timedelta(minutes=124) and s["temperature"] == 11.6, s
    assert s["rain_today"] == round(day, 1) and s["humidity"] == 78.7, s  # from 15:03, the newest with rain
    assert not s["raining"] and s["started"] == start + timedelta(minutes=60), s  # 14:00
    assert s["stopped"] == start + timedelta(minutes=100), s  # last 0.1 mm at 14:39
    assert abs(sum(s["recent"]) - (day - 4.0)) < 1e-9 and sum(s["wet"]) == 10, s
    s = summarize(minutes[:111])  # 14:50, 11 minutes after the last 0.1 mm: still raining
    assert s["raining"] and s["stopped"] is None and s["started"] == start + timedelta(minutes=60), s
    # midnight: the daily total restarts
    a, b = Minute(start, None, 0, 0, 10.0, 5, 50), Minute(start + timedelta(minutes=1), None, 0, 0, 0.5, 5, 50)
    assert summarize([a, b])["recent"][-1] == 0.5 and summarize([a, b])["raining"]
    # stn_inf.php comes in EUC-KR; STN_EN is "----" and some names carry a " *"
    body = (
        "# STN           LON           LAT STN_SP          HT     HT_WD  LAU STN STN_KO               STN_EN   FCT_ID   LAW_ID    BASIN LAW_ADDR\n"
        "  400  127.04700000   37.51300000 01111000     40.00      7.00 4109 109 강남 *               ----     11B10101 1168010100  101 서울특별시 강남구\n"
        "  108  126.96580000   37.57140000 01111000     85.80     18.00 4111 109 서울                 ----     11B10101 1111017400  101 서울특별시 종로구\n"
        "#7777END\n"
    ).encode("euc-kr")
    near = by_distance(parse_stations(_decode(body)), 37.5663, 126.9779)  # Seoul City Hall
    assert [(s.id, s.ko, s.en) for s, _ in near] == [(108, "서울", ""), (400, "강남", "")] and near[0][1] < 2, near
    print("ok")


if __name__ == "__main__":
    _demo()

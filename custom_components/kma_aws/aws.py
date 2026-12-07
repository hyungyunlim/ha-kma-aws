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
import struct
from typing import Any
import zlib

BASE_URL = "https://apihub.kma.go.kr/api/typ01"
RADAR_URL = "https://apihub.kma.go.kr/api/typ03/cgi/rdr/nph-rdr_cmp1_imgp"
RADAR_RAIN = 0.5  # mm/h on the radar at the station counts as rain: some gauges tip only every 0.5 mm
RADAR_HALF_M = 5000  # the radar image asked for: 10 km around the station, ~15 px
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
    """GET a typ01 text API (or any API Hub URL). session is an aiohttp ClientSession."""
    url = path if path.startswith("https://") else f"{BASE_URL}/{path}"
    async with asyncio.timeout(20):
        async with session.get(url, params={**params, "authKey": key}) as resp:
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


async def fetch_radar(session: Any, key: str, lat: float, lon: float, now: datetime) -> float | None:
    """Rain rate (mm/h) on the HSR radar composite at a place: the newest 10-minute image, a few minutes late.
    None when the radar has no image for the last half hour."""
    x, y = lcc(lon, lat)
    newest = now.astimezone(KST) - timedelta(minutes=5)
    for back in range(3):
        t = newest - timedelta(minutes=newest.minute % 10 + 10 * back)
        tm = t.strftime("%Y%m%d%H%M")
        params = {
            "PROJ": "LCC", "cmp": "HSP", "obs": "ECHD", "qcd": "HSLP", "grid": 2, "itv": 10, "dataDtlCd": "rdr_hsr_0",
            "data1": "h01", "data2": "hsr", "STARTX": f"{x - RADAR_HALF_M:.0f}", "STARTY": f"{y + RADAR_HALF_M:.0f}",
            "ENDX": f"{x + RADAR_HALF_M:.0f}", "ENDY": f"{y - RADAR_HALF_M:.0f}", "ZOOMLVL": 13, "selWs": "kh",
            "tm": tm, "tm_st": tm, "tm_ed": tm, "tm2": tm,
        }
        result = json.loads(await fetch(session, RADAR_URL, params, key))["data"]["result"]
        if result.get("nodata") == "true":
            continue
        async with asyncio.timeout(20):
            async with session.get(f"https://apihub.kma.go.kr{result['url']}") as resp:
                png = await resp.read()
        box = [float(result[k]) for k in ("imageCoverageStartProjX", "imageCoverageStartProjY", "imageCoverageEndProjX", "imageCoverageEndProjY")]
        return radar_at(png, box, x, y)
    return None


def lcc(lon: float, lat: float) -> tuple[float, float]:
    """KMA's Lambert conformal conic for radar images (standard parallels 30/60, origin 0°N 126°E), metres."""
    p1, p2, r = math.radians(30), math.radians(60), 6371008.8
    n = math.log(math.cos(p1) / math.cos(p2)) / math.log(math.tan(math.pi / 4 + p2 / 2) / math.tan(math.pi / 4 + p1 / 2))
    f = math.cos(p1) * math.tan(math.pi / 4 + p1 / 2) ** n / n
    rho = r * f / math.tan(math.pi / 4 + math.radians(lat) / 2) ** n
    theta = n * math.radians(lon - 126)
    return rho * math.sin(theta), r * f - rho * math.cos(theta)


# HSR legend colours to mm/h, read off KMA's legend image (the API's own colour table is all zeros)
LEGEND = [
    ((0, 200, 255), 0.1), ((0, 155, 245), 0.5), ((0, 74, 245), 1.0), ((0, 255, 0), 2.0), ((0, 190, 0), 3.0),
    ((0, 140, 0), 4.0), ((0, 90, 0), 5.0), ((255, 255, 0), 6.0), ((255, 220, 31), 7.0), ((249, 205, 0), 8.0),
    ((224, 185, 0), 9.0), ((204, 170, 0), 10.0), ((255, 102, 0), 15.0), ((255, 50, 0), 20.0), ((210, 0, 0), 25.0),
    ((180, 0, 0), 30.0), ((224, 169, 255), 40.0), ((201, 105, 255), 50.0), ((179, 41, 255), 60.0), ((147, 0, 228), 70.0),
    ((179, 180, 222), 90.0), ((76, 78, 177), 110.0), ((0, 3, 144), 150.0), ((51, 51, 51), 150.0),
]


def rain_rate(r: int, g: int, b: int, a: int) -> float:
    if a < 32:
        return 0.0
    colour, mmh = min(LEGEND, key=lambda item: sum((p - q) ** 2 for p, q in zip((r, g, b), item[0])))
    return mmh if sum((p - q) ** 2 for p, q in zip((r, g, b), colour)) < 3 * 40 * 40 else 0.0  # far from all: not rain


def radar_at(png: bytes, box: list[float], x: float, y: float) -> float:
    """Mean rate over the 3×3 pixels (~2 km) at an LCC point; box is the image's x0, y0 (top-left), x1, y1."""
    width, height, pixels = png_rgba(png)
    px = int((x - box[0]) / (box[2] - box[0]) * width)
    py = int((box[1] - y) / (box[1] - box[3]) * height)
    rates = [rain_rate(*pixels[j * width + i]) for j in range(py - 1, py + 2) for i in range(px - 1, px + 2) if 0 <= i < width and 0 <= j < height]
    return round(sum(rates) / len(rates), 1) if rates else 0.0


def png_rgba(data: bytes) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    """A small 8-bit RGB or RGBA, non-interlaced PNG (what the radar API sends) as RGBA pixels.
    ponytail: stdlib zlib instead of Pillow; enough for KMA's radar images, raises ValueError for anything else."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, header = 8, b"", None
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos : pos + 8])
        chunk = data[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + length
    if header is None or header[2] != 8 or header[3] not in (2, 6) or header[6] != 0:
        raise ValueError(f"unsupported PNG {header}")
    width, height, channels = header[0], header[1], 4 if header[3] == 6 else 3
    raw, stride, rows, prev = zlib.decompress(idat), width * channels, [], bytearray(width * channels)
    for row in range(height):
        kind, line = raw[row * (stride + 1)], bytearray(raw[row * (stride + 1) + 1 : (row + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - channels] if i >= channels else 0
            b, c = prev[i], prev[i - channels] if i >= channels else 0
            if kind == 1:
                line[i] = (line[i] + a) & 255
            elif kind == 2:
                line[i] = (line[i] + b) & 255
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    pixels = [tuple(line[i : i + channels]) + ((255,) if channels == 3 else ()) for line in rows for i in range(0, stride, channels)]
    return width, height, pixels  # type: ignore[return-value]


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


def summarize(minutes: list[Minute], radar_wet: list[datetime] | None = None) -> dict[str, Any]:
    """The latest values plus the current or last rain spell and the last 2 hours in bins.

    A minute is wet when the daily total grew (0.1 or 0.5 mm gauges) or the detector saw rain; radar_wet
    adds the times the radar showed rain at the station, which light rain reaches long before a 0.5 mm
    gauge tips. The newest minute often arrives with some or all values still missing, so each value
    comes from the newest minute that has it.
    """
    radar_wet = radar_wet or []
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
    wet = sorted({m.time for m in valid if m.wet} | set(radar_wet))
    raining = bool(wet) and max([last.time, *radar_wet]) - wet[-1] <= gap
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
    # drizzle the gauge misses: the radar's readings carry the spell
    dry = minutes[:55]  # 13:00-13:54, no rain in the gauge
    s = summarize(dry, [start + timedelta(minutes=45), start + timedelta(minutes=50), start + timedelta(minutes=56)])
    assert s["raining"] and s["started"] == start + timedelta(minutes=45) and s["stopped"] is None, s
    s = summarize(dry, [start + timedelta(minutes=20)])  # radar rain 34 minutes ago: over
    assert not s["raining"] and s["stopped"] == start + timedelta(minutes=21), s
    # the radar image: a 3×3 PNG (RGB, Sub-filtered rows), legend green = 2 mm/h in the middle
    raw = b""
    for row in [[(0, 0, 0)] * 3, [(0, 0, 0), (0, 255, 0), (0, 0, 0)], [(0, 0, 0)] * 3]:
        flat = [v for pixel in row for v in pixel]  # filter 1 (Sub): each byte minus the one a pixel to its left
        raw += b"\x01" + bytes((flat[i] - (flat[i - 3] if i >= 3 else 0)) & 255 for i in range(len(flat)))
    chunk = lambda kind, body: struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 3, 3, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    assert png_rgba(png)[2][4] == (0, 255, 0, 255) and png_rgba(png)[2][0] == (0, 0, 0, 255)
    assert radar_at(png, [0, 3, 3, 0], 1.5, 1.5) == round(2.0 / 9, 1) and rain_rate(0, 255, 0, 255) == 2.0
    x, y = lcc(121.307, 40.574)  # the top-left corner of the API's sample box
    assert abs(x + 384_032) < 1_500 and abs(y - 4_878_818) < 1_500, (x, y)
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

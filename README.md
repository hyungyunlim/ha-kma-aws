# KMA AWS Weather (기상청 지상관측) for Home Assistant

Is it raining at home right now? Forecasts and model-based weather services guess. The Korea Meteorological Administration's ~600 ground stations (AWS) report rainfall every minute from gauges that count 0.1 mm (some 0.5 mm), so the nearest one knows within minutes. Light rain can take a long while to tip a 0.5 mm gauge, so the radar composite at the station counts too. This integration reads both through the [KMA API Hub](https://apihub.kma.go.kr).

## Entities

| Entity | What |
|---|---|
| `binary_sensor.kma_<station>_rain` | On from the first minute the station measures rain, or the radar shows 0.5 mm/h or more at the station (checked every 5 minutes); off after 20 dry minutes (in drizzle the gauge tips only every few minutes). The minute data also has a rain-detector field (RE), used when a station reports it; as of December 2026 the Seoul stations send none. |
| `sensor.kma_<station>_rain_15m` / `_rain_60m` / `_rain_today` | Rainfall over the last 15 minutes, the last hour, and since midnight (mm). |
| `sensor.kma_<station>_temperature` / `_humidity` | 1-minute averages at the station. |

The rain sensor's attributes: `started` / `stopped` (the current or last spell), `rain_15m`, `rain_60m`, `rain_today`, `radar` (mm/h on the radar at the station), `recent` (mm per 10 minutes over the last 2 hours, oldest first), `wet` (minutes with rain in each of those bins), `station`. The [Immich Frame Controller](https://github.com/hyungyunlim/immich-ha-sa) uses them to show rain on photo frames.

Entity ids use the romanized station name (`강남` → `kma_gangnam`). A spell's start comes from the last 3 hours of minute data, so a Home Assistant restart in the middle of a shower does not look like a new one. The API Hub often fails for a minute or two (HTTP 504, timeouts); the sensors keep their last reading through that and go unavailable only when the station has not reported for 30 minutes.

## Setup

1. Sign up at [apihub.kma.go.kr](https://apihub.kma.go.kr) and apply (자동 승인) for:
   - 지상관측 → **방재기상관측(AWS) 매분자료** (`nph-aws2_min`)
   - 지상관측 → **지상관측 지점정보** (`stn_inf.php`)
   - optional, to catch light rain: 레이더 → **레이더 합성영상** (`nph-rdr_cmp1_imgp`). Without it the sensor uses the gauge alone and logs a warning once.
2. Install: HACS → Custom repositories → this repository, category Integration. Or copy `custom_components/kma_aws` into your config folder. Restart Home Assistant.
3. Settings → Devices & services → Add integration → **KMA AWS Weather**. Paste the key from 마이페이지; the stations closest to your home come first (type to search for another).

Each update is one call (a 3-hour window for one station) per minute, plus a small radar image (two calls) every 5 minutes: about 2,000 a day; the API Hub allows 20,000.

## Example: push only to whoever is home

```yaml
automation:
  - alias: Rain started
    triggers:
      - trigger: state
        entity_id: binary_sensor.kma_gangnam_rain
        from: "off"
        to: "on"
    actions:
      - if:
          - condition: state
            entity_id: person.me
            state: home
        then:
          - action: notify.mobile_app_my_phone
            data:
              title: 비가 오기 시작했어요
              message: 창문과 빨래를 확인하세요.
```

## Check

`python3 custom_components/kma_aws/aws.py` runs the parser, rain-spell and radar-image self-check (no Home Assistant needed).

Data: 기상청 API허브 (공공누리). Not affiliated with or endorsed by the Korea Meteorological Administration.

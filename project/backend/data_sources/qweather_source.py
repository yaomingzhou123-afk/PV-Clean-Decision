"""和风天气（QWeather）数据源适配：国内可直连，替代 Open-Meteo/PVGIS 的大陆部署方案。

- Key 只从环境变量 QWEATHER_API_KEY 读取，绝不写入代码/仓库。
- 天气：/v7/weather/3d（日预报，forecast，非实测）；风速 km/h → m/s。
- 空气：/v7/air/now（近实时，作近实时输入，非预报/非实测）。
- 辐照：和风免费版不提供日辐照，使用"晴空+云量"确定性估算（明确标注 estimate，非实测），
  或由用户提供 E_d（theoretical）优先。
"""
import math
import os
from datetime import date

from data_sources.base import fetch_json, valid_coords
from data_sources.models import error_record, make_record, now_iso

SOURCE_WEATHER = "qweather-forecast"
SOURCE_AIR = "qweather-air"
DATA_TYPE_WEATHER = "weather_forecast"
DATA_TYPE_AIR = "air_quality_forecast"
DATA_KIND = "forecast"

UNITS = {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%", "temp_max": "°C", "temp_min": "°C"}
AIR_UNITS = {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}

IRRADIANCE_METHOD = "clear_sky_estimate(date,lat,cloud)"

# 站点坐标缺 PM10 时的邻近城市监测站（如实标注"非本站坐标，最近城市监测点"）
_NEARBY_STATIONS = [
    (44.14, 87.18, "昌吉市"),
    (43.91, 87.32, "乌鲁木齐市"),
]


def _parse_air(data: dict) -> dict:
    pollutants = (data or {}).get("pollutants") or []
    values = {}
    for item in pollutants:
        if not isinstance(item, dict):
            continue
        c = str(item.get("code") or "").lower()
        conc = item.get("concentration")
        val = _f(conc.get("value")) if isinstance(conc, dict) else None
        if val is None:
            val = _f(item.get("value"))
        if c and val is not None:
            values[c] = val
    return values


def _base() -> str:
    return (os.getenv("QWEATHER_HOST") or "https://devapi.qweather.com").rstrip("/")


def _key() -> str:
    return (os.getenv("QWEATHER_API_KEY") or "").strip()


def _day_of_year(date_str: str):
    try:
        y, m, d = (int(x) for x in date_str.split("-"))
        return date(y, m, d).timetuple().tm_yday
    except (ValueError, AttributeError):
        return None


def estimate_daily_ghi_kwh(date_str: str, lat: float, cloud_pct) -> float | None:
    """晴空+云量折减的日水平面辐照估算（kWh/m²，确定性近似，明确为估算，非实测）。"""
    n = _day_of_year(date_str)
    if n is None:
        return None
    latr = math.radians(float(lat))
    decl = math.radians(23.45 * math.sin(math.radians(360.0 / 365.0 * (284 + n))))
    cosz = math.sin(latr) * math.sin(decl) + math.cos(latr) * math.cos(decl)
    cosz = max(cosz, 0.03)
    ghi_noon = 1098.0 * cosz * math.exp(-0.057 / cosz)  # W/m² 晴空水平面（Haurwitz 近似）
    try:
        ws = math.degrees(math.acos(max(-1.0, min(1.0, -math.tan(latr) * math.tan(decl)))))
        daylen = 2.0 * ws / 15.0
    except ValueError:
        daylen = 12.0
    daily_clear = ghi_noon * daylen / 1000.0
    cloud = max(0.0, min(100.0, float(cloud_pct))) if isinstance(cloud_pct, (int, float)) else 0.0
    cloud_factor = 1.0 - 0.75 * (cloud / 100.0) ** 3.4
    return round(max(0.0, daily_clear * cloud_factor), 2)


def _f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_err(err, key):
    if not err:
        return err
    return str(err).replace(key, "***") if key else str(err)


async def get_forecast(lat: float, lng: float) -> dict:
    """3 天日预报 → {record, days}。辐照为估算值（和风免费版不提供日辐照）。"""
    if not valid_coords(lat, lng):
        return {"record": error_record(SOURCE_WEATHER, DATA_TYPE_WEATHER, DATA_KIND, lat, lng, "经纬度非法"), "days": None}
    key = _key()
    if not key:
        return {"record": error_record(SOURCE_WEATHER, DATA_TYPE_WEATHER, DATA_KIND, lat, lng, "未配置 QWEATHER_API_KEY"), "days": None}
    params = {"location": f"{lng},{lat}", "key": key, "lang": "zh"}
    data, err = await fetch_json(f"{_base()}/v7/weather/3d", params, source=SOURCE_WEATHER, data_kind=DATA_KIND)
    if err:
        return {"record": error_record(SOURCE_WEATHER, DATA_TYPE_WEATHER, DATA_KIND, lat, lng, _safe_err(err, key)), "days": None}
    if str((data or {}).get("code")) != "200":
        return {"record": error_record(SOURCE_WEATHER, DATA_TYPE_WEATHER, DATA_KIND, lat, lng, f"QWeather code={((data or {}).get('code'))}"), "days": None}
    daily = (data or {}).get("daily") or []
    days = []
    for d in daily:
        date_str = str(d.get("fxDate") or "")
        rain = _f(d.get("precip"))
        wind_kmh = _f(d.get("windSpeedDay"))
        wind_ms = round(wind_kmh / 3.6, 1) if wind_kmh is not None else None
        cloud = _f(d.get("cloud"))
        irr = estimate_daily_ghi_kwh(date_str, lat, cloud)
        if irr is None or wind_ms is None or rain is None:
            continue
        days.append({
            "date": date_str,
            "irradiance": irr,
            "rain": rain,
            "wind": wind_ms,
            "cloud": cloud,
            "temp_max": _f(d.get("tempMax")),
            "temp_min": _f(d.get("tempMin")),
        })
    if not days:
        return {"record": error_record(SOURCE_WEATHER, DATA_TYPE_WEATHER, DATA_KIND, lat, lng, "接口返回但无有效日数据"), "days": None}
    record = make_record(
        source=SOURCE_WEATHER,
        data_type=DATA_TYPE_WEATHER,
        data_kind=DATA_KIND,
        latitude=lat,
        longitude=lng,
        value={"days": len(days), "irradiance_estimated": True, "irradiance_method": IRRADIANCE_METHOD,
               "wind_max": max(d["wind"] for d in days)},
        unit=UNITS,
        valid_time=f"{days[0]['date']} ~ {days[-1]['date']}",
    )
    return {"record": record, "days": days}


async def get_air(lat: float, lng: float) -> dict:
    """近实时空气质量（和风 v1 airquality/current）→ {record, air}。

    新版和风的空气质量接口为 /airquality/v1/current/{lat}/{lng}（v7/air/now 在新主机上返回 403）。
    作为近实时输入（非预报、非地面站实测）。
    """
    if not valid_coords(lat, lng):
        return {"record": error_record(SOURCE_AIR, DATA_TYPE_AIR, DATA_KIND, lat, lng, "经纬度非法"), "air": None}
    key = _key()
    if not key:
        return {"record": error_record(SOURCE_AIR, DATA_TYPE_AIR, DATA_KIND, lat, lng, "未配置 QWEATHER_API_KEY"), "air": None}
    params = {"key": key, "lang": "zh"}
    data, err = await fetch_json(f"{_base()}/airquality/v1/current/{lat}/{lng}", params, source=SOURCE_AIR, data_kind=DATA_KIND)
    if err:
        return {"record": error_record(SOURCE_AIR, DATA_TYPE_AIR, DATA_KIND, lat, lng, _safe_err(err, key)), "air": None}
    code = (data or {}).get("code")
    if code is not None and str(code) != "200":
        return {"record": error_record(SOURCE_AIR, DATA_TYPE_AIR, DATA_KIND, lat, lng, f"QWeather code={code}"), "air": None}

    values = _parse_air(data)
    pm10 = values.get("pm10")
    station_note = None
    if pm10 is None:
        # 站点坐标无 PM10（部分区域站点不报）：取邻近城市监测站，并如实标注"非本站坐标"
        for nlat, nlng, name in _NEARBY_STATIONS:
            nd, nerr = await fetch_json(f"{_base()}/airquality/v1/current/{nlat}/{nlng}", params, source=SOURCE_AIR, data_kind=DATA_KIND)
            if nerr:
                continue
            nvals = _parse_air(nd)
            if nvals.get("pm10") is not None:
                pm10 = nvals["pm10"]
                if values.get("pm2p5") is None and nvals.get("pm2p5") is not None:
                    values["pm2p5"] = nvals["pm2p5"]
                station_note = f"{name}（邻近城市监测站，非本站坐标）"
                break
    if pm10 is None:
        return {"record": error_record(SOURCE_AIR, DATA_TYPE_AIR, DATA_KIND, lat, lng, "接口返回但 PM10 无有效值（本站与邻近站点均缺失）"), "air": None}
    air = {"pm10": pm10, "pm2_5": values.get("pm2p5") or values.get("pm25"), "dust": values.get("dust"), "basis": "air_now_v1"}
    if station_note:
        air["pm10_station"] = station_note
    meta = (data or {}).get("metadata") or {}
    record = make_record(
        source=SOURCE_AIR,
        data_type=DATA_TYPE_AIR,
        data_kind=DATA_KIND,
        latitude=lat,
        longitude=lng,
        value=air,
        unit=AIR_UNITS,
        valid_time=str(meta.get("pubTime") or meta.get("updateTime") or now_iso()),
    )
    return {"record": record, "air": air}
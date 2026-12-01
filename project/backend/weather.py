import asyncio
import os

from data_sources import qweather_source
from data_sources.models import now_iso, simulation_record
from data_sources.open_meteo_air import get_air
from data_sources.open_meteo_forecast import _daily_to_raw_days, get_forecast, sanitize_days
from data_sources.pvgis_source import get_pvgis

FALLBACK_FORECAST = {
    "days": [
        {"date": "样例 D1", "irradiance": 2.9, "rain": 0.0, "wind": 9.5, "cloud": 15, "temp_max": None, "temp_min": None},
        {"date": "样例 D2", "irradiance": 3.1, "rain": 0.0, "wind": 11.0, "cloud": 10, "temp_max": None, "temp_min": None},
        {"date": "样例 D3", "irradiance": 2.4, "rain": 0.8, "wind": 14.0, "cloud": 45, "temp_max": None, "temp_min": None},
    ],
    "source": "fallback",
}

FALLBACK_AIR = {"pm10": 86.0, "dust": 80.0, "source": "fallback"}

DEMO_FORECAST = {
    "days": [
        {"date": "演示 D1", "irradiance": 5.9, "rain": 0.0, "wind": 8.0, "cloud": 5, "temp_max": None, "temp_min": None},
        {"date": "演示 D2", "irradiance": 6.1, "rain": 0.0, "wind": 9.0, "cloud": 4, "temp_max": None, "temp_min": None},
        {"date": "演示 D3", "irradiance": 5.4, "rain": 0.0, "wind": 11.0, "cloud": 8, "temp_max": None, "temp_min": None},
    ],
    "source": "demo",
}

DEMO_AIR = {"pm10": 135.0, "dust": 120.0, "source": "demo"}

FORECAST_UNITS = {"irradiance": "kWh/m²", "rain": "mm", "wind": "m/s", "cloud": "%", "temp_max": "°C", "temp_min": "°C"}
AIR_UNITS = {"pm10": "μg/m³", "pm2_5": "μg/m³", "dust": "μg/m³"}


def demo_context() -> dict:
    """演示模式：完全离线，全部数据为 simulation，显式标注，不伪装成任何真实接口数据。"""
    ts = now_iso()
    records = [
        simulation_record("demo-builtin", "weather_forecast", 44.01, 87.31, DEMO_FORECAST, FORECAST_UNITS, "演示 3 天"),
        simulation_record("demo-builtin", "air_quality_forecast", 44.01, 87.31, DEMO_AIR, AIR_UNITS, "演示 48 小时"),
    ]
    for r in records:
        r["fetched_at"] = ts
    forecast = {**DEMO_FORECAST, "fetched_at": ts, "quality": "demo", "record_source_id": records[0]["source_id"]}
    air = {**DEMO_AIR, "fetched_at": ts, "quality": "demo", "record_source_id": records[1]["source_id"]}
    return {
        "forecast": forecast,
        "air": air,
        "theoretical": None,
        "quality": "demo",
        "fetched_at": ts,
        "data_source_records": records,
    }


async def fetch_context(lat: float, lng: float, loss_pct: float = 10.0) -> dict:
    """聚合天气 / 空气质量 /（可选）历史气候数据源。

    数据源可切换（环境变量 WEATHER_PROVIDER）：
    - openmeteo（默认）：Open-Meteo 预报/空气 + PVGIS 历史；
    - qweather：和风天气（国内直连）预报/空气；PVGIS 默认跳过（国外，华为云大陆区不可达；
      如需启用设 ENABLE_PVGIS=1）。和风免费版无日辐照，辐照为"晴空+云量"估算并显式标注。
    单源失败时该源降级为内置样例并追加 simulation 记录（显式标注，不伪装）。
    """
    provider = (os.getenv("WEATHER_PROVIDER") or "openmeteo").strip().lower()
    if provider == "qweather":
        f, a = await asyncio.gather(
            qweather_source.get_forecast(lat, lng),
            qweather_source.get_air(lat, lng),
        )
        records = [f["record"], a["record"]]
        forecast_source, air_source = "qweather", "qweather"
        theoretical = None
        if os.getenv("ENABLE_PVGIS", "0") == "1":
            p = await get_pvgis(lat, lng, loss_pct)
            records.append(p["record"])
            theoretical = p["pvgis"] if p["pvgis"] else None
        expected_live = 3 if os.getenv("ENABLE_PVGIS", "0") == "1" else 2
    else:
        f, a, p = await asyncio.gather(
            get_forecast(lat, lng),
            get_air(lat, lng),
            get_pvgis(lat, lng, loss_pct),
        )
        records = [f["record"], a["record"], p["record"]]
        forecast_source, air_source = "open-meteo", "open-meteo-air"
        theoretical = p["pvgis"] if p["pvgis"] else None
        expected_live = 3

    if f["days"]:
        forecast = {"days": f["days"], "source": forecast_source, "fetched_at": f["record"]["fetched_at"], "quality": "live"}
    else:
        forecast = {**FALLBACK_FORECAST, "fetched_at": now_iso(), "quality": "fallback"}
        records.append(
            simulation_record("fallback-builtin", "weather_forecast", lat, lng, FALLBACK_FORECAST, FORECAST_UNITS, "预报接口失败，降级样例")
        )

    if a["air"]:
        air = {**a["air"], "source": air_source, "fetched_at": a["record"]["fetched_at"], "quality": "live"}
    else:
        air = {**FALLBACK_AIR, "fetched_at": now_iso(), "quality": "fallback"}
        records.append(
            simulation_record("fallback-builtin", "air_quality_forecast", lat, lng, FALLBACK_AIR, AIR_UNITS, "空气质量接口失败，降级样例")
        )

    live_sources = sum(1 for x in (forecast.get("quality"), air.get("quality")) if x == "live") + (1 if theoretical else 0)
    if live_sources == expected_live:
        quality = "live-good"
    elif live_sources >= 1:
        quality = "live-degraded"
    else:
        quality = "fallback"

    return {
        "forecast": forecast,
        "air": air,
        "theoretical": theoretical,
        "quality": quality,
        "fetched_at": now_iso(),
        "data_source_records": records,
    }
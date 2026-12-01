"""国内数据源（和风天气 QWeather）适配专项测试。

使用 mock 的 fetch_json，不访问真实网络、不使用真实 Key。
覆盖：单位换算/字段映射、辐照估算、无 Key 报错、provider 切换、接口异常降级。
"""

import asyncio
import json
from pathlib import Path

from data_sources import qweather_source
from pv_model import compute_metrics
from weather import fetch_context

CONFIG_PATH = Path(__file__).parent.parent / "data" / "pv_config.json"
CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

DAYS = [
    {"fxDate": "2026-12-01", "tempMax": "5", "tempMin": "-3", "precip": "0.0", "windSpeedDay": "36", "cloud": "20"},
    {"fxDate": "2026-12-02", "tempMax": "6", "tempMin": "-2", "precip": "0.0", "windSpeedDay": "18", "cloud": "10"},
    {"fxDate": "2026-12-03", "tempMax": "4", "tempMin": "-5", "precip": "1.2", "windSpeedDay": "50", "cloud": "80"},
]


def fake_fetch_ok(url, params, source, data_kind, timeout=None, retries=None):
    async def _inner():
        if "/weather/3d" in url:
            return {"code": "200", "daily": DAYS}, None
        if "/airquality/v1/current/" in url:
            return {
                "metadata": {"pubTime": "2026-12-01T10:00+08:00"},
                "pollutants": [
                    {"code": "pm10", "concentration": {"value": 135.0, "unit": "μg/m³"}},
                    {"code": "pm2p5", "concentration": {"value": 24.0, "unit": "μg/m³"}},
                ],
            }, None
        return None, "unexpected url"
    return _inner()


def test_irradiance_estimate_positive_and_deterministic():
    a = qweather_source.estimate_daily_ghi_kwh("2026-06-21", 44.0, 10)
    b = qweather_source.estimate_daily_ghi_kwh("2026-06-21", 44.0, 10)
    assert a == b and a > 0
    # 云量越高，估算辐照越低
    clear = qweather_source.estimate_daily_ghi_kwh("2026-06-21", 44.0, 0)
    cloudy = qweather_source.estimate_daily_ghi_kwh("2026-06-21", 44.0, 90)
    assert clear > cloudy >= 0


def test_forecast_mapping_units(monkeypatch):
    monkeypatch.setenv("QWEATHER_API_KEY", "test-key")
    monkeypatch.setattr(qweather_source, "fetch_json", fake_fetch_ok)
    out = asyncio.run(qweather_source.get_forecast(44.0, 87.0))
    days = out["days"]
    assert len(days) == 3
    assert days[0]["wind"] == 10.0  # 36 km/h → 10 m/s
    assert days[0]["rain"] == 0.0
    assert days[0]["irradiance"] > 0
    rec = out["record"]
    assert rec["source"] == "qweather-forecast"
    assert rec["data_kind"] == "forecast" and rec["is_simulated"] is False
    assert rec["value"]["irradiance_estimated"] is True


def test_air_mapping(monkeypatch):
    monkeypatch.setenv("QWEATHER_API_KEY", "test-key")
    monkeypatch.setattr(qweather_source, "fetch_json", fake_fetch_ok)
    out = asyncio.run(qweather_source.get_air(44.0, 87.0))
    assert out["air"]["pm10"] == 135.0
    assert out["air"]["pm2_5"] == 24.0
    assert out["record"]["source"] == "qweather-air"


def test_missing_key_returns_error(monkeypatch):
    monkeypatch.setenv("QWEATHER_API_KEY", "")
    out = asyncio.run(qweather_source.get_forecast(44.0, 87.0))
    assert out["days"] is None
    assert "QWEATHER_API_KEY" in (out["record"].get("error_message") or "")


def test_provider_switch_and_context(monkeypatch):
    monkeypatch.setenv("WEATHER_PROVIDER", "qweather")
    monkeypatch.setenv("QWEATHER_API_KEY", "test-key")
    monkeypatch.delenv("ENABLE_PVGIS", raising=False)
    monkeypatch.setattr(qweather_source, "fetch_json", fake_fetch_ok)
    ctx = asyncio.run(fetch_context(44.0, 87.0))
    assert ctx["forecast"]["source"] == "qweather"
    assert ctx["forecast"]["quality"] == "live"
    assert ctx["air"]["source"] == "qweather"
    assert ctx["air"]["pm10"] == 135.0
    assert ctx["theoretical"] is None  # qweather 模式默认跳过 PVGIS
    assert ctx["quality"] == "live-good"
    sources = {r.get("source") for r in ctx["data_source_records"]}
    assert "qweather-forecast" in sources and "qweather-air" in sources
    # 端到端：国内数据可直接驱动确定性计算（公式不变）
    m = compute_metrics(json.loads(json.dumps(CONFIG)), ctx, trace_id="TRC-QW")
    assert m["weather"]["avg_irradiance"] is not None
    assert m["economics"]["theory_mwh_day"] is not None


def test_api_error_falls_back(monkeypatch):
    monkeypatch.setenv("QWEATHER_API_KEY", "test-key")

    async def fake_error(url, params, source, data_kind, timeout=None, retries=None):
        return {"code": "401"}, None  # 非 200

    monkeypatch.setattr(qweather_source, "fetch_json", fake_error)
    out = asyncio.run(qweather_source.get_forecast(44.0, 87.0))
    assert out["days"] is None
    assert "QWeather code=401" in (out["record"].get("error_message") or "")
    # context 降级为 fallback（不伪装真实）
    monkeypatch.setenv("WEATHER_PROVIDER", "qweather")
    ctx = asyncio.run(fetch_context(44.0, 87.0))
    assert ctx["forecast"]["quality"] == "fallback"
    assert any(r.get("is_simulated") for r in ctx["data_source_records"])


def test_error_message_does_not_leak_key(monkeypatch):
    from data_sources import base

    msg = base.sanitize_error("HTTPStatusError: ...?location=87,44&key=SECRET123&lang=zh")
    assert "SECRET123" not in msg and "key=***" in msg
    assert "abcdef123" not in base.sanitize_error("Authorization: Bearer abcdef123")

    monkeypatch.setenv("QWEATHER_API_KEY", "SECRET_KEY_123")

    async def fake_boom(url, params, source, data_kind, timeout=None, retries=None):
        return None, "err https://x?key=SECRET_KEY_123"

    monkeypatch.setattr(qweather_source, "fetch_json", fake_boom)
    out = asyncio.run(qweather_source.get_forecast(44.0, 87.0))
    assert "SECRET_KEY_123" not in (out["record"].get("error_message") or "")


def test_air_nearby_station_fallback(monkeypatch):
    """站点坐标缺 PM10 时自动取邻近城市监测站，并标注"非本站坐标"；两处都缺才报错。"""

    async def fake(url, params, source, data_kind, timeout=None, retries=None):
        if "/airquality/v1/current/44.0/87.0" in url:
            return {"metadata": {"pubTime": "t"},
                    "pollutants": [{"code": "pm2p5", "concentration": {"value": 8.0}}]}, None
        if "/airquality/v1/current/44.14/87.18" in url:  # 昌吉（邻近站）
            return {"metadata": {"pubTime": "t"},
                    "pollutants": [
                        {"code": "pm10", "concentration": {"value": 95.0}},
                        {"code": "pm2p5", "concentration": {"value": 12.0}},
                    ]}, None
        return None, "unexpected"

    monkeypatch.setenv("QWEATHER_API_KEY", "test-key")
    monkeypatch.setattr(qweather_source, "fetch_json", fake)
    out = asyncio.run(qweather_source.get_air(44.0, 87.0))
    assert out["air"]["pm10"] == 95.0
    assert out["air"]["pm2_5"] == 8.0
    assert "邻近城市监测站" in out["air"]["pm10_station"]
    assert out["air"]["pm10_station"].startswith("昌吉市")


def test_air_no_pm10_anywhere_fails_honestly(monkeypatch):
    async def fake(url, params, source, data_kind, timeout=None, retries=None):
        return {"metadata": {}, "pollutants": [{"code": "pm2p5", "concentration": {"value": 8.0}}]}, None

    monkeypatch.setenv("QWEATHER_API_KEY", "test-key")
    monkeypatch.setattr(qweather_source, "fetch_json", fake)
    out = asyncio.run(qweather_source.get_air(44.0, 87.0))
    assert out["air"] is None
    assert "PM10 无有效值" in (out["record"].get("error_message") or "")
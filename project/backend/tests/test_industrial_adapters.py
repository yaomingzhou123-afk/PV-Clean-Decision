"""工业适配层测试：注册表、配置加载、骨架错误与数据契约（不连接真实硬件）。"""

import asyncio
import json

import pytest

from data_sources.industrial import (
    AdapterError,
    ModbusSensorAdapter,
    RestSensorAdapter,
    RtspVideoAdapter,
    build_registry,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("INDUSTRIAL_ADAPTERS", raising=False)
    monkeypatch.delenv("INDUSTRIAL_ADAPTERS_FILE", raising=False)


def test_empty_registry_without_config():
    assert build_registry().list() == []


def test_registry_from_env_describes_adapter(monkeypatch):
    cfg = [{
        "id": "pm10-gw",
        "type": "rest_sensor",
        "url": "http://gateway.local/api/pm10",
        "sensor_type": "pm10",
        "unit": "ug/m3",
    }]
    monkeypatch.setenv("INDUSTRIAL_ADAPTERS", json.dumps(cfg))
    items = build_registry().list()
    assert len(items) == 1
    assert items[0]["adapter_id"] == "pm10-gw"
    assert items[0]["protocol"] == "rest"
    assert items[0]["read_only"] is True


def test_disabled_adapter_is_skipped(monkeypatch):
    monkeypatch.setenv("INDUSTRIAL_ADAPTERS", json.dumps([{"id": "x", "type": "rest_sensor", "enabled": False}]))
    assert build_registry().list() == []


def test_unknown_adapter_type_raises(monkeypatch):
    monkeypatch.setenv("INDUSTRIAL_ADAPTERS", json.dumps([{"id": "x", "type": "bogus"}]))
    with pytest.raises(AdapterError):
        build_registry()


def test_modbus_skeleton_raises_adapter_error():
    adapter = ModbusSensorAdapter("mb", {"host": "127.0.0.1", "port": 502})
    with pytest.raises(AdapterError):
        asyncio.run(adapter.read())


def test_rtsp_skeleton_raises_adapter_error():
    adapter = RtspVideoAdapter("cam", {"rtsp_url": "rtsp://camera.local/uav"})
    with pytest.raises(AdapterError):
        asyncio.run(adapter.read())


def test_rest_read_without_url_raises():
    adapter = RestSensorAdapter("r", {})
    with pytest.raises(AdapterError):
        asyncio.run(adapter.read())


def test_record_contract_fields():
    adapter = RestSensorAdapter("r", {"latitude": 44.01, "longitude": 87.31})
    record = adapter._record("pm10", 88.0, "ug/m3")
    assert record["source"] == "industrial:r"
    assert record["sensor_type"] == "pm10"
    assert record["value"] == 88.0
    assert record["measurement"] is True
    assert record["read_only"] is True
    assert record["protocol"] == "rest"
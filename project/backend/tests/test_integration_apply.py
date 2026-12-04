"""工业适配器 apply 闭环测试：巡检报告 → 视觉分区 + 工单；传感器 → 标准化返回。"""

import pytest
from fastapi.testclient import TestClient

import main as main_module
from inspection_builder import build_report


class _FakeAdapter:
    def __init__(self, kind, result):
        self.kind = kind
        self._result = result

    async def read(self):
        return self._result

    async def healthcheck(self):
        return {"status": "ok"}


class _FakeRegistry:
    def __init__(self, adapter):
        self._adapter = adapter

    def get(self, adapter_id):
        return self._adapter

    def list(self):
        return []


@pytest.fixture()
def client():
    with TestClient(main_module.app) as c:
        yield c


def _patch(monkeypatch, adapter):
    monkeypatch.setattr(main_module, "build_registry", lambda: _FakeRegistry(adapter))


def test_apply_inspection_report_builds_vision_and_plan(client, monkeypatch):
    adapter = _FakeAdapter("inspection", {"kind": "inspection", "report": build_report(None, engine="demo")})
    _patch(monkeypatch, adapter)
    resp = client.post("/api/integration/adapters/uav-demo/apply", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] is True
    assert body["vision"]["available"] is True
    assert len(body["vision"]["zones"]) == 9
    assert body["method_plan"]["available"] is True


def test_apply_sensor_returns_normalized_records(client, monkeypatch):
    adapter = _FakeAdapter("sensor", {"kind": "sensor", "records": [{"sensor_type": "pm10", "value": 88}]})
    _patch(monkeypatch, adapter)
    resp = client.post("/api/integration/adapters/pm10/apply", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["applied"] is False
    assert body["kind"] == "sensor"


def test_apply_unknown_adapter_returns_404(client, monkeypatch):
    _patch(monkeypatch, None)
    resp = client.post("/api/integration/adapters/none/apply", json={})
    assert resp.status_code == 404
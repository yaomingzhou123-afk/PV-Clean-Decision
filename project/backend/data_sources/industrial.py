"""工业数据源适配层骨架（只读、可插拔、统一数据契约）。

覆盖企业侧常见接入：
- 传感器：Modbus / OPC-UA / MQTT / REST
- 视频：RTSP 流 / 文件（抽帧 → inspection_report.json）
- 巡检平台：HTTP API 拉取检测报告

设计原则：
- 只读接入，绝不写设备；未配置或缺少依赖时明确报错，不伪造数据。
- 不同协议统一标准化为 data_sources.models.make_record 记录 / inspection_report。
- 决策层不直接依赖具体协议，只消费标准化结果（与 region_profile / vision_module 解耦）。

配置来源（二选一）：
- 环境变量 INDUSTRIAL_ADAPTERS：JSON 数组
- 环境变量 INDUSTRIAL_ADAPTERS_FILE：JSON 文件路径（{"adapters": [...]} 或数组）

示例见 data/industrial_adapters.example.json 与 docs/INDUSTRIAL_INTEGRATION.md。
"""

from __future__ import annotations

import json
import os
import time
from abc import ABC, abstractmethod
from pathlib import Path

import httpx

from data_sources.base import sanitize_error
from data_sources.health import update_health
from data_sources.models import make_record, now_iso


class AdapterError(RuntimeError):
    pass


class AdapterNotConfigured(AdapterError):
    pass


class AdapterDependencyMissing(AdapterError):
    pass


class AdapterReadNotImplemented(AdapterError):
    pass


class BaseIndustrialAdapter(ABC):
    kind = "sensor"
    protocol = "generic"

    def __init__(self, adapter_id: str, config: dict | None = None):
        self.adapter_id = adapter_id
        self.config = config or {}

    def describe(self) -> dict:
        return {
            "adapter_id": self.adapter_id,
            "kind": self.kind,
            "protocol": self.protocol,
            "enabled": bool(self.config.get("enabled", True)),
            "read_only": True,
            "is_simulated": False,
            "config_keys": sorted(self.config.keys()),
        }

    def _health_source(self) -> str:
        return f"industrial:{self.adapter_id}"

    def _record(self, sensor_type: str, value, unit, *, quality: str = "good", valid_time: str | None = None) -> dict:
        rec = make_record(
            source=self._health_source(),
            data_type=sensor_type,
            data_kind="user_input",
            latitude=float(self.config.get("latitude", 0.0)),
            longitude=float(self.config.get("longitude", 0.0)),
            value=value,
            unit=unit,
            valid_time=valid_time or now_iso(),
            status="ok",
        )
        rec.update({
            "sensor_type": sensor_type,
            "quality": quality,
            "protocol": self.protocol,
            "adapter_id": self.adapter_id,
            "measurement": True,
            "read_only": True,
        })
        return rec

    @abstractmethod
    async def healthcheck(self) -> dict:
        raise NotImplementedError

    @abstractmethod
    async def read(self) -> dict:
        raise NotImplementedError


class RestSensorAdapter(BaseIndustrialAdapter):
    """REST 传感器/网关：GET 一个 JSON 端点，按 value_path 取值。"""

    kind = "sensor"
    protocol = "rest"

    def _url(self, key: str) -> str:
        url = self.config.get(key)
        if not url:
            raise AdapterNotConfigured(f"{self.adapter_id} 缺少 {key}")
        return str(url)

    def _timeout(self) -> float:
        return float(self.config.get("timeout", 10))

    async def healthcheck(self) -> dict:
        url = self._url("health_url") if self.config.get("health_url") else self._url("url")
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=self._timeout()) as client:
                resp = await client.get(url)
                resp.raise_for_status()
            latency = round((time.time() - t0) * 1000, 1)
            update_health(self._health_source(), status="ok", latency_ms=latency, data_kind="user_input")
            return {"adapter_id": self.adapter_id, "status": "ok", "latency_ms": latency}
        except Exception as exc:
            msg = sanitize_error(f"{type(exc).__name__}: {exc}")
            update_health(self._health_source(), status="error", error=msg, data_kind="user_input")
            return {"adapter_id": self.adapter_id, "status": "error", "error": msg}

    async def read(self) -> dict:
        url = self._url("url")
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
        value = data
        for part in str(self.config.get("value_path", "value")).split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            raise AdapterError(f"{self.adapter_id} 的响应缺少字段 {self.config.get('value_path', 'value')}")
        sensor_type = self.config.get("sensor_type", "sensor")
        record = self._record(sensor_type, value, self.config.get("unit", ""))
        update_health(self._health_source(), status="ok", data_kind="user_input")
        return {"adapter_id": self.adapter_id, "kind": "sensor", "records": [record]}


class ModbusSensorAdapter(BaseIndustrialAdapter):
    """Modbus TCP/RTU 传感器骨架：现场需按寄存器映射实现 read()。"""

    kind = "sensor"
    protocol = "modbus"

    def _require(self) -> None:
        try:
            import pymodbus  # noqa: F401
        except ImportError as exc:
            raise AdapterDependencyMissing("Modbus 适配需要 pymodbus，请安装 requirements-industrial.txt") from exc

    async def healthcheck(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented("Modbus 健康检查骨架：请在目标网关按现场寄存器实现连通性探测")

    async def read(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented(
            "Modbus 读取骨架：需按现场寄存器地址/单位/缩放实现读取（host/port/unit/register/scale），"
            "不提供默认寄存器以免误会读取真实设备"
        )


class OpcUaSensorAdapter(BaseIndustrialAdapter):
    """OPC-UA 传感器骨架：按节点 NodeId 读取。"""

    kind = "sensor"
    protocol = "opcua"

    def _require(self) -> None:
        try:
            import asyncua  # noqa: F401
        except ImportError as exc:
            raise AdapterDependencyMissing("OPC-UA 适配需要 asyncua，请安装 requirements-industrial.txt") from exc

    async def healthcheck(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented("OPC-UA 健康检查骨架：请在目标网关实现会话连接探测")

    async def read(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented("OPC-UA 读取骨架：需按现场 NodeId 列表实现读取")


class MqttSensorAdapter(BaseIndustrialAdapter):
    """MQTT 传感器骨架：订阅 topic 接收读数。"""

    kind = "sensor"
    protocol = "mqtt"

    def _require(self) -> None:
        try:
            import paho.mqtt.client  # noqa: F401
        except ImportError as exc:
            raise AdapterDependencyMissing("MQTT 适配需要 paho-mqtt，请安装 requirements-industrial.txt") from exc

    async def healthcheck(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented("MQTT 健康检查骨架：请在目标网关实现 broker 连接探测")

    async def read(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented("MQTT 读取骨架：需按现场 topic/payload 格式实现订阅与解析")


class RtspVideoAdapter(BaseIndustrialAdapter):
    """无人机/摄像头 RTSP 视频源骨架：抽帧后交给 vision_infer → inspection_report.json。"""

    kind = "video"
    protocol = "rtsp"

    def _require(self) -> None:
        try:
            import cv2  # noqa: F401
        except ImportError as exc:
            raise AdapterDependencyMissing("RTSP 抽帧需要 opencv-python-headless，请安装 requirements-industrial.txt") from exc

    async def healthcheck(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented("RTSP 健康检查骨架：请实现 VideoCapture 连通性探测")

    async def read(self) -> dict:
        self._require()
        raise AdapterReadNotImplemented(
            "RTSP 抽帧骨架：需实现 cv2.VideoCapture(rtsp_url) 抽帧 → vision_infer.infer_image → inspection_report.json，"
            "再调用 /api/vision/upload 或 vision_module 聚合"
        )


class DronePlatformAdapter(BaseIndustrialAdapter):
    """第三方无人机巡检平台 HTTP API：拉取 inspection_report.json。"""

    kind = "inspection"
    protocol = "http"

    def _url(self, key: str) -> str:
        url = self.config.get(key)
        if not url:
            raise AdapterNotConfigured(f"{self.adapter_id} 缺少 {key}")
        return str(url)

    def _headers(self) -> dict:
        token = os.getenv(self.config.get("token_env", ""), "").strip() if self.config.get("token_env") else ""
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _timeout(self) -> float:
        return float(self.config.get("timeout", 15))

    async def healthcheck(self) -> dict:
        url = self._url("health_url") if self.config.get("health_url") else self._url("report_url")
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=self._timeout()) as client:
                resp = await client.get(url, headers=self._headers())
                resp.raise_for_status()
            latency = round((time.time() - t0) * 1000, 1)
            update_health(self._health_source(), status="ok", latency_ms=latency, data_kind="user_input")
            return {"adapter_id": self.adapter_id, "status": "ok", "latency_ms": latency}
        except Exception as exc:
            msg = sanitize_error(f"{type(exc).__name__}: {exc}")
            update_health(self._health_source(), status="error", error=msg, data_kind="user_input")
            return {"adapter_id": self.adapter_id, "status": "error", "error": msg}

    async def read(self) -> dict:
        url = self._url("report_url")
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            resp = await client.get(url, headers=self._headers())
            resp.raise_for_status()
            report = resp.json()
        if not isinstance(report, dict) or "detections" not in report:
            raise AdapterError("巡检平台返回的不是有效 inspection_report.json（缺少 detections）")
        update_health(self._health_source(), status="ok", data_kind="user_input")
        return {"adapter_id": self.adapter_id, "kind": "inspection", "report": report}


_ADAPTER_TYPES = {
    "rest_sensor": RestSensorAdapter,
    "modbus_sensor": ModbusSensorAdapter,
    "opcua_sensor": OpcUaSensorAdapter,
    "mqtt_sensor": MqttSensorAdapter,
    "rtsp_video": RtspVideoAdapter,
    "drone_platform": DronePlatformAdapter,
}


class AdapterRegistry:
    def __init__(self, adapters: list[BaseIndustrialAdapter] | None = None):
        self._adapters = {a.adapter_id: a for a in (adapters or [])}

    def register(self, adapter: BaseIndustrialAdapter) -> None:
        self._adapters[adapter.adapter_id] = adapter

    def get(self, adapter_id: str) -> BaseIndustrialAdapter | None:
        return self._adapters.get(adapter_id)

    def list(self) -> list[dict]:
        return [a.describe() for a in sorted(self._adapters.values(), key=lambda x: x.adapter_id)]


def load_adapter_config(config_path: str | None = None) -> list[dict]:
    path = config_path or os.getenv("INDUSTRIAL_ADAPTERS_FILE", "").strip()
    if path:
        file = Path(path)
        if not file.exists():
            raise AdapterError(f"适配器配置文件不存在：{path}")
        data = json.loads(file.read_text(encoding="utf-8"))
        items = data.get("adapters") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise AdapterError("适配器配置必须是数组，或 {\"adapters\": [...]}")
        return items
    raw = os.getenv("INDUSTRIAL_ADAPTERS", "").strip()
    if raw:
        items = json.loads(raw)
        if not isinstance(items, list):
            raise AdapterError("INDUSTRIAL_ADAPTERS 必须是 JSON 数组")
        return items
    return []


def build_registry(config_path: str | None = None) -> AdapterRegistry:
    adapters = []
    for item in load_adapter_config(config_path):
        if not isinstance(item, dict):
            raise AdapterError("每个适配器配置必须是对象")
        if not item.get("enabled", True):
            continue
        kind = item.get("type")
        cls = _ADAPTER_TYPES.get(kind)
        if cls is None:
            raise AdapterError(f"未知适配器类型：{kind}（可选：{', '.join(sorted(_ADAPTER_TYPES))}）")
        adapter_id = str(item.get("id") or kind)
        adapters.append(cls(adapter_id, item))
    return AdapterRegistry(adapters)
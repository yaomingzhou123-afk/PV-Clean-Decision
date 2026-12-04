# 工业数据源适配层（传感器 / 无人机 / 巡检平台）

本层把企业已有的工业数据源统一接入决策系统，**只读、可插拔、统一数据契约**。决策层（污损/经济/工单）不依赖具体协议，只消费标准化结果。

## 1. 架构位置

```
企业传感器 / 无人机 / 巡检平台
        │  (Modbus / OPC-UA / MQTT / REST / RTSP / HTTP)
        ▼
工业适配层（data_sources/industrial.py）
   └─ 标准化：sensor record / inspection_report.json
        │
        ├─ 传感器读数 → 站点上下文 / 校准
        └─ 视频/报告 → vision_module → Vision Agent → 分区工单
```

## 2. 支持的适配器

| type | 协议 | 方向 | 说明 |
|---|---|---|---|
| `rest_sensor` | HTTP REST | 只读 | GET JSON 端点，按 `value_path` 取值 |
| `modbus_sensor` | Modbus TCP/RTU | 只读 | 骨架，按现场寄存器映射实现 `read()` |
| `opcua_sensor` | OPC-UA | 只读 | 骨架，按 NodeId 读取 |
| `mqtt_sensor` | MQTT | 只读 | 骨架，订阅 topic 解析读数 |
| `rtsp_video` | RTSP | 只读 | 骨架，抽帧 → 推理 → inspection_report |
| `drone_platform` | HTTP | 只读 | 拉取第三方巡检平台的检测报告 |

> 骨架适配器在缺少依赖/未配置时返回明确错误（503），**绝不返回伪造数据**。

## 3. 配置

二选一：

**文件方式（推荐）**
```json
{
  "adapters": [
    {"id": "pm10-gateway", "type": "rest_sensor", "enabled": true,
     "url": "http://gateway.local/api/pm10", "sensor_type": "pm10",
     "value_path": "data.value", "unit": "ug/m3"},
    {"id": "uav-rtsp", "type": "rtsp_video", "enabled": true,
     "rtsp_url": "rtsp://camera.local/uav"}
  ]
}
```
```bash
# .env
INDUSTRIAL_ADAPTERS_FILE=./data/industrial_adapters.json
```

**内联方式**
```bash
INDUSTRIAL_ADAPTERS=[{"id":"pm10","type":"rest_sensor","url":"http://gateway/api/pm10"}]
```

示例见 `backend/data/industrial_adapters.example.json`（默认全部 `enabled:false`，避免误连）。

## 4. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/integration/adapters` | 列出已配置适配器能力（不连接硬件） |
| GET | `/api/integration/adapters/{id}/health` | 健康检查（REST/HTTP 会实际探测；骨架返回明确未实现） |
| POST | `/api/integration/adapters/{id}/read` | 读取一次，返回标准化记录或检测报告 |

## 5. 数据契约

**传感器读数**（`data_sources/models.make_record` + 工业字段）：
```json
{
  "source": "industrial:pm10-gateway",
  "sensor_type": "pm10",
  "value": 88.0,
  "unit": "ug/m3",
  "quality": "good",
  "measurement": true,
  "read_only": true,
  "protocol": "rest",
  "valid_time": "2026-12-04T...+08:00"
}
```

**巡检报告**：沿用 `inspection_report.json`（`detections` / `per_class` / `video_width` / `video_height`），类别映射 `Dust→dust`、`bird-droppings→bird_droppings`。

## 6. 企业接入方案

### 无人机
- **方式 A（推荐，离线批处理）**：无人机巡检导出视频/图片 → 推理脚本生成 `inspection_report.json` → 上传接口/放目录。**不需要实时画面**。
- **方式 B（实时）**：RTSP/GB28181 → 边缘盒子抽帧推理 → 实时热力图/告警。成本高。
- **方式 C（平台对接）**：`drone_platform` 适配器拉取第三方巡检平台（大疆司空、中科云图等）的报告 API。

### 传感器
- 积灰传感器、辐照仪、气象站、逆变器/SCADA。
- 协议：Modbus / OPC-UA / MQTT / REST → 网关 → 适配层。
- 需现场提供寄存器映射 / NodeId / topic 格式 / REST 字段路径。

## 7. 安全与工程约束

- **只读**：适配层不提供写设备能力，避免误操作。
- **凭据**：Token 通过环境变量（`token_env`）注入，不落配置文件、不写日志（沿用 `sanitize_error` 脱敏）。
- **网络**：建议部署在边缘网关/内网，适配器只访问白名单地址；公网只暴露应用端口。
- **隔离**：适配器失败不影响主决策链路（视觉可选、传感器可选）。
- **依赖**：`pip install -r requirements-industrial.txt`（pymodbus / asyncua / paho-mqtt / opencv-python-headless，可选）。

## 8. 当前边界（诚实说明）

- Modbus / OPC-UA / MQTT / RTSP 为**骨架**，需在目标现场按设备协议实现 `read()`；未提供默认寄存器，以免误读真实设备。
- REST 传感器与巡检平台 HTTP 拉取为**可运行实现**，但需企业提供有效 URL/字段映射/Token。
- 适配层数据默认标注为外部接入（`measurement=true`），与模拟数据 `is_simulated` 严格区分。
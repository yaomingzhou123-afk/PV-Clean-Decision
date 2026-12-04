# 视觉巡检接入说明（现场照片 / 视频报告 / 自训模型）

## 1. 数据流

```
现场照片 / 无人机视频
   → 推理（ONNX / Paddle / ultralytics）
   → 检测框（类别 + 置信度 + xyxy）
   → vision_module 按 3×3 网格聚合分区污染
   → Vision Agent 交叉校验
   → method_model 生成分区清洗工单
```

## 2. 三种使用方式

| 方式 | 需要模型 | 结果标注 | 用途 |
|---|---|---|---|
| `demo`（默认） | 否 | `is_simulated=true` | 现场链路演示，上传任意图片返回示例检测 |
| 上传 `inspection_report.json` | 否（已有检测结果） | 取决于报告 | 解析外部视频检测结果 |
| 接真实模型 | 是 | `vision_estimate` | 上传照片即用模型推理 |

> 诚实原则：demo 结果一律标 `is_simulated=true`，绝不冒充真实检测。

## 3. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `VISION_INFER_ENGINE` | 按模型后缀推断，无模型则 `demo` | `demo` / `onnx` / `ultralytics` / `paddle` |
| `VISION_MODEL_PATH` | 空 | 模型文件路径（`.onnx` / `.pt` / `.pdmodel`） |
| `VISION_CLASS_NAMES` | `dust,bird_droppings` | 类别名，逗号分隔 |
| `VISION_CONF_THRESHOLD` | `0.25` | 置信度阈值 |
| `VISION_INPUT_SIZE` | `640` | ONNX 输入尺寸 |

## 4. 模型导出与类别映射

- 飞桨（PaddleDetection / PP-YOLOE）：**优先导出 ONNX**，容器只需 `onnxruntime`，最轻。
- YOLO `.pt`：需 `ultralytics`（依赖 PyTorch；飞桨环境不适用）。
- Paddle Inference：需按你的导出模型输出格式实现预处理/解码，见 `vision_infer.py::_infer_paddle`。
- **类别名必须映射为**：`Dust → dust`、`bird-droppings → bird_droppings`，否则后端会忽略检测。

## 5. 安装可选依赖

```bash
pip install -r requirements-vision.txt
```

Docker 部署若需真实推理，重建镜像前把该文件加入构建（或在容器内安装），并设置上表环境变量。

## 6. 上传接口

`POST /api/vision/upload`（multipart，需登录）

- `file`：图片，或 `inspection_report.json`
- 可选表单：`capacity_mw`、`days_since_clean`、`price_per_kwh`、`cleaning_cost`、`scenario`、`region_profile`、`grid_rows`、`grid_cols`

返回：`vision`（分区热力图数据）、`method_plan`（工单）、`detections`、`image_width`、`image_height`、`is_simulated`。

## 7. inspection_report.json 最小结构

```json
{
  "video": "demo.mp4",
  "model": "pv_dust.onnx",
  "video_width": 1280,
  "video_height": 720,
  "frames_processed": 100,
  "detections": [
    {"frame": 1, "time_sec": 0.04, "class": "dust", "confidence": 0.62, "xyxy": [10, 10, 120, 90]}
  ],
  "per_class": {"dust": 20, "bird_droppings": 3}
}
```

## 8. 现场演示建议

- 保底：用 `demo` 或已知能检出的样例图。
- 加分：现场拍照上传、模型实时推理。
- 若漏检/误检：坦诚说明“样本偏离训练分布，反映泛化边界，落地需补充现场数据再训练”。
- 所有视觉结果口径为 `vision_estimate`，与 `measured` 严格区分。

## 9. 批量把视频/图片转成报告（无人机巡检）

脚本：`project/scripts/video_to_inspection_report.py`

```bash
# 演示（无需模型）：生成示例报告
python scripts/video_to_inspection_report.py --source demo.mp4 --engine demo

# 真实模型（ONNX）：按 1fps 抽帧
python scripts/video_to_inspection_report.py --source uav.mp4 --engine onnx \
    --model models/pv_dust.onnx --sample-fps 1 --output inspection_report.json

# 图片目录批量
python scripts/video_to_inspection_report.py --source images/ --engine onnx --model models/pv_dust.onnx
```

产物是标准 `inspection_report.json`，可直接：
- 在网页点「上传照片/报告分析」上传；或
- 调用 `POST /api/vision/upload`（multipart，`file=report.json`）。

依赖：视频抽帧需 `opencv-python-headless`，ONNX 推理需 `onnxruntime` + `Pillow`（见 `requirements-industrial.txt`）；`demo` 引擎无需任何额外依赖。
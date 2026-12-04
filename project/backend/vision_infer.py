"""可插拔视觉推理：照片/帧 → 检测框（类别 + 置信度 + xyxy）。

引擎选择（环境变量）：
- VISION_INFER_ENGINE: demo | onnx | ultralytics | paddle（未设置时按模型后缀推断，无模型则 demo）
- VISION_MODEL_PATH: 模型文件路径（.onnx / .pt / .pdmodel）
- VISION_CLASS_NAMES: 类别名（逗号分隔，默认 dust,bird_droppings）
- VISION_CONF_THRESHOLD: 置信度阈值（默认 0.25）
- VISION_INPUT_SIZE: ONNX 输入尺寸（默认 640）

诚实标注：demo 引擎返回 is_simulated=True；真实引擎返回 is_simulated=False。
"""

import io
import os
from pathlib import Path

DEFAULT_CLASS_NAMES = ["dust", "bird_droppings"]


class VisionInferError(RuntimeError):
    pass


def class_names() -> list[str]:
    raw = os.getenv("VISION_CLASS_NAMES", "dust,bird_droppings")
    names = [x.strip() for x in raw.split(",") if x.strip()]
    return names or DEFAULT_CLASS_NAMES


def conf_threshold() -> float:
    try:
        return float(os.getenv("VISION_CONF_THRESHOLD", "0.25"))
    except ValueError:
        return 0.25


def _normalize(raw: str) -> str:
    return str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")


def current_engine() -> str:
    engine = os.getenv("VISION_INFER_ENGINE", "").strip().lower()
    if engine:
        return engine
    path = os.getenv("VISION_MODEL_PATH", "").strip()
    if not path:
        return "demo"
    suffix = Path(path).suffix.lower()
    return {".onnx": "onnx", ".pt": "ultralytics", ".pdmodel": "paddle"}.get(suffix, "demo")


def infer_image(image_bytes: bytes) -> dict:
    engine = current_engine()
    if engine == "demo":
        return _infer_demo()
    if engine == "onnx":
        return _infer_onnx(image_bytes)
    if engine == "ultralytics":
        return _infer_ultralytics(image_bytes)
    if engine == "paddle":
        return _infer_paddle(image_bytes)
    raise VisionInferError(f"未知推理引擎：{engine}")


def _result(detections: list, width, height, model, simulated: bool) -> dict:
    return {
        "detections": detections,
        "image_width": int(width),
        "image_height": int(height),
        "model": model,
        "is_simulated": bool(simulated),
    }


def _infer_demo() -> dict:
    """演示推理：返回固定分区分布的示例检测（is_simulated=True，绝不冒充真实检测）。"""
    width, height = 1280, 720
    zones = [
        (0, 0, 3, "dust"), (0, 1, 2, "dust"), (0, 2, 0, ""),
        (1, 0, 0, ""), (1, 1, 2, "bird_droppings"), (1, 2, 4, "dust"),
        (2, 0, 0, ""), (2, 1, 1, "dust"), (2, 2, 6, "dust"),
    ]
    detections = []
    for r, c, n, cls in zones:
        for i in range(n):
            cx = (c + 0.5) / 3 * width
            cy = (r + 0.5) / 3 * height
            detections.append({
                "class": cls,
                "confidence": round(0.60 + 0.03 * i, 2),
                "xyxy": [round(cx - 20), round(cy - 15), round(cx + 20), round(cy + 15)],
            })
    return _result(detections, width, height, "demo-inference", True)


def _require_model() -> str:
    path = os.getenv("VISION_MODEL_PATH", "").strip()
    if not path or not Path(path).exists():
        raise VisionInferError("未找到模型文件：请设置 VISION_MODEL_PATH 指向已导出的模型")
    return path


def _load_image(image_bytes: bytes):
    try:
        from PIL import Image
    except ImportError as exc:
        raise VisionInferError("图片解码需要 Pillow，请安装 requirements-vision.txt") from exc
    return Image.open(io.BytesIO(image_bytes)).convert("RGB")


def _infer_ultralytics(image_bytes: bytes) -> dict:
    try:
        from ultralytics import YOLO
    except ImportError as exc:
        raise VisionInferError(
            "ultralytics 推理依赖 PyTorch；当前环境不支持可改用 ONNX 引擎"
        ) from exc
    model_path = _require_model()
    img = _load_image(image_bytes)
    model = YOLO(model_path)
    res = model.predict(source=img, conf=conf_threshold(), verbose=False)[0]
    names = getattr(model, "names", {}) or {}
    detections = []
    for box in res.boxes:
        cls_idx = int(box.cls[0])
        name = names.get(cls_idx, str(cls_idx)) if isinstance(names, dict) else str(cls_idx)
        detections.append({
            "class": _normalize(name),
            "confidence": round(float(box.conf[0]), 3),
            "xyxy": [round(float(v), 1) for v in box.xyxy[0].tolist()],
        })
    return _result(detections, img.width, img.height, model_path, False)


def _nms(boxes, scores, iou_thr: float = 0.45):
    import numpy as np

    order = scores.argsort()[::-1]
    keep = []
    while order.size:
        i = order[0]
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        area_i = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        area_j = (boxes[order[1:], 2] - boxes[order[1:], 0]) * (boxes[order[1:], 3] - boxes[order[1:], 1])
        iou = inter / (area_i + area_j - inter + 1e-9)
        order = order[1:][iou <= iou_thr]
    return keep


def _decode_yolo(out, width, height, size, pad, scale, np, names, conf):
    """YOLOv8/v11 常见输出 [1, 4+nc, N] 或 [1, N, 4+nc] 解码（尽力而为）。"""
    arr = np.squeeze(out)
    if arr.ndim != 2:
        raise VisionInferError(
            f"无法识别的 ONNX 输出维度 {arr.shape}，请参考 docs/VISION_INTEGRATION.md 调整解码"
        )
    if arr.shape[0] < arr.shape[1]:
        arr = arr.transpose()
    xywh = arr[:, :4]
    cls_scores = arr[:, 4:]
    if cls_scores.shape[1] == 0:
        raise VisionInferError("ONNX 输出缺少类别分数，请检查导出模型")
    conf_all = cls_scores.max(axis=1)
    cls_all = cls_scores.argmax(axis=1)
    mask = conf_all >= conf
    if not mask.any():
        return []
    xywh, confs, clss = xywh[mask], conf_all[mask], cls_all[mask]
    x1 = xywh[:, 0] - xywh[:, 2] / 2
    y1 = xywh[:, 1] - xywh[:, 3] / 2
    x2 = xywh[:, 0] + xywh[:, 2] / 2
    y2 = xywh[:, 1] + xywh[:, 3] / 2
    boxes = np.stack([x1, y1, x2, y2], axis=1)
    keep = _nms(boxes, confs)
    pad_x, pad_y = pad
    results = []
    for i in keep:
        bx1 = (boxes[i, 0] - pad_x) / scale
        by1 = (boxes[i, 1] - pad_y) / scale
        bx2 = (boxes[i, 2] - pad_x) / scale
        by2 = (boxes[i, 3] - pad_y) / scale
        ci = int(clss[i])
        results.append({
            "class": _normalize(names[ci] if ci < len(names) else str(ci)),
            "confidence": round(float(confs[i]), 3),
            "xyxy": [
                round(float(max(0, bx1)), 1), round(float(max(0, by1)), 1),
                round(float(min(width, bx2)), 1), round(float(min(height, by2)), 1),
            ],
        })
    return results


def _infer_onnx(image_bytes: bytes) -> dict:
    try:
        import numpy as np
        import onnxruntime as ort
    except ImportError as exc:
        raise VisionInferError("ONNX 推理需要 onnxruntime 与 numpy，请安装 requirements-vision.txt") from exc
    model_path = _require_model()
    img = _load_image(image_bytes)
    width, height = img.size
    size = int(os.getenv("VISION_INPUT_SIZE", "640"))
    scale = min(size / width, size / height)
    nw, nh = int(round(width * scale)), int(round(height * scale))
    pad_x, pad_y = (size - nw) // 2, (size - nh) // 2
    canvas = type(img).new("RGB", (size, size), (114, 114, 114))
    canvas.paste(img.resize((nw, nh)), (pad_x, pad_y))
    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    blob = np.transpose(arr, (2, 0, 1))[None, ...]
    sess = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
    out = sess.run(None, {sess.get_inputs()[0].name: blob})[0]
    detections = _decode_yolo(out, width, height, size, (pad_x, pad_y), scale, np, class_names(), conf_threshold())
    return _result(detections, width, height, model_path, False)


def _infer_paddle(image_bytes: bytes) -> dict:
    try:
        import paddle  # noqa: F401
    except ImportError as exc:
        raise VisionInferError("Paddle 推理需要安装 paddlepaddle（CPU 版），见 docs/VISION_INTEGRATION.md") from exc
    raise VisionInferError(
        "Paddle 推理适配需按你的导出模型（PaddleDetection / PP-YOLOE 等）的输出格式实现预处理与解码；"
        "建议优先导出 ONNX 使用 onnx 引擎，详见 docs/VISION_INTEGRATION.md"
    )
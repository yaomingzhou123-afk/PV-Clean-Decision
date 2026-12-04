"""视频 / 图片 → inspection_report.json（供后端视觉链路消费）。

能力：
- demo：无需模型/视频，生成示例报告（is_simulated=True）。
- onnx / ultralytics / paddle：视频抽帧或图片扫描 → vision_infer.infer_image → 聚合检测。

输出结构与 vision_module.parse_report 兼容：
{video, model, video_width, video_height, frames_processed,
 detections:[{frame, time_sec, class, confidence, xyxy}], per_class, is_simulated}

CLI 见 scripts/video_to_inspection_report.py。
"""

from __future__ import annotations

import os
from pathlib import Path

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".flv"}


def _demo_report(source=None) -> dict:
    width, height = 1280, 720
    zones = [
        (0, 0, 3, "dust"), (0, 1, 2, "dust"),
        (1, 1, 2, "bird_droppings"), (1, 2, 4, "dust"),
        (2, 1, 1, "dust"), (2, 2, 6, "dust"),
    ]
    detections = []
    frame = 0
    for r, c, count, cls in zones:
        for i in range(count):
            frame += 1
            cx = (c + 0.5) / 3 * width
            cy = (r + 0.5) / 3 * height
            detections.append({
                "frame": frame,
                "time_sec": round(frame * 1.0, 2),
                "class": cls,
                "confidence": round(0.6 + 0.03 * i, 2),
                "xyxy": [round(cx - 20), round(cy - 15), round(cx + 20), round(cy + 15)],
            })
    per_class: dict = {}
    for det in detections:
        per_class[det["class"]] = per_class.get(det["class"], 0) + 1
    return {
        "video": str(source or "demo"),
        "model": "demo-inference",
        "video_width": width,
        "video_height": height,
        "frames_processed": 6,
        "detections": detections,
        "per_class": per_class,
        "is_simulated": True,
    }


def _infer_bytes(data: bytes, engine: str, model_path: str | None) -> dict:
    from vision_infer import infer_image

    old_engine = os.environ.get("VISION_INFER_ENGINE")
    old_model = os.environ.get("VISION_MODEL_PATH")
    os.environ["VISION_INFER_ENGINE"] = engine
    if model_path:
        os.environ["VISION_MODEL_PATH"] = model_path
    try:
        return infer_image(data)
    finally:
        if old_engine is None:
            os.environ.pop("VISION_INFER_ENGINE", None)
        else:
            os.environ["VISION_INFER_ENGINE"] = old_engine
        if old_model is None:
            os.environ.pop("VISION_MODEL_PATH", None)
        else:
            os.environ["VISION_MODEL_PATH"] = old_model


def _video_frames(source: Path, sample_fps: float):
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("视频抽帧需要 opencv-python-headless，请安装 requirements-industrial.txt") from exc
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频：{source}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1280)
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 720)
    step = max(1, int(round(fps / max(sample_fps, 0.1))))
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % step == 0:
            ok2, buf = cv2.imencode(".jpg", frame)
            if ok2:
                yield idx, round(idx / fps, 2), buf.tobytes(), width, height
        idx += 1
    cap.release()


def _iter_images(source: Path):
    if source.is_file():
        if source.suffix.lower() in IMAGE_EXTS:
            yield source
        return
    for file in sorted(source.rglob("*")):
        if file.suffix.lower() in IMAGE_EXTS:
            yield file


def build_report(source, engine: str = "demo", model_path: str | None = None, sample_fps: float = 1.0) -> dict:
    if engine == "demo" or not source:
        return _demo_report(source)

    src = Path(source)
    if not src.exists():
        raise FileNotFoundError(f"输入不存在：{source}")

    detections = []
    per_class: dict = {}
    width = height = 0
    frames = 0
    frame_no = 0

    if src.is_file() and src.suffix.lower() in VIDEO_EXTS:
        for idx, time_sec, data, vw, vh in _video_frames(src, sample_fps):
            width, height = vw, vh
            frames += 1
            result = _infer_bytes(data, engine, model_path)
            for det in result.get("detections") or []:
                detections.append({
                    "frame": idx,
                    "time_sec": time_sec,
                    "class": det["class"],
                    "confidence": det["confidence"],
                    "xyxy": det["xyxy"],
                })
    else:
        for image in _iter_images(src):
            frame_no += 1
            frames += 1
            result = _infer_bytes(image.read_bytes(), engine, model_path)
            width = result.get("image_width") or width
            height = result.get("image_height") or height
            for det in result.get("detections") or []:
                detections.append({
                    "frame": frame_no,
                    "time_sec": 0.0,
                    "class": det["class"],
                    "confidence": det["confidence"],
                    "xyxy": det["xyxy"],
                })

    if frames == 0:
        raise RuntimeError(f"输入中没有可识别的图片/视频帧：{src}")

    for det in detections:
        per_class[det["class"]] = per_class.get(det["class"], 0) + 1
    return {
        "video": str(src),
        "model": model_path or engine,
        "video_width": width or 1280,
        "video_height": height or 720,
        "frames_processed": frames,
        "detections": detections,
        "per_class": per_class,
        "is_simulated": False,
    }
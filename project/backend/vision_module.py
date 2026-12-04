"""视觉模块（Vision Bridge）：无人机巡检视频 → 结构化分区污染数据。

数据流：
    pv-agent 视频解析脚本（YOLO11s 微调模型）输出 inspection_report.json
    → 本模块解析并按子阵网格聚合
    → metrics["vision"]（分区污染分布）+ 交由 method_model 生成 metrics["method_plan"]

诚实标注延续：
- 视觉结果一律标 estimate_type="vision_estimate"，与 model_estimate / measured 严格区分
- 演示样例报告标 is_simulated=true，断网可复现，绝不冒充真实巡检
- 视频报告缺失/损坏 → available=False 显式降级，Agent 链路自动回到七 Agent 序列
"""

import json
import time
from pathlib import Path

_ZONE_SEVERITY_LEVELS = ("clean", "light", "medium", "heavy")

_CLASS_WEIGHTS = {
    "dust": 1.0,
    "bird_droppings": 2.0,
    "salt": 1.5,
    "grime": 1.5,
    "oil": 1.5,
}

_CLASS_LABELS = {
    "dust": "浮尘积灰",
    "bird_droppings": "鸟粪硬遮挡",
    "salt": "盐雾结垢",
    "grime": "油性结垢",
    "oil": "油性沉积",
}

DEFAULT_GRID_ROWS = 3
DEFAULT_GRID_COLS = 3
DEFAULT_VIDEO_WIDTH = 1280
DEFAULT_VIDEO_HEIGHT = 720


def _now() -> float:
    return round(time.time(), 3)


def _severity_level(score: float) -> str:
    if score <= 0:
        return "clean"
    if score < 0.33:
        return "light"
    if score < 0.66:
        return "medium"
    return "heavy"


def demo_vision_report() -> dict:
    """内置演示视觉报告（模拟无人机巡检视频解析结果）。

    完全离线可用，is_simulated=true 显式标注，不冒充真实巡检。
    场景设计：9 分区中仅 3 个重度污染（模拟沙尘带状分布 + 局部鸟粪），
    用于演示"分区清洗省 60%+"的商业价值主线。
    """
    detections = []
    frame = 0
    zones = [
        (0, 0, 6, "dust"), (0, 1, 4, "dust"), (0, 2, 0, ""),
        (1, 0, 0, ""), (1, 1, 3, "bird_droppings"), (1, 2, 9, "dust"),
        (2, 0, 0, ""), (2, 1, 2, "dust"), (2, 2, 12, "dust"),
    ]
    for row, col, count, cls in zones:
        if count == 0:
            continue
        for i in range(count):
            frame += 1
            base_frame = int(row * 33 + 1)
            cx = 200 + col * 350 + (i % 3) * 60
            cy = 250 + (i % 4) * 80
            detections.append({
                "frame": base_frame + (i % 33),
                "time_sec": round(frame * 0.04, 2),
                "class": cls,
                "confidence": round(0.55 + (i % 5) * 0.08, 2),
                "xyxy": [cx, cy, cx + 40, cy + 30],
            })
    return {
        "video": "demo_uav_inspection.mp4",
        "model": "pv_dust_v1.pt (demo)",
        "conf_threshold": 0.25,
        "frames_processed": 100,
        "elapsed_sec": 12.0,
        "total_detections": len(detections),
        "per_class": {
            "dust": sum(1 for d in detections if d["class"] == "dust"),
            "bird_droppings": sum(1 for d in detections if d["class"] == "bird_droppings"),
        },
        "detections": detections,
        "video_width": DEFAULT_VIDEO_WIDTH,
        "video_height": DEFAULT_VIDEO_HEIGHT,
        "is_simulated": True,
        "note": "内置演示样例：模拟 9 分区带状污染分布，非真实无人机巡检结果",
    }


def load_report(report_path: str) -> dict:
    """加载视频解析报告 JSON 文件。文件不存在/格式错误抛 ValueError。"""
    path = Path(report_path)
    if not path.exists():
        raise ValueError(f"视觉报告文件不存在：{report_path}")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"视觉报告文件读取失败：{report_path}（{e}）") from e
    if not isinstance(report, dict) or not isinstance(report.get("detections"), list):
        raise ValueError(f"视觉报告结构不合规（缺少 detections 列表）：{report_path}")
    return report


def parse_report(report: dict, grid_rows: int = DEFAULT_GRID_ROWS, grid_cols: int = DEFAULT_GRID_COLS) -> dict:
    """把逐帧检测报告聚合为子阵网格分布（确定性推导，无随机成分）。

    分区映射规则（演示口径，如实标注假设）：
    - 行分区：按检测所在帧序号在视频时间轴上的位置（前/中/后 1/3）
    - 列分区：按检测框中心 x 坐标在画面宽度上的位置（左/中/右 1/3）
    - 严重度：加权检测数（鸟粪 2.0 / 结垢 1.5 / 浮尘 1.0）相对全场最大分区的归一化值
    """
    detections = report.get("detections") or []
    total_frames = max((d.get("frame") or 0) for d in detections) if detections else 0
    total_frames = max(total_frames, report.get("frames_processed") or 0, 1)
    width = report.get("video_width") or DEFAULT_VIDEO_WIDTH
    class_map = {c.lower(): c for c in _CLASS_WEIGHTS}

    zone_counts = {(r, c): {} for r in range(grid_rows) for c in range(grid_cols)}
    for d in detections:
        cls_raw = str(d.get("class") or "").strip()
        cls = class_map.get(cls_raw.lower())
        if cls is None:
            continue
        frame_idx = d.get("frame") or 0
        row = min(grid_rows - 1, int(frame_idx / total_frames * grid_rows))
        xyxy = d.get("xyxy") or []
        if len(xyxy) >= 4:
            cx = (float(xyxy[0]) + float(xyxy[2])) / 2
        else:
            cx = width / 2
        col = min(grid_cols - 1, max(0, int(cx / max(width, 1) * grid_cols)))
        bucket = zone_counts[(row, col)]
        bucket[cls] = bucket.get(cls, 0) + 1

    weighted = {}
    for key, counts in zone_counts.items():
        weighted[key] = sum(n * _CLASS_WEIGHTS.get(c, 1.0) for c, n in counts.items())
    max_weighted = max(weighted.values()) if weighted else 0

    zones = []
    for r in range(grid_rows):
        for c in range(grid_cols):
            counts = zone_counts[(r, c)]
            score = round(weighted[(r, c)] / max_weighted, 3) if max_weighted > 0 else 0.0
            dominant = max(counts, key=counts.get) if counts else None
            zones.append({
                "zone_id": f"Z{r}{c}",
                "row": r,
                "col": c,
                "area_ratio": round(1.0 / (grid_rows * grid_cols), 6),
                "class_counts": dict(sorted(counts.items())),
                "dominant_class": dominant,
                "dominant_class_label": _CLASS_LABELS.get(dominant, "") if dominant else "",
                "weighted_count": round(weighted[(r, c)], 1),
                "severity": score,
                "severity_level": _severity_level(score),
            })

    mapped = [z for z in zones if z["weighted_count"] > 0]
    total_detections = sum(sum(z["class_counts"].values()) for z in zones)
    per_class = {}
    for z in zones:
        for cls, n in z["class_counts"].items():
            per_class[cls] = per_class.get(cls, 0) + n
    affected_ratio = round(sum(z["area_ratio"] for z in zones if z["severity_level"] != "clean"), 4)
    return {
        "grid": {"rows": grid_rows, "cols": grid_cols, "mapping": "frame_row + box_x_col"},
        "zones": zones,
        "mapped_detections": sum(1 for d in detections if class_map.get(str(d.get("class") or "").lower())),
        "total_detections": total_detections,
        "per_class": dict(sorted(per_class.items())),
        "affected_area_ratio": affected_ratio,
        "heavy_zone_ids": [z["zone_id"] for z in zones if z["severity_level"] == "heavy"],
        "mean_severity": round(sum(z["severity"] for z in zones) / len(zones), 3) if zones else 0.0,
        "class_weights": dict(_CLASS_WEIGHTS),
        "assumptions": [
            "分区映射为演示口径：帧序号 → 行分区、检测框中心 x → 列分区，非 GPS 定位的真实子阵坐标",
            "严重度为加权检测数的归一化值（鸟粪 2.0/结垢 1.5/浮尘 1.0），权重为经验假设，待实测校准",
            f"网格均匀划分（每分区面积占比 1/{grid_rows * grid_cols}），未计入实际子阵容量差异",
        ],
    }


def cross_check_soiling(vision: dict, soiling: dict, config: dict) -> dict:
    """视觉证据与污损估算交叉校验（确定性比较，无随机）。

    判定规则：视觉发现（存在 medium 及以上分区）与污损估算（损失率 ≥ 显著阈值）
    的显著性结论不一致 → data_conflict，供 Safety/仲裁参考保守处理。
    """
    threshold = (config.get("soiling") or {}).get("low_soiling_threshold_pct", 5)
    loss_pct = (soiling or {}).get("loss_pct") or 0
    soiling_significant = loss_pct >= threshold
    vision_significant = any(z.get("severity_level") in ("medium", "heavy") for z in vision.get("zones") or [])
    conflict = vision_significant != soiling_significant
    if conflict:
        if soiling_significant:
            reason = (
                f"污损估算损失 {loss_pct}% 已达显著阈值 {threshold}%，但视觉巡检未发现 medium 及以上污染分区；"
                "可能原因：模型估算偏高、降雨已自然清洁、或视频覆盖不足，建议复核"
            )
        else:
            reason = (
                f"视觉巡检发现 medium 及以上污染分区（{vision.get('heavy_zone_ids') or '部分分区'}），"
                f"但污损估算损失 {loss_pct}% 低于显著阈值 {threshold}%；可能原因：估算模型偏低或污染为局部硬遮挡"
            )
    else:
        reason = f"视觉证据与污损估算结论一致（视觉发现污染分区={vision_significant}，估算显著={soiling_significant}）"
    return {
        "vision_significant": vision_significant,
        "soiling_significant": soiling_significant,
        "soiling_loss_pct": loss_pct,
        "threshold_pct": threshold,
        "conflict": conflict,
        "conflict_type": "data_conflict" if conflict else "consistent",
        "reason": reason,
    }


def build_vision_metrics(report: dict, config: dict, soiling: dict, grid_rows: int = DEFAULT_GRID_ROWS, grid_cols: int = DEFAULT_GRID_COLS) -> dict:
    """构建 metrics["vision"] 数据块。"""
    parsed = parse_report(report, grid_rows, grid_cols)
    cross = cross_check_soiling(parsed, soiling, config)
    simulated = bool(report.get("is_simulated"))
    return {
        "available": True,
        "source": "uav_video_vision",
        "report_video": report.get("video"),
        "report_model": report.get("model"),
        "conf_threshold": report.get("conf_threshold"),
        "estimate_type": "vision_estimate",
        "is_simulated": simulated,
        "analyzed_at": _now(),
        **parsed,
        "cross_check": cross,
        "limitations": [
            "视觉检测为模型推理结果（vision_estimate），非人工核验的实测污染清单",
            "分区映射为演示口径（帧序号/画面位置），未接入无人机 GPS 航迹的真实子阵坐标",
            "严重度权重（鸟粪 2.0/结垢 1.5/浮尘 1.0）为经验假设，待清洗前后发电数据反演校准",
        ],
    }


def attach_vision(metrics: dict, config: dict, report_ref: str | None) -> dict:
    """视觉数据注入入口：供 orchestrator / MCP 在 compute_metrics 之后调用。

    report_ref：
    - None / 空串 → 不注入（metrics 不含 vision 键，Agent 链路保持七 Agent 序列）
    - "demo" → 使用内置演示样例（断网可用，is_simulated=true）
    - 其他 → 视为报告 JSON 文件路径；加载失败 → available=False 显式降级
    """
    if not report_ref:
        return metrics
    try:
        report = demo_vision_report() if report_ref == "demo" else load_report(report_ref)
    except ValueError as e:
        metrics["vision"] = {"available": False, "estimate_type": "vision_unavailable", "reason": str(e)}
        return metrics
    metrics["vision"] = build_vision_metrics(report, config, metrics.get("soiling") or {})
    try:
        from method_model import build_work_order
        metrics["method_plan"] = build_work_order(metrics, config)
    except Exception as e:
        metrics["method_plan"] = {
            "available": False,
            "estimate_type": "model_estimate",
            "reason": f"清洗工单生成失败：{type(e).__name__}: {e}",
        }
    return metrics


def _normalize_class(raw) -> str | None:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return key if key in _CLASS_WEIGHTS else None


def parse_image_detections(
    detections: list,
    image_width: int,
    image_height: int,
    grid_rows: int = DEFAULT_GRID_ROWS,
    grid_cols: int = DEFAULT_GRID_COLS,
) -> dict:
    """单张图片检测框 → 子阵网格分布（y→行、x→列，确定性聚合）。

    与 parse_report 的差别：视频用帧序号映射行分区，单图用检测框中心 y 坐标映射行。
    """
    width = max(int(image_width or DEFAULT_VIDEO_WIDTH), 1)
    height = max(int(image_height or DEFAULT_VIDEO_HEIGHT), 1)
    zone_counts = {(r, c): {} for r in range(grid_rows) for c in range(grid_cols)}
    mapped = 0
    for d in detections or []:
        cls = _normalize_class(d.get("class"))
        if cls is None:
            continue
        xyxy = d.get("xyxy") or []
        if len(xyxy) >= 4:
            cx = (float(xyxy[0]) + float(xyxy[2])) / 2
            cy = (float(xyxy[1]) + float(xyxy[3])) / 2
        else:
            cx, cy = width / 2, height / 2
        col = min(grid_cols - 1, max(0, int(cx / width * grid_cols)))
        row = min(grid_rows - 1, max(0, int(cy / height * grid_rows)))
        bucket = zone_counts[(row, col)]
        bucket[cls] = bucket.get(cls, 0) + 1
        mapped += 1

    weighted = {}
    for key, counts in zone_counts.items():
        weighted[key] = sum(n * _CLASS_WEIGHTS.get(c, 1.0) for c, n in counts.items())
    max_weighted = max(weighted.values()) if weighted else 0

    zones = []
    for r in range(grid_rows):
        for c in range(grid_cols):
            counts = zone_counts[(r, c)]
            score = round(weighted[(r, c)] / max_weighted, 3) if max_weighted > 0 else 0.0
            dominant = max(counts, key=counts.get) if counts else None
            zones.append({
                "zone_id": f"Z{r}{c}",
                "row": r,
                "col": c,
                "area_ratio": round(1.0 / (grid_rows * grid_cols), 6),
                "class_counts": dict(sorted(counts.items())),
                "dominant_class": dominant,
                "dominant_class_label": _CLASS_LABELS.get(dominant, "") if dominant else "",
                "weighted_count": round(weighted[(r, c)], 1),
                "severity": score,
                "severity_level": _severity_level(score),
            })

    per_class = {}
    for z in zones:
        for cls, n in z["class_counts"].items():
            per_class[cls] = per_class.get(cls, 0) + n
    affected_ratio = round(sum(z["area_ratio"] for z in zones if z["severity_level"] != "clean"), 4)
    return {
        "grid": {"rows": grid_rows, "cols": grid_cols, "mapping": "box_center_y_row + box_center_x_col"},
        "zones": zones,
        "mapped_detections": mapped,
        "total_detections": sum(per_class.values()),
        "per_class": dict(sorted(per_class.items())),
        "affected_area_ratio": affected_ratio,
        "heavy_zone_ids": [z["zone_id"] for z in zones if z["severity_level"] == "heavy"],
        "mean_severity": round(sum(z["severity"] for z in zones) / len(zones), 3) if zones else 0.0,
        "class_weights": dict(_CLASS_WEIGHTS),
        "assumptions": [
            "单图分区为演示口径：检测框中心 x→列分区、y→行分区，非 GPS 定位的真实子阵坐标",
            "严重度为加权检测数的归一化值（鸟粪 2.0/结垢 1.5/浮尘 1.0），权重为经验假设，待实测校准",
            f"网格均匀划分（每分区面积占比 1/{grid_rows * grid_cols}），未计入实际子阵容量差异",
        ],
    }


def build_vision_from_image(
    detections: list,
    image_width: int,
    image_height: int,
    config: dict,
    soiling: dict,
    *,
    is_simulated: bool = False,
    model_name: str | None = None,
    source_name: str | None = None,
    grid_rows: int = DEFAULT_GRID_ROWS,
    grid_cols: int = DEFAULT_GRID_COLS,
) -> dict:
    """单图推理结果 → metrics["vision"] 数据块（供上传接口使用）。"""
    parsed = parse_image_detections(detections, image_width, image_height, grid_rows, grid_cols)
    cross = cross_check_soiling(parsed, soiling or {}, config)
    return {
        "available": True,
        "source": "uploaded_image_vision",
        "report_video": source_name,
        "report_model": model_name,
        "estimate_type": "vision_estimate",
        "is_simulated": bool(is_simulated),
        "analyzed_at": _now(),
        **parsed,
        "cross_check": cross,
        "limitations": [
            "视觉检测为模型推理结果（vision_estimate），非人工核验的实测污染清单",
            "单图分区为演示口径（检测框中心位置），未接入无人机 GPS 航迹的真实子阵坐标",
            "严重度权重（鸟粪 2.0/结垢 1.5/浮尘 1.0）为经验假设，待清洗前后发电数据反演校准",
        ],
    }
